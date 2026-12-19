"""Coverage for the Cloudflare rescue seam — the gate four handlers ask before
deciding they cannot get past an interstitial.

WHY THIS IS WORTH TESTING OFFLINE: the defect these tests pin was invisible in
every way a defect can be. `if ZENDRIVER_AVAILABLE and is_cf_challenge(...)`
short-circuits on a platform without zendriver, so the detector was never even
called; the whole block sat inside `except Exception: pass`, so nothing was
logged; and the user-visible symptom was "No chapters selected" — a message
about their chapter filter. It survived a whole milestone, across 244 of 303
handlers, and no test could have caught it because no test asserted on the
GATE. These do.

The two axes that matter, and both are asserted for every handler here:
  * an embedder backend installed + ZENDRIVER_AVAILABLE False  → must divert
    (the Android case, and the one that was broken)
  * no embedder backend + ZENDRIVER_AVAILABLE True             → must take the
    existing desktop path, untouched (the no-regression proof)

Cross-file: sites/crawlee_utils.py (cf_solver_available / rescue_cf_html /
warn_cf_*), sites/madara.py:_fetch_html, sites/manhwaread.py,
sites/mangathemesia.py:_fetch_html_guarded, sites/weebcentral.py:_fetch_html.
tests/test_android_browser_backend.py is the model for the fake backend.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from sites import browser_backend as bb
from sites import cf_state
from sites import crawlee_utils
from sites.madara import MadaraSiteHandler
from sites.mangathemesia import MangaThemesiaSiteHandler
from sites.manhwaread import ManhwaReadHandler
from sites.weebcentral import WeebCentralSiteHandler


CHALLENGE_HTML = (
    "<!DOCTYPE html><html><head><title>Just a moment...</title></head>"
    "<body>Checking your browser before accessing. Enable JavaScript and "
    "cookies to continue. cf_chl_opt</body></html>"
)

# Absolute image src on purpose: manhwaread returns the src verbatim while
# mangathemesia urljoins it, and an absolute URL makes both assertions read the
# same without either handler's normalizer being under test here.
SOLVED_HTML = (
    "<html><body><h1 class='entry-title'>Solved Series</h1>"
    "<div id='chapterlist'><li><a href='/ch/1'>"
    "<span class='chapternum'>Chapter 1</span></a></li></div>"
    "<div class='reading-content'><img src='https://cdn.example.org/p/1.jpg'></div>"
    "<div id='chaptersList'></div></body></html>"
)


# --------------------------------------------------------------------------
# Doubles
# --------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, status_code: int, text: str) -> None:
        self.status_code = status_code
        self.text = text


class FakeScraper:
    """Just enough of a cloudscraper session for sync_cf_cookies to write to."""

    def __init__(self) -> None:
        self.headers: Dict[str, str] = {}
        self.cookie_writes: List[tuple] = []

        class _Jar:
            def __init__(self, owner):
                self._owner = owner

            def set(self, name, value, **kw):
                self._owner.cookie_writes.append((name, value))

        self.cookies = _Jar(self)


class RecordingMakeRequest:
    """Stands in for aio-dl.py:make_request, which returns the response rather
    than raising on a content-bearing 4xx — that behaviour is precisely why a
    CF interstitial reaches the parser instead of the retry loop."""

    def __init__(self, *responses: FakeResponse) -> None:
        self._responses = list(responses)
        self.urls: List[str] = []

    def __call__(self, url: str, scraper) -> FakeResponse:
        self.urls.append(url)
        if len(self._responses) > 1:
            return self._responses.pop(0)
        return self._responses[0]


class FakeChallengeBackend:
    """A BrowserBackend that CAN solve challenges — the Android WebView's role.

    Only the members sites/crawlee_utils.py:get_cf_session touches are real;
    everything else satisfies the Protocol so isinstance checks pass.
    """

    def __init__(self, profile: str = "cf") -> None:
        self.profile = profile
        self.solved: List[str] = []
        self.timeouts: List[float] = []
        self.solve_error: Optional[Exception] = None
        # What each hidden page finds, last one repeated: an outcome, or
        # ("passed", "<clearance>").
        self.quiet: List[Any] = ["check"]
        self.rejected: List[str] = []

    # -- the parts get_cf_session uses ------------------------------------
    @property
    def supports_challenge_solving(self) -> bool:
        return True

    def pass_quietly(self, url: str, *, rejected: str = "") -> Dict[str, Any]:
        self.rejected.append(rejected)
        got = self.quiet.pop(0) if len(self.quiet) > 1 else self.quiet[0]
        if isinstance(got, Exception):
            raise got
        if isinstance(got, str):
            return {"outcome": got, "cookies": [], "user_agent": ""}
        return {"outcome": "passed", "user_agent": "WebView-UA",
                "cookies": [{"name": "cf_clearance", "value": got[1]}]}

    def solve_challenge(
        self, url: str, *, timeout_s: float = 45.0, interactive: bool = True
    ) -> Dict[str, Any]:
        self.solved.append(url)
        self.timeouts.append(timeout_s)
        if self.solve_error is not None:
            raise self.solve_error
        return {
            "cookies": [
                {
                    "name": "cf_clearance",
                    "value": "solved",
                    "domain": "example.org",
                    "path": "/",
                }
            ],
            "user_agent": "Mozilla/5.0 (Linux; Android 15) AppleWebKit/537.36",
        }

    # -- Protocol filler ---------------------------------------------------
    def goto(self, url, *, wait_until="domcontentloaded", timeout_ms=45_000):
        return None

    def evaluate(self, script, arg=bb.NOARG):
        return None

    def content(self) -> str:
        return SOLVED_HTML

    def wait_for_selector(self, selector, *, timeout_ms=10_000) -> bool:
        return True

    def user_agent(self) -> str:
        return "Mozilla/5.0 (Linux; Android 15) AppleWebKit/537.36"

    def cookies(self, url):
        return []

    def close(self) -> None:
        return None

    @property
    def unavailable_reason(self):
        return None


class NonSolvingBackend(FakeChallengeBackend):
    """PatchrightBackend's shape: navigates, cannot solve. Must NOT satisfy the
    gate — burning a user interaction on a backend that cannot finish is the
    whole reason supports_challenge_solving exists."""

    @property
    def supports_challenge_solving(self) -> bool:
        return False


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def clean_registry():
    """The backend registry and the CF cookie cache are BOTH process-wide. A
    leaked factory hands every later test a browser that isn't one; a leaked
    cookie-cache entry makes get_cf_session skip the solve entirely and the
    next test's assertion on `solved` silently fails."""
    yield
    bb.set_backend_factory(None)
    bb.reset()
    with crawlee_utils._cf_cookie_lock:
        crawlee_utils._cf_cookie_cache.clear()
    crawlee_utils._cf_warn_seen.clear()
    cf_state.reset()


class FakeSite:
    """example.org over plain HTTP: `check` until a request carries a clearance in
    `accepts`. Replaces requests for both clients the rescue uses."""

    def __init__(self) -> None:
        self.accepts: set = set()
        self.refusal = (403, CHALLENGE_HTML)
        self.error: Optional[Exception] = None
        self.seen: List[tuple] = []  # (clearance, user agent)

    def send(self, session, request, **kw):
        import requests

        if self.error is not None:
            raise self.error
        cookie = request.headers.get("Cookie") or ""
        pass_ = cookie.partition("cf_clearance=")[2].split(";")[0]
        self.seen.append((pass_, request.headers.get("User-Agent")))
        r = requests.Response()
        r.status_code, body = (200, SOLVED_HTML) if pass_ in self.accepts else self.refusal
        r._content, r.encoding, r.url, r.request = body.encode(), "utf-8", request.url, request
        return r


@pytest.fixture
def site(monkeypatch):
    import requests

    fake = FakeSite()
    monkeypatch.setattr(requests.Session, "send", lambda self, request, **kw: fake.send(self, request, **kw))
    monkeypatch.setattr(crawlee_utils, "IMPIT_AVAILABLE", False)
    return fake


@pytest.fixture
def android(monkeypatch):
    """Android: a challenge-capable backend installed, zendriver absent."""
    backend = FakeChallengeBackend()
    bb.set_backend_factory(lambda profile: backend)
    monkeypatch.setattr(crawlee_utils, "ZENDRIVER_AVAILABLE", False)
    return backend


@pytest.fixture
def desktop(monkeypatch):
    """Desktop: no embedder backend, zendriver present."""
    bb.set_backend_factory(None)
    monkeypatch.setattr(crawlee_utils, "ZENDRIVER_AVAILABLE", True)


@pytest.fixture
def solver_calls(monkeypatch):
    """Intercept the ONE function every handler's rescue funnels through, so a
    test can assert "a browser was reached" without launching one."""
    calls: List[str] = []

    def _fake(url, *, base_url=None, scraper=None, timeout=20.0):
        calls.append(url)
        if scraper is not None:
            scraper.headers["User-Agent"] = "solved-ua"
            scraper.cookies.set("cf_clearance", "solved")
        return SOLVED_HTML

    monkeypatch.setattr(crawlee_utils, "rescue_cf_html", _fake)
    return calls


# --------------------------------------------------------------------------
# The gate itself
# --------------------------------------------------------------------------


def test_gate_true_for_embedder_backend_without_zendriver(android):
    assert crawlee_utils.cf_solver_available() is True
    assert crawlee_utils.cf_solver_available(embedder_only=True) is True


def test_gate_true_for_zendriver_without_backend(desktop):
    assert crawlee_utils.cf_solver_available() is True
    # ...but the narrow question is False: weebcentral must still prefer impit
    # over a solver that opens a visible Chrome window.
    assert crawlee_utils.cf_solver_available(embedder_only=True) is False


def test_gate_false_when_nothing_can_solve(monkeypatch):
    bb.set_backend_factory(None)
    monkeypatch.setattr(crawlee_utils, "ZENDRIVER_AVAILABLE", False)
    assert crawlee_utils.cf_solver_available() is False


def test_gate_rejects_a_backend_that_cannot_solve(monkeypatch):
    bb.set_backend_factory(lambda profile: NonSolvingBackend(profile))
    monkeypatch.setattr(crawlee_utils, "ZENDRIVER_AVAILABLE", False)
    assert crawlee_utils.cf_solver_available() is False
    assert crawlee_utils.cf_solver_available(embedder_only=True) is False


def test_gate_survives_a_backend_that_raises(monkeypatch):
    class Exploding:
        @property
        def supports_challenge_solving(self):
            raise RuntimeError("bridge died")

    bb.set_backend_factory(lambda profile: Exploding())
    monkeypatch.setattr(crawlee_utils, "ZENDRIVER_AVAILABLE", False)
    assert crawlee_utils.cf_solver_available() is False


def test_detector_fires_on_the_shipped_challenge_body():
    # If this ever goes False the gate fix is moot — everything downstream
    # depends on is_cf_challenge recognising the interstitial.
    assert crawlee_utils.is_cf_challenge(403, CHALLENGE_HTML) is True
    assert crawlee_utils.is_cf_challenge(200, SOLVED_HTML) is False


# --------------------------------------------------------------------------
# rescue_cf_html — the diversion, end to end through get_cf_session
# --------------------------------------------------------------------------


def test_get_cf_session_routes_to_the_embedder_backend(android):
    """The rung underneath every handler fix: with zendriver absent,
    get_cf_session must reach backend.solve_challenge and build a session that
    carries what came back. This already worked — it is asserted here because
    the handler fixes are worthless if it ever stops.

    Permission granted explicitly: this asserts ROUTING, and the default is now
    deny, so without the scope it would exercise the gate instead."""
    with crawlee_utils.interactive_solving(True):
        session = crawlee_utils.get_cf_session("https://example.org/manga/x")

    assert android.solved == ["https://example.org/manga/x"]
    assert android.timeouts == [180.0]  # a person needs minutes
    assert session.headers["User-Agent"].startswith("Mozilla/5.0 (Linux; Android")
    assert session.cookies.get("cf_clearance") == "solved"


def test_rescue_cf_html_syncs_the_scraper_after_fetching(android, monkeypatch):
    """rescue_cf_html = fetch + sync. The sync half is not bookkeeping: without
    it only the rescued page ever succeeds, because every later image and
    chapter URL still goes through `scraper`."""
    monkeypatch.setattr(
        crawlee_utils, "fetch_html_with_cf_cookies", lambda url, **kw: SOLVED_HTML
    )
    with crawlee_utils._cf_cookie_lock:
        crawlee_utils._cf_cookie_cache["example.org"] = {
            "cookies": [{"name": "cf_clearance", "value": "v", "domain": "example.org"}],
            "user_agent": "solved-ua",
            "ts": crawlee_utils._time.time(),
        }

    scraper = FakeScraper()
    got = crawlee_utils.rescue_cf_html(
        "https://example.org/manga/x", base_url="https://example.org", scraper=scraper
    )

    assert got == SOLVED_HTML
    assert scraper.headers["User-Agent"] == "solved-ua"
    assert scraper.cookie_writes == [("cf_clearance", "v")]


def test_warn_dedupes_per_host_and_kind(capsys):
    crawlee_utils.warn_cf_no_solver("https://a.example/1")
    crawlee_utils.warn_cf_no_solver("https://a.example/2")
    crawlee_utils.warn_cf_no_solver("https://b.example/1")
    err = capsys.readouterr().err
    assert err.count("a.example") == 1
    assert err.count("b.example") == 1


def test_warn_goes_to_stderr_not_stdout(capsys):
    # aio_search_cli writes its JSON to stdout; a line there corrupts the whole
    # --search-json payload. Same rule sites/hardening.py follows.
    crawlee_utils.warn_cf_rescue("https://c.example/1", "boom")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "c.example" in captured.err


# --------------------------------------------------------------------------
# madara — the chokepoint for 244 handlers
# --------------------------------------------------------------------------


def _madara() -> MadaraSiteHandler:
    return MadaraSiteHandler("testmadara", "https://example.org")


def test_madara_diverts_on_android(android, solver_calls):
    handler = _madara()
    scraper = FakeScraper()
    mk = RecordingMakeRequest(FakeResponse(403, CHALLENGE_HTML))

    html = handler._fetch_html("https://example.org/manga/x", scraper, mk)

    assert solver_calls == ["https://example.org/manga/x"]
    assert html == SOLVED_HTML
    # And the clearance reached the session the handler's own later calls use.
    assert scraper.headers["User-Agent"] == "solved-ua"


def test_madara_desktop_path_is_unchanged(desktop, solver_calls):
    """The no-regression proof: no embedder factory, zendriver present — the
    rescue must still fire, through exactly the same call."""
    handler = _madara()
    mk = RecordingMakeRequest(FakeResponse(403, CHALLENGE_HTML))

    html = handler._fetch_html("https://example.org/manga/x", FakeScraper(), mk)

    assert solver_calls == ["https://example.org/manga/x"]
    assert html == SOLVED_HTML


def test_madara_leaves_a_clean_200_alone(android, solver_calls):
    handler = _madara()
    mk = RecordingMakeRequest(FakeResponse(200, SOLVED_HTML))

    html = handler._fetch_html("https://example.org/manga/x", FakeScraper(), mk)

    assert solver_calls == []
    assert html == SOLVED_HTML


def test_madara_without_any_solver_keeps_the_body_and_says_why(monkeypatch, capsys):
    bb.set_backend_factory(None)
    monkeypatch.setattr(crawlee_utils, "ZENDRIVER_AVAILABLE", False)
    handler = _madara()
    mk = RecordingMakeRequest(FakeResponse(403, CHALLENGE_HTML))

    html = handler._fetch_html("https://example.org/manga/x", FakeScraper(), mk)

    # Same bytes as before the fix — the fetch is never killed by a missing
    # solver — but the run now says Cloudflare instead of dying later on
    # "No chapters selected."
    assert html == CHALLENGE_HTML
    err = capsys.readouterr().err
    assert "Cloudflare" in err and "example.org" in err


def test_madara_survives_a_failing_rescue(android, monkeypatch, capsys):
    def _boom(url, **kw):
        raise RuntimeError("solve timed out")

    monkeypatch.setattr(crawlee_utils, "rescue_cf_html", _boom)
    handler = _madara()
    mk = RecordingMakeRequest(FakeResponse(403, CHALLENGE_HTML))

    html = handler._fetch_html("https://example.org/manga/x", FakeScraper(), mk)

    assert html == CHALLENGE_HTML  # a broken rescue must not kill the fetch
    assert "solve timed out" in capsys.readouterr().err


def test_madara_fetch_html_is_still_the_single_chokepoint():
    """0 overrides is what makes _fetch_html worth fixing once. If a subclass
    ever grows its own, that subclass's sites silently leave the seam."""
    from sites import _REGISTERED_HANDLERS

    offenders = sorted(
        {
            type(h).__qualname__
            for h in _REGISTERED_HANDLERS
            if isinstance(h, MadaraSiteHandler)
            and type(h)._fetch_html is not MadaraSiteHandler._fetch_html
        }
    )
    assert offenders == []


# --------------------------------------------------------------------------
# manhwaread — the image path
# --------------------------------------------------------------------------


def test_manhwaread_diverts_on_android(android, solver_calls):
    handler = ManhwaReadHandler()
    mk = RecordingMakeRequest(FakeResponse(403, CHALLENGE_HTML))

    images = handler.get_chapter_images(
        {"url": "https://manhwaread.com/ch/1"}, FakeScraper(), mk
    )

    assert solver_calls == ["https://manhwaread.com/ch/1"]
    assert images == ["https://cdn.example.org/p/1.jpg"]


def test_manhwaread_desktop_path_is_unchanged(desktop, solver_calls):
    handler = ManhwaReadHandler()
    mk = RecordingMakeRequest(FakeResponse(403, CHALLENGE_HTML))

    handler.get_chapter_images({"url": "https://manhwaread.com/ch/1"}, FakeScraper(), mk)

    assert solver_calls == ["https://manhwaread.com/ch/1"]


def test_manhwaread_leaves_a_healthy_page_alone(android, solver_calls):
    # Padded past the handler's own len<2000 "blocked body" heuristic.
    healthy = SOLVED_HTML + "<!--" + ("x" * 2500) + "-->"
    handler = ManhwaReadHandler()
    mk = RecordingMakeRequest(FakeResponse(200, healthy))

    handler.get_chapter_images({"url": "https://manhwaread.com/ch/1"}, FakeScraper(), mk)

    assert solver_calls == []


# --------------------------------------------------------------------------
# mangathemesia — one base class for every registered variant
# --------------------------------------------------------------------------


def _mt(**kw) -> MangaThemesiaSiteHandler:
    return MangaThemesiaSiteHandler(
        name="testmt",
        display_name="Test MT",
        base_url="https://example.org",
        domains=("example.org",),
        **kw,
    )


def test_mangathemesia_context_diverts_on_android(android, solver_calls):
    handler = _mt()
    mk = RecordingMakeRequest(FakeResponse(403, CHALLENGE_HTML))

    ctx = handler.fetch_comic_context("https://example.org/manga/x", FakeScraper(), mk)

    assert solver_calls == ["https://example.org/manga/x"]
    # Before the fix the interstitial was parsed and this was "Unknown".
    assert ctx.title == "Solved Series"


def test_mangathemesia_context_desktop_path_is_unchanged(desktop, solver_calls):
    handler = _mt()
    mk = RecordingMakeRequest(FakeResponse(403, CHALLENGE_HTML))

    ctx = handler.fetch_comic_context("https://example.org/manga/x", FakeScraper(), mk)

    assert solver_calls == ["https://example.org/manga/x"]
    assert ctx.title == "Solved Series"


def test_mangathemesia_chapters_divert(android, solver_calls):
    handler = _mt()
    mk = RecordingMakeRequest(FakeResponse(403, CHALLENGE_HTML))
    ctx = type("C", (), {"comic": {"url": "https://example.org/manga/x"}})()

    chapters = handler.get_chapters(ctx, FakeScraper(), "en", mk)

    assert solver_calls == ["https://example.org/manga/x"]
    assert [c["chap"] for c in chapters] == [1.0]


def test_mangathemesia_images_divert(android, solver_calls):
    handler = _mt()
    mk = RecordingMakeRequest(FakeResponse(503, CHALLENGE_HTML))

    images = handler.get_chapter_images(
        {"url": "https://example.org/ch/1"}, FakeScraper(), mk
    )

    assert solver_calls == ["https://example.org/ch/1"]
    assert images == ["https://cdn.example.org/p/1.jpg"]


def test_mangathemesia_search_uses_the_guarded_fetch_like_everything_else(
    android, solver_calls
):
    """search() is no longer the odd one out.

    It used to skip the guard on purpose, to keep a background fan-out from
    opening a browser. That is now the permission's job, so the fetch can be
    uniform — and a challenged search gets the headless rescue tiers instead of
    parsing an interstitial into zero hits. (solver_calls stubs rescue_cf_html
    wholesale, so this asserts the WIRING; the permission itself is asserted by
    the property tests below, which drive the real one.)"""
    handler = _mt()
    mk = RecordingMakeRequest(FakeResponse(403, CHALLENGE_HTML))

    handler.search("frieren", FakeScraper(), mk)
    assert solver_calls == ["https://example.org/?s=frieren"]


# --------------------------------------------------------------------------
# The PROPERTY: background work never reaches a human.
#
# These replace two tests that asserted an OMISSION — "search() does not call
# the guarded helper" — which is a fact about one method, not the guarantee
# anyone cared about. They passed while the search's image-quality probe
# (fetch_comic_context / get_chapters / get_chapter_images, then from the old
# base-class probe, now sites/match_session.py) reached an interactive solve
# from inside a background search. The match-session case is pinned below
# (grep match_session in this file).
#
# Every test here drives the REAL rescue_cf_html/get_cf_session and asserts on
# the backend's own solve_challenge call log, because that is the exact moment a
# window opens on desktop or a ChallengeActivity starts on a phone.
# --------------------------------------------------------------------------


def test_permission_defaults_to_denied():
    """The inverted default is the whole safety argument: a call site nobody
    remembered to mark loses a rescue tier instead of ambushing someone."""
    assert crawlee_utils.interactive_solve_allowed() is False


def test_permission_restores_on_exit_even_when_the_body_raises():
    with crawlee_utils.interactive_solving(True):
        assert crawlee_utils.interactive_solve_allowed() is True
        with pytest.raises(ValueError):
            with crawlee_utils.interactive_solving(False):
                assert crawlee_utils.interactive_solve_allowed() is False
                raise ValueError("boom")
        assert crawlee_utils.interactive_solve_allowed() is True
    assert crawlee_utils.interactive_solve_allowed() is False


def test_a_fresh_thread_does_not_inherit_permission():
    """The trap this design is built around. A new thread starts with an empty
    context and reads the DEFAULT — so permission can never be granted around a
    pool submission and reach the workers, and (the direction that protects
    people) a worker cannot inherit a download's permission. It is also why
    sites/match_session.py sets False INSIDE the worker (grep
    interactive_solving) rather than around the thread start."""
    import threading

    seen: List[bool] = []
    with crawlee_utils.interactive_solving(True):
        assert crawlee_utils.interactive_solve_allowed() is True
        t = threading.Thread(
            target=lambda: seen.append(crawlee_utils.interactive_solve_allowed())
        )
        t.start()
        t.join()
    assert seen == [False]


def test_the_search_probe_forbids_interactive_solves_inside_its_workers():
    """The search's matched-page probe (sites/match_session.py) must enter the
    scope inside each worker task: a caller that allowed interactive solving
    (a --multi-source download probes from inside an opted-in main()) must not
    leak that permission into the probe, and a worker thread starts with an
    empty context, so wrapping the thread start would be a no-op. Covers the
    page fetches too: match_fetch_window runs them on its own small pool."""
    from types import SimpleNamespace
    from sites import match_session
    from sites.base import BaseSiteHandler

    seen = []
    page_seen = []

    class Probe(BaseSiteHandler):
        name = "probe"

        def fetch_comic_context(self, url, scraper, make_request):
            seen.append(crawlee_utils.interactive_solve_allowed())
            return {}

        def get_chapters(self, context, scraper, language, make_request):
            seen.append(crawlee_utils.interactive_solve_allowed())
            return [{"chap": "1", "url": "u1"}]

        def get_chapter_images(self, chapter, scraper, make_request):
            seen.append(crawlee_utils.interactive_solve_allowed())
            return [f"p{i}" for i in range(5)]

        def _fetch_probe_item_bytes_ex(self, item, scraper):
            page_seen.append(crawlee_utils.interactive_solve_allowed())
            return None, False

    entry = SimpleNamespace(site="probe", url="https://probe/s")
    sess = match_session.MatchSession(
        [(0, 1, [(entry, None, Probe(), False)])],
        get_scraper=lambda e, h: None, make_request=None, deadline_s=10,
    )
    with crawlee_utils.interactive_solving(True):
        sess.run()
        assert crawlee_utils.interactive_solve_allowed() is True
    assert seen and not any(seen)
    assert len(page_seen) >= 5 and not any(page_seen)


def test_impit_tier_is_never_gated(monkeypatch):
    """The gate must not be a capability regression: a background search on
    desktop still rescues itself headlessly, exactly as it did before."""
    bb.set_backend_factory(None)
    monkeypatch.setattr(crawlee_utils, "ZENDRIVER_AVAILABLE", True)
    monkeypatch.setattr(crawlee_utils, "IMPIT_AVAILABLE", True)
    monkeypatch.setattr(
        crawlee_utils, "fetch_html_impit", lambda url, **kw: "<html>impit ok</html>"
    )

    assert crawlee_utils.interactive_solve_allowed() is False
    assert (
        crawlee_utils.rescue_cf_html("https://example.org/x")
        == "<html>impit ok</html>"
    )


def test_impit_returning_a_challenge_is_not_mistaken_for_a_rescue(android, site, monkeypatch):
    """A challenged body from impit must fall through to the next tier, not be
    returned as the page — that IS the defect this whole seam exists to stop."""
    monkeypatch.setattr(crawlee_utils, "IMPIT_AVAILABLE", True)
    monkeypatch.setattr(crawlee_utils, "fetch_html_impit", lambda url, **kw: CHALLENGE_HTML)

    with pytest.raises(crawlee_utils.InteractiveSolveBlocked):
        crawlee_utils.rescue_cf_html("https://example.org/x")


def test_cached_clearance_serves_background_work_without_permission(android, monkeypatch):
    """The gate sits at the cache MISS, so a host some earlier download already
    solved keeps serving background searches for free. Gating the whole function
    would have thrown that away for no benefit — a cache hit interrupts nobody."""
    monkeypatch.setattr(crawlee_utils, "IMPIT_AVAILABLE", False)
    with crawlee_utils.interactive_solving(True):
        crawlee_utils.get_cf_session("https://example.org/a")
    assert android.solved == ["https://example.org/a"]

    # Background now: same domain, no permission, no second solve.
    session = crawlee_utils.get_cf_session("https://example.org/b")
    assert android.solved == ["https://example.org/a"]
    assert session.cookies.get("cf_clearance") == "solved"


def test_a_blocked_solve_says_so_on_stderr_and_names_the_fix(android, monkeypatch, capsys):
    monkeypatch.setattr(crawlee_utils, "IMPIT_AVAILABLE", False)
    with pytest.raises(crawlee_utils.InteractiveSolveBlocked):
        crawlee_utils.get_cf_session("https://example.org/x")

    err = capsys.readouterr().err
    assert "example.org" in err
    assert "background" in err
    assert "re-run this series as a download" in err


def test_no_mangathemesia_site_skips_the_guarded_fetch():
    """kingofshojo once forced a desktop browser (a use_zendriver mode), so it could
    not work on Android although the site answers plain HTTP. Every site goes
    through _fetch_html_guarded, which asks for a solver only when challenged."""
    from sites.mangathemesia_sites import MANGATHEMESIA_SITES

    assert not [s["name"] for s in MANGATHEMESIA_SITES if "use_zendriver" in s]


# --------------------------------------------------------------------------
# weebcentral — the ladder
# --------------------------------------------------------------------------


def test_weebcentral_diverts_on_a_200_interstitial(android, solver_calls):
    """The bug this file shipped with: the turn-away test was `status_code in
    (403, 429, 503)` and nothing else, so CF's JS-redirect variant — served with
    **HTTP 200** — was returned verbatim and parsed as the series page. That is
    the same defect shape the rewrite was meant to remove, surviving inside the
    rewritten function. is_cf_challenge is what catches it."""
    handler = WeebCentralSiteHandler()
    mk = RecordingMakeRequest(FakeResponse(200, CHALLENGE_HTML))

    html = handler._fetch_html("https://weebcentral.com/x", FakeScraper(), mk, "test")

    assert solver_calls == ["https://weebcentral.com/x"]
    assert html == SOLVED_HTML


def test_weebcentral_delegates_tier_order_instead_of_reimplementing_it(
    android, monkeypatch
):
    """The ladder used to live here: embedder → impit → solver, hand-ordered so
    impit stayed ahead of a window-opening solver on desktop. That policy now
    lives once, in rescue_cf_html. A second copy is precisely how madara and
    manhwaread drifted, so assert weebcentral OWNS none of it."""
    impit_calls: List[str] = []
    monkeypatch.setattr(crawlee_utils, "IMPIT_AVAILABLE", True)
    monkeypatch.setattr(
        crawlee_utils,
        "fetch_html_impit",
        lambda url, **kw: impit_calls.append(url) or "<html>impit</html>",
    )

    handler = WeebCentralSiteHandler()
    mk = RecordingMakeRequest(FakeResponse(403, CHALLENGE_HTML))
    html = handler._fetch_html("https://weebcentral.com/x", FakeScraper(), mk, "test")

    # Reached impit through the shared tier list, not a local rung.
    assert impit_calls == ["https://weebcentral.com/x"]
    assert html == "<html>impit</html>"
    assert android.solved == []

    # Structural, over the AST rather than the text: the docstring and comments
    # in _fetch_html legitimately NAME the retired ladder to explain where the
    # policy went, so a substring check matches the explanation and fails.
    import ast
    import inspect
    import textwrap

    tree = ast.parse(textwrap.dedent(inspect.getsource(WeebCentralSiteHandler._fetch_html)))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    kwargs = {
        kw.arg for n in ast.walk(tree) if isinstance(n, ast.Call) for kw in n.keywords
    }
    assert "IMPIT_AVAILABLE" not in names
    assert "fetch_html_impit" not in names
    assert "embedder_only" not in kwargs


def test_weebcentral_raises_with_its_own_prefix_when_the_rescue_fails(monkeypatch):
    bb.set_backend_factory(None)
    monkeypatch.setattr(crawlee_utils, "ZENDRIVER_AVAILABLE", False)
    monkeypatch.setattr(crawlee_utils, "IMPIT_AVAILABLE", False)
    # Stubbed so the no-solver path cannot reach the network from a unit test.
    monkeypatch.setattr(
        crawlee_utils,
        "fetch_html_with_cf_cookies",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("no solver")),
    )

    handler = WeebCentralSiteHandler()
    mk = RecordingMakeRequest(FakeResponse(403, CHALLENGE_HTML))
    with pytest.raises(RuntimeError) as exc:
        handler._fetch_html("https://weebcentral.com/x", FakeScraper(), mk, "chapter list")

    # The prefix callers have always seen, and the real cause instead of the
    # misleading "impit not available".
    assert "WeebCentral chapter list fetch failed" in str(exc.value)
    assert "403" in str(exc.value)


def test_weebcentral_happy_path_never_touches_a_rescue(android, solver_calls):
    handler = WeebCentralSiteHandler()
    mk = RecordingMakeRequest(FakeResponse(200, "<html>ok</html>"))

    assert (
        handler._fetch_html("https://weebcentral.com/x", FakeScraper(), mk, "test")
        == "<html>ok</html>"
    )
    assert solver_calls == []


def test_weebcentral_series_page_uses_the_ladder_too(android, solver_calls):
    """fetch_comic_context was the third bare fetch in this file. A
    content-bearing 403 used to be parsed as the series page, degrading the
    title to the URL slug."""
    handler = WeebCentralSiteHandler()
    mk = RecordingMakeRequest(FakeResponse(403, CHALLENGE_HTML))

    handler.fetch_comic_context(
        "https://weebcentral.com/series/ABC/x", FakeScraper(), mk
    )

    assert solver_calls == ["https://weebcentral.com/series/ABC/x"]


def test_weebcentral_search_gets_the_headless_tiers_but_not_a_browser(
    android, monkeypatch
):
    """Replaces a test that asserted weebcentral's search skipped the rescue.
    The guarantee that matters is not "no rescue" but "no HUMAN" — so a
    background search should still be rescued headlessly and must still never
    reach solve_challenge."""
    monkeypatch.setattr(crawlee_utils, "IMPIT_AVAILABLE", True)
    impit_calls: List[str] = []
    monkeypatch.setattr(
        crawlee_utils,
        "fetch_html_impit",
        lambda url, **kw: impit_calls.append(url) or "<html>impit</html>",
    )

    handler = WeebCentralSiteHandler()
    mk = RecordingMakeRequest(FakeResponse(403, CHALLENGE_HTML))
    handler.search("frieren", FakeScraper(), mk)

    assert impit_calls, "a challenged search should still get the headless rescue"
    assert android.solved == []


def test_weebcentral_calls_the_rescue_exactly_once(android, monkeypatch):
    """One rung now. The old three-rung ladder had to actively avoid queueing
    the identical solver call twice (embedder_only and the plain gate are both
    True on Android); collapsing it made that impossible by construction."""
    monkeypatch.setattr(crawlee_utils, "IMPIT_AVAILABLE", False)
    calls: List[str] = []

    def _boom(url, **kw):
        calls.append(url)
        raise RuntimeError("solve failed")

    monkeypatch.setattr(crawlee_utils, "rescue_cf_html", _boom)
    handler = WeebCentralSiteHandler()
    mk = RecordingMakeRequest(FakeResponse(403, CHALLENGE_HTML))
    with pytest.raises(RuntimeError):
        handler._fetch_html("https://weebcentral.com/x", FakeScraper(), mk, "test")

    assert calls == ["https://weebcentral.com/x"]


# ────────────────────────────────────────────────────────────────────────
# The DOM-shaped detector, and the make_request chokepoint
#
# Added 2026-08-19 with the mangafire Cloudflare fix. is_cf_challenge judges an
# HTTP response; looks_like_cf_interstitial judges a RENDERED DOM, where there
# is no status code and the hydrated markup can blow past the 15 KB gate the
# 200-branch relies on.
# ────────────────────────────────────────────────────────────────────────

def test_interstitial_detected_without_a_status_code():
    assert crawlee_utils.looks_like_cf_interstitial(CHALLENGE_HTML) is True


def test_interstitial_detected_when_hydrated_past_the_15kb_gate():
    """A live Turnstile interstitial renders well past the length gate that
    is_cf_challenge's 200-branch uses, which is exactly why that function
    cannot be reused for a page.content()."""
    hydrated = CHALLENGE_HTML + ("<div>x</div>" * 4000)
    assert len(hydrated) > 15_000
    assert crawlee_utils.is_cf_challenge(200, hydrated) is False
    assert crawlee_utils.looks_like_cf_interstitial(hydrated) is True


def test_title_alone_is_enough():
    assert crawlee_utils.looks_like_cf_interstitial("<html></html>", "Just a moment...") is True


def test_ordinary_page_is_not_an_interstitial():
    """"challenge" appears in real comic synopses — one loose word must not
    read as Cloudflare."""
    assert crawlee_utils.looks_like_cf_interstitial(
        "<html><body><h1>A Challenge Appears</h1></body></html>"
    ) is False
    assert crawlee_utils.looks_like_cf_interstitial("") is False


def test_is_cf_challenge_contract_is_unchanged():
    """The new shared primitive must not have moved the old thresholds."""
    assert crawlee_utils.is_cf_challenge(403, CHALLENGE_HTML) is True
    assert crawlee_utils.is_cf_challenge(200, CHALLENGE_HTML) is True
    assert crawlee_utils.is_cf_challenge(200, "<html>fine</html>") is False
    assert crawlee_utils.is_cf_challenge(404, CHALLENGE_HTML) is False


def test_make_request_warns_but_still_returns_the_challenged_response(monkeypatch):
    """THE regression guard for the 244-handler rescue path.

    madara._fetch_html, mangathemesia._fetch_html_guarded and kappabeast's
    _read_frontend_text all call make_request and THEN inspect the body to
    decide whether to rescue. If make_request ever starts RAISING on a detected
    challenge, every one of those rescues silently stops firing — the failure
    mode would be indistinguishable from the bug this seam was built to fix.
    """
    import importlib
    import sys

    sys.path.insert(0, ".")
    aio = importlib.import_module("aio-dl")

    class _Resp:
        status_code = 403
        text = CHALLENGE_HTML
        headers: Dict[str, str] = {"content-type": "text/html"}

        def raise_for_status(self):
            raise AssertionError("must not raise on a challenge with a body")

    class _Scraper:
        def get(self, url, timeout=None):
            return _Resp()

    warned: List[str] = []
    monkeypatch.setattr(
        crawlee_utils,
        "warn_cf_rescue",
        lambda url, reason, kind="failed": warned.append(kind),
    )

    out = aio.make_request("https://example.invalid/series/x", _Scraper())
    assert out is not None, "make_request must still return the response"
    assert out.text == CHALLENGE_HTML, "the body a rescue would inspect must survive"
    assert warned == ["detected"], "the challenge must be reported once"


# --------------------------------------------------------------------------
# The quiet pass (Android): any job, no person. Cross-file: QuietPass.kt,
# crawlee_utils._embedder_pass.
# --------------------------------------------------------------------------

URL = "https://example.org/series/x"


def test_a_background_job_gets_past_a_check_quietly(android, site):
    android.quiet = [("passed", "good")]
    site.accepts = {"good"}

    assert crawlee_utils.rescue_cf_html(URL) == SOLVED_HTML
    assert android.solved == [], "a background job showed the window"
    # A pass works only with the user agent that earned it.
    assert site.seen[-1] == ("good", "WebView-UA")
    assert cf_state.pending_check(URL) is None


def test_a_moved_site_leaves_no_check_on_record(android, site):
    """ravenscans.com answers from ravenscans.org: the hook recorded the new host,
    and passing the check under the old one left it there."""
    cf_state.note_check("https://moved.example/")
    android.quiet = [("passed", "good")]
    site.accepts = {"good"}
    real = site.send

    def send(session, request, **kw):
        r = real(session, request, **kw)
        r.url = "https://moved.example/series/x"
        return r

    site.send = send
    crawlee_utils.rescue_cf_html(URL)
    assert cf_state.pending_check("moved.example") is None


def test_a_refused_saved_pass_is_replaced(android, site):
    android.quiet = [("passed", "old"), ("passed", "new")]
    site.accepts = {"new"}

    assert crawlee_utils.rescue_cf_html(URL) == SOLVED_HTML
    assert android.rejected == ["", "old"]
    assert android.solved == []


def test_only_a_download_asks_and_only_after_the_quiet_pass(android, site):
    site.accepts = {"solved"}
    with pytest.raises(crawlee_utils.InteractiveSolveBlocked):
        crawlee_utils.rescue_cf_html(URL)
    assert android.solved == []
    assert cf_state.pending_check(URL) == "example.org"

    with crawlee_utils.interactive_solving(True):
        assert crawlee_utils.rescue_cf_html(URL) == SOLVED_HTML
    assert len(android.solved) == 1 and len(android.rejected) == 2
    assert cf_state.pending_check(URL) is None


def test_a_pass_only_the_browser_can_use_does_not_open_the_window(android, site):
    """The site takes the browser but not the HTTP client: the window would earn
    the same pass again, once per chapter."""
    android.quiet = [("passed", "same")]
    with crawlee_utils.interactive_solving(True):
        with pytest.raises(RuntimeError, match="but not the downloader"):
            crawlee_utils.rescue_cf_html(URL)
    assert android.solved == []


def test_a_blocked_connection_is_not_called_a_check(android, site):
    android.quiet = ["blocked"]
    site.refusal = (403, "<title>Attention Required!</title>Sorry, you have been blocked. Cloudflare Ray ID: 1")
    with crawlee_utils.interactive_solving(True):
        with pytest.raises(RuntimeError, match="has blocked this connection"):
            crawlee_utils.rescue_cf_html(URL)
    assert android.solved == []
    assert cf_state.pending_check(URL) is None


def test_a_bare_403_whose_page_shows_a_check_is_recorded(android, site):
    site.refusal = (403, "Forbidden")
    with pytest.raises(RuntimeError):
        crawlee_utils.rescue_cf_html(URL)
    assert cf_state.pending_check(URL) == "example.org"


def test_a_dead_server_behind_the_check_is_recorded_with_its_own_reason(android, site):
    """Madara keeps the check's page when the rescue fails, so an update check
    read a dead site's empty list as "up to date" (kunmanga.com, 2026-12-16)."""
    import requests

    real = site.send

    def send(session, request, **kw):
        if "good" in (request.headers.get("Cookie") or ""):
            site.refusal = (522, "")
        return real(session, request, **kw)

    site.send = send
    android.quiet = [("passed", "good")]
    with pytest.raises(requests.HTTPError):
        crawlee_utils.rescue_cf_html(URL)
    assert cf_state.pending_check(URL) is None, "a dead server is not a check"
    host, why = cf_state.unread(object(), URL)
    assert host == "example.org" and "522" in why


@pytest.mark.parametrize("failure", ["timeout", 429, 503])
def test_a_failure_without_a_check_is_reported_as_what_it_is(android, site, capsys, failure):
    """Every one of these used to be logged as a Cloudflare check needing a human."""
    import requests

    if failure == "timeout":
        site.error = requests.exceptions.ReadTimeout("read timed out")
    else:
        site.refusal = (failure, "try later")

    def make_request(url, scraper):
        return requests.get(url)

    with pytest.raises(RuntimeError) as e:
        WeebCentralSiteHandler()._fetch_html(URL, FakeScraper(), make_request, "search")
    assert ("timed out" if failure == "timeout" else str(failure)) in str(e.value)
    assert android.rejected == [] and android.solved == []
    assert "Cloudflare" not in capsys.readouterr().err
    assert cf_state.pending_check(URL) is None


# --------------------------------------------------------------------------
# sites/cf_state.py
# --------------------------------------------------------------------------


def test_the_shared_session_records_checks_and_forgets_passed_ones(site):
    """Handlers swallow a refusal in many places; the session sees every answer."""
    import requests
    from sites.http_session import create_http_session

    def answer(status, headers):
        def send(request, **kw):
            r = requests.Response()
            r.status_code, r.url, r.request = status, request.url, request
            r._content = b""
            r.headers.update(headers)
            return requests.sessions.dispatch_hook("response", request.hooks, r, **kw)
        return send

    s = create_http_session()
    for status, headers, pending in [
        (403, {"cf-mitigated": "challenge"}, "example.org"),
        (403, {}, "example.org"),  # says nothing either way
        (200, {}, None),
        (403, {}, None),
        (503, {"CF-Mitigated": "Challenge"}, "example.org"),
        (522, {}, "example.org"),
        (404, {}, None),
    ]:
        s.send = answer(status, headers)
        s.get("https://www.example.org/x")
        assert cf_state.pending_check("example.org") == pending, (status, headers)


def test_pending_for_matches_domains_and_their_subdomains_only():
    from types import SimpleNamespace

    cf_state.note_check("https://api.example.org/x")
    assert cf_state.pending_for(SimpleNamespace(domains=("www.example.org",))) == "api.example.org"
    assert cf_state.pending_for(SimpleNamespace(domains=("ample.org",), base_url=None)) is None
    cf_state.note_check("other.net")
    assert cf_state.pending_for(SimpleNamespace(base_url="https://other.net")) == "other.net"


# --------------------------------------------------------------------------
# playwright_utils on an embedder: a check is never returned as the page
# --------------------------------------------------------------------------


def _fetch_page(monkeypatch, backend, bodies):
    from sites import playwright_utils

    left = list(bodies)
    backend.content = lambda: left.pop(0) if len(left) > 1 else left[0]
    monkeypatch.setattr(playwright_utils, "_CHECK_CLEAR_S", 0.0)
    monkeypatch.setattr(playwright_utils.time, "sleep", lambda s: None)
    return playwright_utils.fetch_html_playwright(URL, wait_time=0)


def test_a_page_whose_check_stays_raises_in_the_background(android, monkeypatch):
    with pytest.raises(crawlee_utils.InteractiveSolveBlocked):
        _fetch_page(monkeypatch, android, [CHALLENGE_HTML])
    assert cf_state.pending_check(URL) == "example.org"


def test_a_page_goes_on_after_the_person_passed_the_check(android, monkeypatch):
    with crawlee_utils.interactive_solving(True):
        html = _fetch_page(monkeypatch, android, [CHALLENGE_HTML, CHALLENGE_HTML, SOLVED_HTML])
    assert html == SOLVED_HTML and android.solved == [URL]
    assert cf_state.pending_check(URL) is None


def test_manhuaus_goes_through_the_rescue(android, site):
    """It had none (a real check, 2026-12-16), so the hidden page was never tried."""
    import requests
    from sites.manhuaus import ManhuaUSSiteHandler

    android.quiet = [("passed", "good")]
    site.accepts = {"good"}
    scraper = requests.Session()
    ctx = ManhuaUSSiteHandler().fetch_comic_context(
        "https://manhuaus.com/manga/x/", scraper, lambda url, s: s.get(url))
    assert ctx.title == "Solved Series"
    assert scraper.cookies.get("cf_clearance") == "good"
