"""Offline coverage for MangaFire's browser-backed API reader and its handler.

Since the 2026-12-03 redeploy every mangafire.to API read happens inside a
browser page, using the site's own exported request signer (`vrf=` tokens that
expire within minutes) and response decoder (success bodies are encrypted).
See sites/mangafire_vrf.py's header. Nothing here starts a browser or touches
the network: the browser worker behind `mangafire_vrf._call` is faked, and the
REAL `api_get_many` runs on top of the fake, so its contract is under test too.

What these lock down:
  * which reader results are retryable (429, 5xx, no answer, undecodable,
    Cloudflare page) and that a batch is all-or-nothing,
  * token rejection: one forced re-bootstrap, only the rejected reads re-sent;
    a second rejection names the build change; an off device clock is reported
    by name and skips the useless re-bootstrap (user decision D1),
  * the handler's list contract: chapter/volume lists are complete or raise,
    pages 2..N go in ONE batch carrying the throttle (decision D2), a list that
    grows mid-read is followed to its end,
  * the v2 field mapping (snake_case, `data[]`, `/chapter/` reader URLs),
  * search() degrading to [] without a reader, and SiteBusyError on contention,
  * that a token 403 is NOT classified as rate limiting by sites/hardening.py
    (comix's signed API still goes through it),
  * the Cloudflare layer: the interstitial must be DETECTED rather than
    scanned for modules, and must never prompt from a background operation.

Cross-file: sites/mangafire.py (_api_get, _api_get_all), sites/mangafire_vrf.py
(api_get_many, _SignerSession.get_many), sites/hardening.py:_is_api_token_rejection.
Plan: sync-temp/plans/mangafire-v2-api.md.
"""

from __future__ import annotations

import concurrent.futures
import json

import pytest

from sites import mangafire
from sites import mangafire_vrf
from sites.base import SiteBusyError, SiteComicContext
from sites.hardening import _is_api_token_rejection, looks_like_cloudflare_rate_limit
from sites.mangafire import MangaFireSiteHandler


# ────────────────────────────────────────────────────────────────────────
# Fakes
# ────────────────────────────────────────────────────────────────────────

class FakeResponse:
    """requests-shaped response, for the sites/hardening.py tests only."""

    def __init__(self, status=200, payload=None, ctype="application/json", text=None):
        self.status_code = status
        self._payload = payload
        self.headers = {"content-type": ctype}
        self.text = text if text is not None else json.dumps(payload or {})

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def ok(data):
    """A reader result for a 2xx read (shape: _BOOTSTRAP_JS's `one`)."""
    return {"status": 200, "data": data, "build": "b1"}


def err(status, message="", code=""):
    """A reader result for an HTTP error the API answered in JSON."""
    body = {"message": message, **({"code": code} if code else {})}
    return {"status": status, "data": body, "message": message, "code": code,
            "text": json.dumps(body)}


class FakeReader:
    """Stands in for the browser worker behind mangafire_vrf._call.

    `route(path, params_dict)` returns one reader result per spec. Records every
    batch as (specs, gap_s) so tests can see how reads were grouped."""

    def __init__(self, route):
        self.route = route
        self.batches = []

    def __call__(self, fn_name, *args, _timeout_s=None, **kwargs):
        assert fn_name == "get_many", fn_name
        specs, gap_s = args
        self.batches.append(([(p, list(q)) for p, q in specs], gap_s))
        return [self.route(p, dict(q)) for p, q in specs]

    @property
    def paths(self):
        return [p for specs, _ in self.batches for p, _q in specs]


@pytest.fixture
def reader(monkeypatch):
    """install(route) → FakeReader wired in as mangafire_vrf._call."""
    def install(route):
        fake = FakeReader(route)
        monkeypatch.setattr(mangafire_vrf, "_call", fake)
        return fake
    return install


def _no_http(url, scraper):
    raise AssertionError(f"plain HTTP used for {url}; every API read must go through the reader")


@pytest.fixture
def handler():
    h = MangaFireSiteHandler()
    # Class-level suppression flag leaks across tests otherwise.
    type(h)._signing_warned = False
    return h


def _ctx(slug="psyren", hid="zx3", has_volumes=True):
    return SiteComicContext(
        comic={"slug": slug, "_has_volumes": has_volumes}, title="T", identifier=hid
    )


def _chapter_row(cid, number, type_="official", created_at=1):
    return {"id": cid, "number": number, "name": f"Ch {number}", "language": "en",
            "type": type_, "created_at": created_at}


def _paged(pages, *, total_pages=True):
    """Route for a paginated list: `pages` is {page_no: [rows]}."""
    last = max(pages)

    def route(path, q):
        n = int(q["page"])
        meta = {"page": n, "has_more": n < last}
        if total_pages and q.get("with_total") == 1:
            meta.update(total=sum(len(r) for r in pages.values()), last_page=last)
        return ok({"data": pages[n], "meta": meta})
    return route


# ────────────────────────────────────────────────────────────────────────
# api_get_many: what is retryable, and all-or-nothing
# ────────────────────────────────────────────────────────────────────────

def test_empty_batch_never_starts_a_browser(monkeypatch):
    """A run that touches no MangaFire URL must never pay a Chromium launch."""
    monkeypatch.setattr(mangafire_vrf, "_call", lambda *a, **k: pytest.fail("worker called"))
    assert mangafire_vrf.api_get_many([]) == []


@pytest.mark.parametrize("result", [
    {"status": 429, "data": {"message": "Too many attempts."}},
    {"status": 503},
    {"status": 0, "error": "network: TypeError: Failed to fetch"},
    {"status": 200, "error": "decode: bad"},             # undecodable success
    {"status": 403, "text": "<html>Just a moment...</html>"},  # Cloudflare page
])
def test_retryable_results_raise_read_error(reader, result):
    reader(lambda p, q: result)
    with pytest.raises(mangafire_vrf.MangaFireReadError) as exc:
        mangafire_vrf.api_get("/titles/zx3")
    assert exc.value.status == int(result.get("status") or 0)


@pytest.mark.parametrize("result", [
    err(404, "Not found."),
    ok({"data": []}),
])
def test_answers_come_back_as_results(reader, result):
    """A 404 or an empty list is the server's answer, not a failure: the
    caller decides whether "missing" is acceptable."""
    reader(lambda p, q: result)
    assert mangafire_vrf.api_get("/titles/zx3") == result


def test_batch_is_all_or_nothing(reader):
    """One rate-limited page fails the whole batch: a chapter list missing a
    page must be retried, never returned short."""
    reader(lambda p, q: err(429, "Too many attempts.") if q.get("page") == 3 else ok({"data": []}))
    with pytest.raises(mangafire_vrf.MangaFireReadError):
        mangafire_vrf.api_get_many([("/t", [("page", n)]) for n in (2, 3, 4)])


def test_bridge_timeout_is_a_read_error(monkeypatch):
    def _hang(*a, **k):
        raise concurrent.futures.TimeoutError()
    monkeypatch.setattr(mangafire_vrf, "_call", _hang)
    with pytest.raises(mangafire_vrf.MangaFireReadError, match="timed out"):
        mangafire_vrf.api_get("/titles/zx3")


@pytest.mark.parametrize("result,expected", [
    (err(403, "Invalid token.", "invalid_token"), True),
    (err(403, "Missing token."), True),                 # seen without a code
    (err(403, "Forbidden", "forbidden"), False),        # code wins over message
    ({"status": 403, "text": "<html>csrf token</html>"}, False),  # not the API's JSON
    (err(401, "Invalid token.", "invalid_token"), False),
])
def test_token_rejection_classification(result, expected):
    assert mangafire_vrf._is_token_rejection(result) is expected


# ────────────────────────────────────────────────────────────────────────
# _SignerSession.get_many: token rejection, clock, stale page
# ────────────────────────────────────────────────────────────────────────

class _ScriptedSession(mangafire_vrf._SignerSession):
    """A session whose bootstrap always succeeds and whose in-page batches are
    scripted. get_many's control flow runs for real."""

    def __init__(self, batches, *, offsets=(0,), builds=("b1", "b2")):
        super().__init__()
        self.batches = list(batches)
        self.offsets = list(offsets)
        self.builds = list(builds)
        self.bootstraps = []
        self.sent = []

    def _bootstrap(self, *, force=False):
        n = len(self.bootstraps)
        self.bootstraps.append(force)
        self._ready = True
        self._reader_info = {
            "offsetS": self.offsets[min(n, len(self.offsets) - 1)],
            "build": self.builds[min(n, len(self.builds) - 1)],
        }
        return True

    def _run_batch(self, payload, gap_ms):
        self.sent.append([p for p, _ in payload])
        return self.batches.pop(0)


def test_token_rejection_rebootstraps_once_and_resends_only_rejected():
    """The site redeployed mid-run: one fresh navigation + scan, and only the
    rejected reads go again (the others already have their answers)."""
    s = _ScriptedSession([
        [ok({"a": 1}), err(403, "Invalid token.", "invalid_token")],
        [ok({"b": 2})],
    ])
    out = s.get_many([("/a", []), ("/b", [])])
    assert out == [ok({"a": 1}), ok({"b": 2})]
    assert s.bootstraps == [False, True]
    assert s.sent == [["/a", "/b"], ["/b"]]


def test_second_rejection_names_the_build_change():
    s = _ScriptedSession([
        [err(403, "Invalid token.", "invalid_token")],
        [err(403, "Invalid token.", "invalid_token")],
    ])
    with pytest.raises(mangafire_vrf.MangaFireSigningError, match=r"b1 -> b2"):
        s.get_many([("/a", [])])
    assert s.bootstraps == [False, True]


def test_off_clock_is_named_and_skips_the_rebootstrap():
    """Tokens are timed by the device clock, so a fresh scan cannot help;
    the message must point at the clock (decision D1: report, never patch)."""
    s = _ScriptedSession([[err(403, "Invalid token.", "invalid_token")]], offsets=(-3600,))
    with pytest.raises(mangafire_vrf.MangaFireSigningError, match=r"3600s ahead of"):
        s.get_many([("/a", [])])
    assert s.bootstraps == [False], "re-bootstrapped although the clock was the cause"


def test_small_clock_offset_still_gets_the_rebootstrap():
    s = _ScriptedSession([[err(403, "Invalid token.", "invalid_token")], [ok({})]], offsets=(30,))
    assert s.get_many([("/a", [])]) == [ok({})]
    assert s.bootstraps == [False, True]


def test_cloudflare_page_mid_run_marks_the_reader_stale():
    """The read itself is retryable (api_get_many raises); the next call must
    re-navigate (re-running the Cloudflare check) instead of reusing the page."""
    s = _ScriptedSession([[{"status": 403, "text": "<html>Just a moment...</html>"}]])
    s.get_many([("/a", [])])
    assert s._ready is False


def test_failed_evaluate_is_a_read_error_and_marks_stale():
    class _Broken(mangafire_vrf._SignerSession):
        def _eval(self, script, arg=mangafire_vrf._EVAL_NOARG):
            raise RuntimeError("Execution context was destroyed")

    s = _Broken()
    s._ready = True
    with pytest.raises(mangafire_vrf.MangaFireReadError):
        s._run_batch([["/a", []]], 0)
    assert s._ready is False


def test_bootstrap_failure_names_each_part_found():
    """The triage line from memory diagnosing-site-changes: chunks but no
    signer means the export changed shape — say so, not just 'no signer'."""
    msg = mangafire_vrf._describe_bootstrap(
        {"chunks": 4, "entries": 1, "axios": True, "signer": "", "page": "readyState=complete"}
    )
    assert "chunks 4" in msg and "axios yes" in msg and "signer no" in msg
    assert "decoder no" in mangafire_vrf._describe_bootstrap(
        {"chunks": 4, "axios": True, "signer": "polyfill.js#a", "decoder": False}
    )


def test_bootstrap_probe_token_failure_with_off_clock_names_the_clock():
    msg = mangafire_vrf._describe_bootstrap(
        {"chunks": 4, "axios": True, "signer": "p.js#a", "probeStatus": 403,
         "probeCode": "invalid_token", "offsetS": 900}
    )
    assert msg.startswith("MangaFire rejected the API token because this device's clock is 900s behind")


def test_legacy_token_cache_is_deleted(monkeypatch, tmp_path):
    """Tokens expire in minutes now; every entry of the old disk cache is a
    guaranteed 403. Deleting it must be idempotent."""
    monkeypatch.setenv("AIO_MANGAFIRE_PROFILE_DIR", str(tmp_path))
    (tmp_path / "vrf-cache.json").write_text("{}", encoding="utf-8")
    mangafire_vrf._discard_legacy_token_cache()
    assert not (tmp_path / "vrf-cache.json").exists()
    mangafire_vrf._discard_legacy_token_cache()


def test_bootstrap_never_imports_the_entry_chunk():
    """Importing the entry (`main-*.js`) in Patchright's isolated world boots a
    second copy of the app, which wipes the live page (measured 2026-12-03:
    page body ~160 000 chars → 141). The scan must skip it; this pins the guard
    in the JS the bootstrap sends."""
    js = mangafire_vrf._BOOTSTRAP_JS
    assert "if (entries.has(u)) continue;" in js
    assert js.index("if (entries.has(u)) continue;") < js.index("await import(u)")


# ────────────────────────────────────────────────────────────────────────
# Handler: v2 mapping and the list contract
# ────────────────────────────────────────────────────────────────────────

def test_detail_maps_the_v2_fields(handler, reader):
    fake = reader(lambda p, q: ok({"data": {
        "id": "zx3", "slug": "psyren", "url": "/title/zx3-psyren", "title": "PSYREN",
        "status": "finished", "year": 2007, "poster": {"large": "https://s/p.webp"},
        "synopsis_html": "A &quot;game&quot;.<br>Two.", "alt_titles": ["サイレン", " "],
        "authors": [{"name": "Iwashiro"}], "artists": [{"name": "Iwashiro"}],
        "genres": [{"name": "Action"}, {"title": "v1-shaped, ignored"}],
        "languages": ["en", "ja"], "has_volumes": True,
    }}))
    ctx = handler.fetch_comic_context("https://mangafire.to/manga/psyren.zx3", object(), _no_http)
    c = ctx.comic
    assert fake.paths == ["/titles/zx3"]
    assert (ctx.identifier, c["title"], c["status"], c["year"]) == ("zx3", "PSYREN", "Completed", 2007)
    assert c["authors"] == ["Iwashiro"] and c["artists"] == ["Iwashiro"] and c["genres"] == ["Action"]
    assert c["alt_names"] == ["サイレン"]
    assert c["desc"] == 'A "game".\nTwo.'
    assert c["_has_volumes"] is True
    assert c["url"] == "https://mangafire.to/title/zx3-psyren"


def test_unknown_series_raises(handler, reader):
    reader(lambda p, q: err(404, "Not found."))
    with pytest.raises(RuntimeError, match="empty/invalid detail"):
        handler.fetch_comic_context("https://mangafire.to/title/zzzz-x", object(), _no_http)


def test_chapters_page_one_then_rest_in_one_batch(handler, reader, monkeypatch):
    monkeypatch.setattr(mangafire, "_MF_DELAY_REQUEST", 0.0)
    pages = {
        1: [_chapter_row("a1", 1, "unofficial", 5), _chapter_row("a2", 1, "official", 3)],
        2: [_chapter_row("b1", 2)],
        3: [_chapter_row("c1", 2.5, "unofficial")],
    }
    fake = reader(_paged(pages))
    chapters = handler.get_chapters(_ctx(), object(), "en", _no_http)

    assert len(fake.batches) == 2, "pages 2..N must go in ONE batch"
    first_specs, _ = fake.batches[0]
    assert dict(first_specs[0][1]) == {"language": "en", "sort": "number", "order": "asc",
                                       "limit": 100, "page": 1, "with_total": 1}
    rest_specs, _ = fake.batches[1]
    assert [dict(q)["page"] for _p, q in rest_specs] == [2, 3]
    assert [c["chap"] for c in chapters] == ["1", "2", "2.5"]
    one = chapters[0]
    assert one["hid"] == "a2", "official scan should win over unofficial"
    assert one["url"] == "https://mangafire.to/title/zx3-psyren/chapter/a2"
    assert one["uploaded"] == 3


def test_throttle_reaches_inside_the_batch(handler, reader, monkeypatch):
    """MANGAFIRE_DELAY_REQUEST must space reads inside a batch too, or
    batching would silently bypass it."""
    monkeypatch.setattr(mangafire, "_MF_DELAY_REQUEST", 0.25)
    monkeypatch.setattr(mangafire.time, "sleep", lambda s: None)
    fake = reader(_paged({1: [_chapter_row("a", 1)], 2: [_chapter_row("b", 2)]}))
    handler.get_chapters(_ctx(), object(), "en", _no_http)
    assert fake.batches[1][1] == 0.25


def test_failing_list_page_raises_instead_of_truncating(handler, reader):
    """THE contract change: a list page that fails must not end the list early.
    A short list is persisted as the series' chapter set."""
    route = _paged({1: [_chapter_row("a", 1)], 2: [_chapter_row("b", 2)], 3: [_chapter_row("c", 3)]})
    reader(lambda p, q: {"status": 503} if q["page"] == 2 else route(p, q))
    with pytest.raises(mangafire_vrf.MangaFireReadError):
        handler.get_chapters(_ctx(), object(), "en", _no_http)


def test_unexpected_4xx_on_a_list_page_raises(handler, reader):
    route = _paged({1: [_chapter_row("a", 1)], 2: [_chapter_row("b", 2)]})
    reader(lambda p, q: err(400, "Bad page.") if q["page"] == 2 else route(p, q))
    with pytest.raises(mangafire.MangaFireApiAnswerError, match="HTTP 400"):
        handler.get_chapters(_ctx(), object(), "en", _no_http)


def test_list_that_grows_mid_read_is_followed_to_its_end(handler, reader):
    """A chapter uploaded between page 1 and the batch pushes a row past the
    last_page page 1 promised; that page then says has_more."""
    def route(path, q):
        n = int(q["page"])
        rows = {1: [_chapter_row("a", 1)], 2: [_chapter_row("b", 2)], 3: [_chapter_row("c", 3)]}[n]
        meta = {"page": n, "has_more": n < 3}
        if n == 1:
            meta.update(last_page=2)
        return ok({"data": rows, "meta": meta})
    fake = reader(route)
    assert [c["chap"] for c in handler.get_chapters(_ctx(), object(), "en", _no_http)] == ["1", "2", "3"]
    assert len(fake.batches) == 3


def test_list_without_last_page_reads_sequentially(handler, reader):
    reader(_paged({1: [_chapter_row("a", 1)], 2: [_chapter_row("b", 2)]}, total_pages=False))
    assert [c["chap"] for c in handler.get_chapters(_ctx(), object(), "en", _no_http)] == ["1", "2"]


def test_chapter_images_read_the_nested_page_list(handler, reader):
    reader(lambda p, q: ok({"data": {"pages": {"items": [
        {"url": "https://cdn/1.jpg"}, {"url": ""}, {"nourl": 1}, {"url": "https://cdn/2.jpg"},
    ]}}}))
    assert handler.get_chapter_images({"hid": "nxnxx0y"}, object(), _no_http) == [
        "https://cdn/1.jpg", "https://cdn/2.jpg",
    ]


def test_missing_chapter_is_empty_not_an_error(handler, reader):
    reader(lambda p, q: err(404, "Not found."))
    assert handler.get_chapter_images({"hid": "gone"}, object(), _no_http) == []


def test_download_path_propagates_reader_failure(handler, monkeypatch):
    """Download paths must fail LOUDLY. Returning [] would make pages_total==0,
    and the completeness gate never fires on a zero-page chapter — the
    empty_content trap documented for comix."""
    def _boom(*a, **k):
        raise mangafire_vrf.MangaFireSigningError("no browser")
    monkeypatch.setattr(mangafire_vrf, "_call", _boom)
    with pytest.raises(mangafire_vrf.MangaFireSigningError):
        handler.get_chapter_images({"hid": "123"}, object(), _no_http)


# ────────────────────────────────────────────────────────────────────────
# Handler: search
# ────────────────────────────────────────────────────────────────────────

def test_search_maps_v2_rows(handler, reader):
    fake = reader(lambda p, q: ok({"data": [
        {"id": "zx3", "title": "PSYREN", "url": "/title/zx3-psyren", "latest_chapter": 146,
         "year": 2007, "poster": {"medium": "https://s/m.webp"}},
        {"id": "zx3", "title": "dup", "url": "/title/zx3-psyren?x=1"},
    ], "meta": {"has_more": False}}))
    hits = handler.search("psyren", object(), _no_http, limit=5)
    assert fake.batches[0][0] == [("/titles", [("keyword", "psyren"), ("limit", 5)])]
    assert [(h.title, h.url, h.chapter_count_hint, h.year) for h in hits] == [
        ("PSYREN", "https://mangafire.to/title/zx3-psyren", 146, 2007),
    ]


def test_search_degrades_to_empty_without_a_reader(handler, monkeypatch):
    """Raising here would let search_orchestrator's persistent ProbeFailureCache
    blocklist mangafire.to for an hour (threshold 2, TTL 1h) — including after
    the user installs the missing browser dependency. Same deliberate override
    of base.py:search's propagate rule that sites/comix.py:search makes."""
    def _boom(*a, **k):
        raise mangafire_vrf.MangaFireSigningError("no browser")
    monkeypatch.setattr(mangafire_vrf, "_call", _boom)
    assert handler.search("frieren", object(), _no_http, limit=5) == []


def test_search_propagates_a_retryable_failure(handler, reader):
    """A 5xx is the site being down: the orchestrator's failure cache should
    see it, as it saw make_request's HTTP errors before."""
    reader(lambda p, q: {"status": 502})
    with pytest.raises(mangafire_vrf.MangaFireReadError):
        handler.search("frieren", object(), _no_http, limit=5)


def test_search_4xx_is_no_hits_not_a_site_failure(handler, reader):
    """A 4xx for one query (422 on an odd keyword, say) is not the site being
    down; raising would cost mangafire a ProbeFailureCache strike. Same
    contract search had before the API moved into the browser."""
    reader(lambda p, q: err(422, "The keyword field is invalid."))
    assert handler.search("??", object(), _no_http, limit=5) == []


def test_search_reports_busy_when_contention_defeated_it(handler, monkeypatch):
    def _boom(*a, **k):
        raise mangafire_vrf.MangaFireSigningError("profile held")
    monkeypatch.setattr(mangafire_vrf, "_call", _boom)
    monkeypatch.setattr(mangafire_vrf, "_PROFILE_CONTENDED", True)
    with pytest.raises(SiteBusyError) as exc:
        handler.search("frieren", object(), _no_http, limit=5)
    assert exc.value.reason == "profile_busy"


def test_search_reports_busy_when_a_contended_read_fails(handler, reader, monkeypatch):
    """On a temporary profile a failed read is typically a Cloudflare check
    only the shared profile's saved session passes: contention, not the site."""
    monkeypatch.setattr(mangafire_vrf, "_PROFILE_CONTENDED", True)
    reader(lambda p, q: {"status": 403, "text": "<html>Just a moment...</html>"})
    with pytest.raises(SiteBusyError):
        handler.search("frieren", object(), _no_http, limit=5)


# ────────────────────────────────────────────────────────────────────────
# hardening: token 403 is deterministic, not congestion
# ────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("message", ["Missing token.", "Invalid token."])
def test_token_403_is_not_rate_limiting(message):
    """Retrying is pure wasted wall-clock (~84s at 12/24/48s backoff) for a
    response that is deterministic."""
    resp = FakeResponse(403, {"message": message})
    assert _is_api_token_rejection(resp) is True
    assert looks_like_cloudflare_rate_limit(resp) is False


def test_ordinary_403_still_reads_as_rate_limiting():
    """The narrow token carve-out must not defeat real Cloudflare blocks."""
    resp = FakeResponse(403, {"message": "Forbidden"})
    assert _is_api_token_rejection(resp) is False
    assert looks_like_cloudflare_rate_limit(resp) is True


def test_html_403_mentioning_token_is_still_rate_limiting():
    """Only a JSON body counts. An HTML challenge page that happens to contain
    the word 'token' is a block, not a signature error."""
    resp = FakeResponse(
        403, None, ctype="text/html", text="<html>csrf token missing</html>"
    )
    assert _is_api_token_rejection(resp) is False
    assert looks_like_cloudflare_rate_limit(resp) is True


def test_404_never_reads_as_rate_limiting():
    assert looks_like_cloudflare_rate_limit(FakeResponse(404, {})) is False


# ────────────────────────────────────────────────────────────────────────
# No-browser handling
#
# CI has no Chromium. Before these landed, every _api_get retried the whole
# launch, so a 13-page chapter list paid 13 failed launches and printed
# Playwright's install banner 13 times.
# ────────────────────────────────────────────────────────────────────────

def test_env_kill_switch_blocks_launch(monkeypatch):
    """tests/conftest.py sets this for the whole suite so no unit test can
    silently boot a browser (and reach the network) via a handler call."""
    monkeypatch.setenv("AIO_MANGAFIRE_NO_SIGNER", "1")
    session = mangafire_vrf._SignerSession()
    assert session._start() is False
    assert "AIO_MANGAFIRE_NO_SIGNER" in (session._unavailable or "")


def test_unavailable_verdict_is_sticky(monkeypatch):
    """Once we know there's no usable browser, later calls must not re-attempt
    the launch. Proven by removing the env var that caused the first refusal:
    a non-sticky implementation would happily try again."""
    monkeypatch.setenv("AIO_MANGAFIRE_NO_SIGNER", "1")
    session = mangafire_vrf._SignerSession()
    assert session._start() is False

    monkeypatch.delenv("AIO_MANGAFIRE_NO_SIGNER", raising=False)
    monkeypatch.setattr(
        session,
        "_cleanup",
        lambda: (_ for _ in ()).throw(AssertionError("relaunch attempted")),
    )
    assert session._start() is False


def test_unavailable_reason_is_collapsed_to_one_line():
    """Playwright's launch error embeds a multi-line ASCII banner; this string
    ends up inside an exception message, so it must stay short and flat."""
    session = mangafire_vrf._SignerSession()
    session._mark_unavailable("launch failed:\n\n  ╔═══╗\n  ║ x ║\n" + "y" * 500)
    reason = session._unavailable or ""
    assert "\n" not in reason
    assert len(reason) <= 200
    assert reason.startswith("launch failed:")


# ────────────────────────────────────────────────────────────────────────
# Cloudflare
#
# mangafire.to went behind a Managed Challenge sitewide (including /api/*)
# around 2026-08-16. The original symptom was a lie: _bootstrap navigated to
# the homepage, landed on the interstitial, ran its module scan against it and
# reported "no vrf signer among 0 module candidates" — blaming the signer for a
# network-level block. Nothing below lets that happen again.
# ────────────────────────────────────────────────────────────────────────

CF_INTERSTITIAL = (
    "<!DOCTYPE html><html lang=\"en-US\"><head><title>Just a moment...</title>"
    "<meta name=\"robots\" content=\"noindex,nofollow\"></head><body>"
    "Enable JavaScript and cookies to continue. cf_chl_opt "
    "challenge-platform</body></html>"
)


class _FakeSession(mangafire_vrf._SignerSession):
    """A session whose browser is entirely faked out.

    Subclasses rather than mocks because the things under test are the CONTROL
    FLOW decisions (_ensure_cleared's gates, _bootstrap's ordering), and those
    have to run for real.
    """

    def __init__(self, html=CF_INTERSTITIAL):
        super().__init__()
        self.html = html
        self.evals = []
        self.gotos = []
        self.started = False

    def _start(self, headless=None, *, _ua_relaunch=False):
        self.started = True
        return True

    def _page_html(self):
        return self.html

    def _page_title(self):
        return "Just a moment..."

    def _goto(self, url):
        self.gotos.append(url)

    def _eval(self, script, arg=mangafire_vrf._EVAL_NOARG):
        self.evals.append(script)
        return None


@pytest.fixture(autouse=True)
def _no_interactive_cf(monkeypatch):
    """A test that opens a browser window is a test that hangs CI. The seam is
    the same one the shipping code reads, so this also proves the seam works."""
    monkeypatch.setenv("AIO_MANGAFIRE_NO_INTERACTIVE_CF", "1")
    monkeypatch.setattr(mangafire_vrf, "_CF_SOLVES_DONE", 0, raising=False)
    monkeypatch.setattr(mangafire_vrf, "_CF_FAILURES", 0, raising=False)
    monkeypatch.setattr(mangafire_vrf, "_CF_LAST_PROMPT_AT", 0.0, raising=False)


def test_interstitial_is_detected_as_a_challenge():
    assert _FakeSession()._challenged() is True


def test_real_page_is_not_a_challenge():
    html = "<html><body><script type='module' src='/x.js'></script></body></html>"

    class _Clean(_FakeSession):
        def _page_title(self):
            return "MangaFire"

    assert _Clean(html)._challenged() is False


def test_bootstrap_never_probes_modules_while_challenged(monkeypatch):
    """THE regression. The module scan must not run against the interstitial —
    that is what produced "no vrf signer among 0 module candidates"."""
    session = _FakeSession()
    monkeypatch.setattr(mangafire_vrf, "_CF_AUTO_CLEAR_TIMEOUT_S", 0.0)
    assert session._bootstrap() is False
    # _alive()'s liveness probe is fine and runs before the navigation; what
    # must never run is the module scan itself.
    assert mangafire_vrf._BOOTSTRAP_JS not in session.evals, (
        "ran the module scan on a Cloudflare interstitial"
    )


def test_background_operation_never_opens_a_window(monkeypatch):
    """search / --list-chapters / the library update-check must fail cleanly
    rather than demand a human. The permission is context-scoped and defaults
    to False, so this is the shipping default, not a special case."""
    from sites import crawlee_utils

    session = _FakeSession()
    monkeypatch.setattr(mangafire_vrf, "_CF_AUTO_CLEAR_TIMEOUT_S", 0.0)
    monkeypatch.setattr(crawlee_utils, "interactive_solve_allowed", lambda: False)

    def _boom():
        raise AssertionError("opened a solver from a background operation")

    monkeypatch.setattr(session, "_solve_cf_via_zendriver", _boom)
    monkeypatch.setattr(session, "_solve_cf_headed", _boom)
    assert session._ensure_cleared() is False


def test_cf_verdict_is_sticky_so_later_calls_dont_re_poll(monkeypatch):
    """A 20s auto-clear poll per API call would turn one wall into a very slow
    wall. One verdict per process."""
    from sites import crawlee_utils

    session = _FakeSession()
    monkeypatch.setattr(mangafire_vrf, "_CF_AUTO_CLEAR_TIMEOUT_S", 0.0)
    monkeypatch.setattr(crawlee_utils, "interactive_solve_allowed", lambda: False)
    assert session._ensure_cleared() is False
    assert session._cf_blocked

    calls = []
    monkeypatch.setattr(session, "_challenged", lambda: calls.append(1) or True)
    assert session._ensure_cleared() is False
    assert calls == [], "re-polled after a sticky Cloudflare verdict"


def test_cf_block_names_cloudflare_in_the_reader_error(monkeypatch):
    """The message must name the real cause: 'could not read the MangaFire
    API (browser-backed reader unavailable)' would send the user looking at
    the reader for a network-level block."""
    from sites import crawlee_utils

    session = _FakeSession()
    monkeypatch.setattr(mangafire_vrf, "_CF_AUTO_CLEAR_TIMEOUT_S", 0.0)
    monkeypatch.setattr(crawlee_utils, "interactive_solve_allowed", lambda: False)
    session._ensure_cleared()

    with pytest.raises(mangafire_vrf.MangaFireSigningError) as exc:
        session.get_many([("/titles/kjp9", [])])
    assert "Cloudflare" in str(exc.value)
    assert mangafire_vrf._BOOTSTRAP_JS not in session.evals


def test_no_interactive_env_blocks_the_prompt():
    assert mangafire_vrf._may_prompt() == "disabled"


def test_a_decline_stops_the_nagging(monkeypatch):
    monkeypatch.delenv("AIO_MANGAFIRE_NO_INTERACTIVE_CF", raising=False)
    assert mangafire_vrf._may_prompt() is None  # claims the slot
    mangafire_vrf._record_prompt_outcome(False)
    assert mangafire_vrf._may_prompt() == "already_declined"


def test_a_success_does_not_count_against_the_budget(monkeypatch):
    """One run can legitimately need more than one solve; only declines should
    spend the allowance."""
    monkeypatch.delenv("AIO_MANGAFIRE_NO_INTERACTIVE_CF", raising=False)
    mangafire_vrf._record_prompt_outcome(True)
    monkeypatch.setattr(mangafire_vrf, "_CF_LAST_PROMPT_AT", 0.0)
    assert mangafire_vrf._may_prompt() is None


# ────────────────────────────────────────────────────────────────────────
# Launch identity — the two levers, neither sufficient alone
# ────────────────────────────────────────────────────────────────────────

def test_launch_uses_both_channel_and_ua_pin():
    import inspect

    src = inspect.getsource(mangafire_vrf._SignerSession._start)
    assert "channel=_bid.BROWSER_CHANNEL" in src
    assert 'ctx_kwargs["user_agent"]' in src
    # An install that doesn't know the channel must still launch.
    assert "_launch(**ctx_kwargs)" in src, "channel launch needs a fallback"


def test_ua_reconciliation_reads_the_browser_not_the_page():
    import inspect

    from sites import browser_identity

    assert "Browser.getVersion" in inspect.getsource(
        browser_identity.probe_true_user_agent
    )
    src = inspect.getsource(mangafire_vrf._SignerSession._start)
    assert 'evaluate("navigator.userAgent")' not in src


def test_ua_relaunch_is_bounded():
    import inspect

    sig = inspect.signature(mangafire_vrf._SignerSession._start)
    assert "_ua_relaunch" in sig.parameters


def test_background_block_does_not_poison_a_later_foreground_download(monkeypatch):
    """One process holds BOTH contexts: a --multi-source run probes with the
    interactive permission explicitly off (sites/match_session.py) and
    then downloads with it on, against the same module-global _SignerSession.
    A sticky background verdict would fail every call of the download that
    follows the probe."""
    from sites import crawlee_utils

    session = _FakeSession()
    monkeypatch.setattr(mangafire_vrf, "_CF_AUTO_CLEAR_TIMEOUT_S", 0.0)

    # Probe phase: not allowed to prompt -> blocked, but only provisionally.
    monkeypatch.setattr(crawlee_utils, "interactive_solve_allowed", lambda: False)
    assert session._ensure_cleared() is False
    assert session._cf_blocked_background is True

    # Download phase: permission granted, and the challenge has since cleared.
    monkeypatch.setattr(crawlee_utils, "interactive_solve_allowed", lambda: True)
    monkeypatch.setattr(session, "_challenged", lambda: False)
    assert session._ensure_cleared() is True, "background verdict poisoned the download"
    assert session._cf_blocked is None


def test_a_real_block_stays_sticky(monkeypatch):
    """The re-open rule must NOT resurrect a verdict reached while we were
    allowed to prompt — that one is final, and re-polling it costs the
    auto-clear wait on every later call."""
    from sites import crawlee_utils

    session = _FakeSession()
    monkeypatch.setattr(mangafire_vrf, "_CF_AUTO_CLEAR_TIMEOUT_S", 0.0)
    monkeypatch.setattr(crawlee_utils, "interactive_solve_allowed", lambda: True)
    monkeypatch.setattr(crawlee_utils, "cf_solver_available", lambda **kw: False)
    monkeypatch.setattr(session, "_solve_cf_headed", lambda: False)
    monkeypatch.delenv("AIO_MANGAFIRE_NO_INTERACTIVE_CF", raising=False)

    assert session._ensure_cleared() is False
    assert session._cf_blocked_background is False

    calls = []
    monkeypatch.setattr(session, "_challenged", lambda: calls.append(1) or True)
    assert session._ensure_cleared() is False
    assert calls == [], "re-polled a final Cloudflare verdict"


# ────────────────────────────────────────────────────────────────────────
# Channel launch retry
#
# Chromium locks its user-data-dir and this profile is shared by every process
# the app spawns (a search and each download run are separate aio-dl.py
# processes: electron/core/engine-host.js and electron/core/runs-host.js). A
# collision makes Chrome self-exit with exitCode=21, which Playwright surfaces
# as TargetClosedError — nothing like "unsupported channel", but it hit the same
# except branch and permanently downgraded the run's identity. Observed live
# 2026-08-20.
# ────────────────────────────────────────────────────────────────────────

def _fake_patchright(monkeypatch, outcomes, launches=None):
    """Drive _start against a fake Playwright. *outcomes* is one entry per
    launch call: an Exception to raise, or None to succeed. Returns the list
    that records the `channel` kwarg of each attempt. *launches*, when given,
    also receives (profile_dir, kwargs) per attempt."""
    attempts = []

    class _Page:
        def is_closed(self):
            return False

    class _Context:
        def __init__(self):
            self.pages = [_Page()]

        def new_cdp_session(self, page):
            raise RuntimeError("no cdp in the fake")

        def close(self):
            pass

    class _Chromium:
        def launch_persistent_context(self, profile, **kw):
            attempts.append(kw.get("channel"))
            if launches is not None:
                launches.append((profile, kw))
            outcome = outcomes[len(attempts) - 1]
            if isinstance(outcome, BaseException):
                raise outcome
            return _Context()

    class _PW:
        chromium = _Chromium()

        def stop(self):
            pass

    import patchright.sync_api as psa

    monkeypatch.setattr(psa, "sync_playwright", lambda: type("F", (), {"start": lambda s: _PW()})())
    monkeypatch.setattr(mangafire_vrf, "_CHANNEL_RETRY_DELAY_S", 0.0)
    return attempts


def test_transient_launch_failure_retries_and_keeps_the_channel(monkeypatch, tmp_path):
    """A profile collision must cost a retry, not the run's identity.

    The live failure: Chrome self-exits with exitCode=21 when another AIO
    process holds the shared user-data-dir, Playwright reports TargetClosedError,
    and the first cut of this code downgraded to channel-less headless for the
    WHOLE process — reintroducing the HeadlessChrome client-hint leak the channel
    exists to remove.
    """
    monkeypatch.setenv("AIO_MANGAFIRE_PROFILE_DIR", str(tmp_path))
    monkeypatch.delenv("AIO_MANGAFIRE_NO_SIGNER", raising=False)
    collision = RuntimeError(
        "BrowserType.launch_persistent_context: Target page, context or browser "
        "has been closed <process did exit: exitCode=21>"
    )
    attempts = _fake_patchright(monkeypatch, [collision, None])

    session = mangafire_vrf._SignerSession()
    assert session._start() is True
    assert attempts == ["chromium", "chromium"], (
        "the retry dropped the channel instead of retrying it"
    )


def test_unsupported_channel_downgrades_immediately(monkeypatch, tmp_path):
    """The opposite case must NOT burn retries: a build that cannot do the
    channel will never start doing it."""
    monkeypatch.setenv("AIO_MANGAFIRE_PROFILE_DIR", str(tmp_path))
    monkeypatch.delenv("AIO_MANGAFIRE_NO_SIGNER", raising=False)
    attempts = _fake_patchright(
        monkeypatch, [RuntimeError('Unsupported channel "chromium"'), None]
    )

    session = mangafire_vrf._SignerSession()
    assert session._start() is True
    assert attempts == ["chromium", None], "expected one attempt then a downgrade"


def test_persistent_failure_eventually_downgrades(monkeypatch, tmp_path):
    """The fallback must still exist — a profile held for the whole run has to
    degrade to a working browser rather than failing the download."""
    monkeypatch.setenv("AIO_MANGAFIRE_PROFILE_DIR", str(tmp_path))
    monkeypatch.delenv("AIO_MANGAFIRE_NO_SIGNER", raising=False)
    boom = lambda: RuntimeError("Target page, context or browser has been closed")
    attempts = _fake_patchright(
        monkeypatch,
        [boom() for _ in range(mangafire_vrf._CHANNEL_LAUNCH_ATTEMPTS)] + [None],
    )

    session = mangafire_vrf._SignerSession()
    assert session._start() is True
    assert attempts[-1] is None, "never downgraded"
    assert attempts.count("chromium") == mangafire_vrf._CHANNEL_LAUNCH_ATTEMPTS


def test_target_closed_is_not_read_as_unsupported_channel():
    """The classifier is the whole fix: a transient collision must not look like
    an incompatible build."""
    transient = Exception(
        "TargetClosedError: BrowserType.launch_persistent_context: Target page, "
        "context or browser has been closed ... <process did exit: exitCode=21>"
    )
    assert mangafire_vrf._channel_unsupported(transient) is False


def test_genuine_channel_incompatibility_is_recognised():
    for msg in (
        "Unsupported channel \"chromium\"",
        "Chromium distribution 'chromium' is not supported",
        "browserType.launchPersistentContext: Executable doesn't exist at ...",
        "launch_persistent_context() got an unexpected keyword argument 'channel'",
    ):
        assert mangafire_vrf._channel_unsupported(Exception(msg)) is True, msg


def test_channel_launch_retries_before_giving_up():
    import inspect

    src = inspect.getsource(mangafire_vrf._SignerSession._start)
    assert "_CHANNEL_LAUNCH_ATTEMPTS" in src
    assert "_channel_unsupported" in src
    assert mangafire_vrf._CHANNEL_LAUNCH_ATTEMPTS >= 2


# ────────────────────────────────────────────────────────────────────────
# Profile contention (2026-08-20)
#
# The reported bug: library update checks failed on every mangafire series
# while ordinary downloads succeeded. Cause, measured rather than guessed —
# the desktop sweep runs up to 8 concurrent `--list-chapters` PROCESSES, and
# the two launches are DIFFERENT BINARIES with different lock behaviour:
#
#   channel="chromium"  -> full Chromium            -> REFUSES a held profile
#   channel-less        -> chromium_headless_shell  -> GETS IN ANYWAY
#
# So under contention the "graceful degradation" fallback was guaranteed to be
# taken and guaranteed to succeed, trading the clean identity for one that
# announces HeadlessChrome in Sec-CH-UA, userAgentData.brands AND
# fullVersionList. Cloudflare then never auto-clears, and a background
# operation may not ask a human — hence the asymmetry with downloads.
# ────────────────────────────────────────────────────────────────────────

def test_profile_is_claimed_before_any_launch(monkeypatch, tmp_path):
    """Ordering IS the fix. A launch attempted before the claim is exactly the
    race that let the fallback binary in behind a peer's back."""
    monkeypatch.setenv("AIO_MANGAFIRE_PROFILE_DIR", str(tmp_path))
    monkeypatch.delenv("AIO_MANGAFIRE_NO_SIGNER", raising=False)
    order = []
    attempts = _fake_patchright(monkeypatch, [None])

    session = mangafire_vrf._SignerSession()
    real_acquire = session._acquire_profile

    def _traced_acquire():
        order.append("claim")
        return real_acquire()

    monkeypatch.setattr(session, "_acquire_profile", _traced_acquire)

    import patchright.sync_api as psa
    real_pw = psa.sync_playwright

    def _traced_pw():
        order.append("playwright")
        return real_pw()

    monkeypatch.setattr(psa, "sync_playwright", _traced_pw)

    assert session._start() is True
    session.close()
    assert order and order[0] == "claim", f"launched before claiming: {order}"
    assert attempts == ["chromium"]


def test_contention_never_downgrades_the_identity(monkeypatch, tmp_path):
    """THE regression guard. When a peer holds the profile we must not launch
    AT ALL — least of all the channel-less fallback, which is the one binary
    that would succeed and leave the run detectable for its whole lifetime."""
    monkeypatch.setenv("AIO_MANGAFIRE_PROFILE_DIR", str(tmp_path))
    monkeypatch.delenv("AIO_MANGAFIRE_NO_SIGNER", raising=False)
    attempts = _fake_patchright(monkeypatch, [None, None, None, None])

    session = mangafire_vrf._SignerSession()
    monkeypatch.setattr(session, "_acquire_profile", lambda: False)

    assert session._start() is False
    assert attempts == [], "launched a browser onto a profile a peer holds"


def test_contention_is_not_a_sticky_verdict(monkeypatch, tmp_path):
    """A busy peer is the one launch failure that is purely transient: it exits
    and the next call works. Marking it sticky (like a missing browser binary)
    would disable the signer for the rest of a run that is about to be fine."""
    monkeypatch.setenv("AIO_MANGAFIRE_PROFILE_DIR", str(tmp_path))
    monkeypatch.delenv("AIO_MANGAFIRE_NO_SIGNER", raising=False)
    attempts = _fake_patchright(monkeypatch, [None])

    session = mangafire_vrf._SignerSession()
    busy = {"v": True}

    def _acquire():
        if busy["v"]:
            return False
        session._profile_held = True
        return True

    monkeypatch.setattr(session, "_acquire_profile", _acquire)
    assert session._start() is False
    assert session._unavailable is None, "a busy peer was recorded as no-browser-here"

    busy["v"] = False
    assert session._start() is True, "the sticky verdict survived the peer exiting"
    assert attempts == ["chromium"]


def test_contention_error_names_the_real_cause(monkeypatch, tmp_path):
    """The user-facing string must say 'another AIO process', not blame the
    signer. The original report blamed a missing signer for a network block;
    the same class of misdiagnosis here would send someone reinstalling
    patchright to fix a lock."""
    monkeypatch.setenv("AIO_MANGAFIRE_PROFILE_DIR", str(tmp_path))

    class _BusyLock:
        # Every lock busy — the shared profile AND any temporary one — so this
        # is the "no fallback possible either" case.
        def acquire(self, _timeout, strict=False):
            return False

        def peek_owner(self):
            return 4321

    monkeypatch.setattr(mangafire_vrf._profile_lock, "get", lambda _p: _BusyLock())

    session = mangafire_vrf._SignerSession()
    assert session._acquire_profile() is False
    reason = mangafire_vrf._LAST_UNAVAILABLE_REASON or ""
    assert "another AIO process" in reason, reason


def test_cleanup_keeps_the_claim_and_close_releases_it(monkeypatch, tmp_path):
    """The teardown+relaunch dance (mode switch, UA relaunch) must happen inside
    ONE hold. Releasing between the halves would let a peer take the profile
    mid-handoff — in the worst case showing the user a verification window for a
    browser that is about to be replaced."""
    monkeypatch.setenv("AIO_MANGAFIRE_PROFILE_DIR", str(tmp_path))
    monkeypatch.delenv("AIO_MANGAFIRE_NO_SIGNER", raising=False)
    _fake_patchright(monkeypatch, [None, None])

    session = mangafire_vrf._SignerSession()
    assert session._start() is True
    assert session._profile_held is True

    session._cleanup()
    assert session._profile_held is True, "cleanup dropped the claim mid-relaunch"

    session.close()
    assert session._profile_held is False, "close() leaked the profile claim"
    assert mangafire_vrf._profile_lock.get(str(tmp_path)).held() is False


def test_failed_launch_hands_the_profile_back(monkeypatch, tmp_path):
    """A process that cannot launch must not keep peers queued behind it for its
    whole lifetime."""
    monkeypatch.setenv("AIO_MANGAFIRE_PROFILE_DIR", str(tmp_path))
    monkeypatch.delenv("AIO_MANGAFIRE_NO_SIGNER", raising=False)
    boom = RuntimeError("Executable doesn't exist at ...")
    _fake_patchright(monkeypatch, [boom, boom])

    session = mangafire_vrf._SignerSession()
    assert session._start() is False
    assert session._profile_held is False, "held the profile after failing to launch"
    assert mangafire_vrf._profile_lock.get(str(tmp_path)).held() is False


# ────────────────────────────────────────────────────────────────────────
# Identity degradation must not become permanent
# ────────────────────────────────────────────────────────────────────────

def test_the_fallback_binary_never_writes_the_ua_cache(monkeypatch, tmp_path):
    """chromium_headless_shell reports an UNREDUCED build (`147.0.7727.15`)
    where full Chromium reports `147.0.0.0`. Persisting that would pin the one
    UA shape no genuine Chrome ever sends — and make the cached value oscillate
    between the two binaries, where every flip costs a teardown + relaunch.
    That oscillation is what printed the channel-failure banner twice per series
    in the 2026-08-20 report."""
    import sites.browser_identity as bid

    monkeypatch.setenv("AIO_MANGAFIRE_PROFILE_DIR", str(tmp_path))
    monkeypatch.delenv("AIO_MANGAFIRE_NO_SIGNER", raising=False)
    # Channel launch fails for a non-channel reason -> the fallback is taken.
    boom = RuntimeError("Target page, context or browser has been closed")
    _fake_patchright(
        monkeypatch,
        [boom for _ in range(mangafire_vrf._CHANNEL_LAUNCH_ATTEMPTS)] + [None],
    )
    shell_ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) HeadlessChrome/147.0.7727.15 Safari/537.36"
    )
    monkeypatch.setattr(bid, "probe_true_user_agent", lambda c, p: shell_ua)
    written = []
    monkeypatch.setattr(
        bid, "remember_stable_user_agent", lambda d, ua: written.append(ua)
    )

    session = mangafire_vrf._SignerSession()
    assert session._start() is True
    assert session._identity_degraded is True
    assert written == [], f"the degraded launch poisoned the UA cache with {written}"
    session.close()


def test_a_clean_launch_still_writes_the_ua_cache(monkeypatch, tmp_path):
    """The guard above must not disable the reconciliation on the good path."""
    import sites.browser_identity as bid

    monkeypatch.setenv("AIO_MANGAFIRE_PROFILE_DIR", str(tmp_path))
    monkeypatch.delenv("AIO_MANGAFIRE_NO_SIGNER", raising=False)
    _fake_patchright(monkeypatch, [None])
    chan_ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) HeadlessChrome/147.0.0.0 Safari/537.36"
    )
    # Pre-seed the profile's UA cache with what this launch will probe, so the
    # pin already agrees and the one permitted reconciliation relaunch does not
    # fire. Without this the first run legitimately launches twice (probe, then
    # relaunch with the real value), which is a different path than this test is
    # about.
    (tmp_path / bid.UA_CACHE_FILENAME).write_text(
        bid.stabilize_user_agent(chan_ua), encoding="utf-8"
    )
    bid._UA_MEMO.pop(str(tmp_path), None)
    monkeypatch.setattr(bid, "probe_true_user_agent", lambda c, p: chan_ua)
    written = []
    monkeypatch.setattr(
        bid, "remember_stable_user_agent", lambda d, ua: written.append(ua)
    )

    session = mangafire_vrf._SignerSession()
    assert session._start() is True
    assert session._identity_degraded is False
    assert written == [bid.stabilize_user_agent(chan_ua)]
    session.close()


def test_both_launch_binaries_stabilize_to_one_user_agent():
    """The root fix for the oscillation: whichever binary ran, the cached and
    pinned UA must be identical, and must match what the HEADED handoff window
    presents — measured `Chrome/147.0.0.0` for both."""
    import sites.browser_identity as bid

    chan = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) HeadlessChrome/147.0.0.0 Safari/537.36"
    )
    shell = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) HeadlessChrome/147.0.7727.15 Safari/537.36"
    )
    headed = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36"
    )
    assert bid.stabilize_user_agent(chan) == bid.stabilize_user_agent(shell) == headed
    assert "HeadlessChrome" not in bid.stabilize_user_agent(shell)
    # Idempotent, and a UA already in reduced form is untouched — that is what
    # makes applying it unconditionally safe for comix too.
    assert bid.stabilize_user_agent(headed) == headed
    assert bid.stabilize_user_agent(bid.FALLBACK_UA) == bid.FALLBACK_UA


# ────────────────────────────────────────────────────────────────────────
# Temporary profiles (2026-10-17)
#
# The reported bug: a Search-tab search silently lost mangafire whenever another
# AIO process held the browser profile — the search waited 25s, gave up, and
# counted against mangafire as a "slow" site. A download holds the profile for
# minutes, so no wait could ever fix that. Now a background op (search, update
# check) launches on a private temporary profile instead, a download waits and
# then does the same, and a contended failure reports "busy" instead of
# nothing. See the TEMPORARY PROFILES block in sites/mangafire_vrf.py.
#
# Contention has to come from ANOTHER process: the lock is reentrant within one,
# so a same-process "peer" would simply be granted the lock.
# ────────────────────────────────────────────────────────────────────────

import contextlib
import os
import subprocess
import sys
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def _fresh_contention_flag(monkeypatch):
    # Sticky per process by design, so a test that contends would leak into
    # every later one without this.
    monkeypatch.setattr(mangafire_vrf, "_PROFILE_CONTENDED", False)


@contextlib.contextmanager
def _peer_holds(profile_dir):
    """Hold *profile_dir*'s lock from a separate Python process."""
    code = (
        "import sys; sys.path.insert(0, sys.argv[2]);"
        "from sites import profile_lock;"
        "assert profile_lock.get(sys.argv[1]).acquire(10);"
        "print('held', flush=True); sys.stdin.read()"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(profile_dir), _ROOT],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "held"
        yield proc
    finally:
        proc.stdin.close()
        proc.wait(timeout=15)


def _shared(monkeypatch, tmp_path):
    shared = tmp_path / "shared"
    monkeypatch.setenv("AIO_MANGAFIRE_PROFILE_DIR", str(shared))
    monkeypatch.delenv("AIO_MANGAFIRE_NO_SIGNER", raising=False)
    return shared


def test_background_op_uses_a_temporary_profile_when_shared_is_held(monkeypatch, tmp_path):
    """THE fix. Same channel launch (identity unchanged), on a temp folder, with
    the shared profile's UA pin seeded in; close() deletes the folder."""
    shared = _shared(monkeypatch, tmp_path)
    shared.mkdir()
    pinned = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/147.0.0.0 Safari/537.36"
    (shared / "aio-stable-ua.txt").write_text(pinned, encoding="utf-8")
    launches = []
    attempts = _fake_patchright(monkeypatch, [None], launches)

    with _peer_holds(shared):
        session = mangafire_vrf._SignerSession()
        t0 = time.monotonic()
        assert session._start() is True
        assert time.monotonic() - t0 < 5, "a background op waited for the peer"
        temp = session._profile_path
        assert session._ephemeral is True
        assert os.path.dirname(temp) == mangafire_vrf._ephemeral_root()
        assert launches[0][0] == temp
        assert attempts == ["chromium"], "temporary profile changed the launch identity"
        assert launches[0][1].get("user_agent") == pinned
        assert mangafire_vrf.profile_contended() is True
        session.close()

    assert not os.path.exists(temp), "temporary profile outlived its session"
    assert session._profile_held is False


def test_background_op_takes_the_shared_profile_when_free(monkeypatch, tmp_path):
    shared = _shared(monkeypatch, tmp_path)
    launches = []
    _fake_patchright(monkeypatch, [None], launches)

    session = mangafire_vrf._SignerSession()
    assert session._start() is True
    assert session._ephemeral is False
    assert launches[0][0] == str(shared)
    assert mangafire_vrf.profile_contended() is False
    session.close()


def test_download_waits_for_the_shared_profile_before_falling_back(monkeypatch, tmp_path):
    """A download may need the saved Cloudflare session, so it still waits the
    budget — and then falls back instead of failing the run."""
    from sites.crawlee_utils import interactive_solving

    shared = _shared(monkeypatch, tmp_path)
    monkeypatch.setenv("AIO_MANGAFIRE_PROFILE_WAIT_S", "0.6")
    _fake_patchright(monkeypatch, [None])

    with _peer_holds(shared):
        session = mangafire_vrf._SignerSession()
        with interactive_solving(True):
            t0 = time.monotonic()
            assert session._start() is True
            waited = time.monotonic() - t0
        assert waited >= 0.6, f"a download did not wait for the shared profile ({waited:.2f}s)"
        assert session._ephemeral is True
        session.close()


def test_sweep_removes_only_orphaned_temporary_profiles(monkeypatch, tmp_path):
    _shared(monkeypatch, tmp_path)
    root = mangafire_vrf._ephemeral_root()
    orphan = os.path.join(root, "111-orphan")
    live = os.path.join(root, "222-live")
    os.makedirs(orphan)
    os.makedirs(live)

    with _peer_holds(live):
        mangafire_vrf._sweep_ephemeral_profiles()
        assert not os.path.exists(orphan), "a dead process's profile was not swept"
        assert os.path.exists(live), "swept a profile a live process owns"


def test_sweep_never_deletes_a_profile_this_process_holds(monkeypatch, tmp_path):
    """The lock is reentrant, so without the held() check the sweep would
    'acquire' our own live profile and delete it from under the browser."""
    _shared(monkeypatch, tmp_path)
    mine = os.path.join(mangafire_vrf._ephemeral_root(), "333-mine")
    os.makedirs(mine)
    lock = mangafire_vrf._profile_lock.get(mine)
    assert lock.acquire(0.0, strict=True)
    try:
        mangafire_vrf._sweep_ephemeral_profiles()
        assert os.path.exists(mine)
    finally:
        lock.release()


def test_callers_permission_reaches_the_worker_thread(monkeypatch):
    """The permission is a ContextVar and threads start with an EMPTY context,
    so without the bridge re-entering it the worker always read False: a
    download could never reach the verification window, and the signer could
    not tell a search from a download."""
    from sites.crawlee_utils import interactive_solving

    monkeypatch.setattr(
        mangafire_vrf._SignerSession, "_probe_permission",
        lambda self: mangafire_vrf._interactive_allowed(), raising=False,
    )
    with interactive_solving(True):
        assert mangafire_vrf._call("_probe_permission", _timeout_s=10) is True
    with interactive_solving(False):
        assert mangafire_vrf._call("_probe_permission", _timeout_s=10) is False
    # The grant is per call — it must not stick to the worker.
    assert mangafire_vrf._call("_probe_permission", _timeout_s=10) is False
