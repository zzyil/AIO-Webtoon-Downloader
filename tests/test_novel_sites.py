"""What the novel sites share: the registry and its link rule, sites without comics,
how a source reaches its site, and the search over all of them. One site's own facts
are in tests/test_novel_<site>.py.
"""
from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import threading
import time
from contextlib import redirect_stdout
from pathlib import Path

import pytest
import requests

import sites
from aio_core.engine import EngineModel, Op
from aio_core.library import update_check as U
from aio_core.progress import FAILURE_TEXT, Reducer
from novels.search import Hit, of_link, search
from novels.sources import (BadBody, Check, Edition, Empty, Gone, Locked, Net, Page, Series, Source, SourceError, Unbuilt,
                            status_word)
from novels.sources.registry import BY_NAME, HOSTS, SITES, canonical, is_novel_link, label
from sites import cf_state, crawlee_utils
from sites._image_io import IMAGE_ACCEPT
from sites.asura import AsuraSiteHandler
from sites.base import NovelNotSupportedError
from tests.novel_site_contract import Answer
from tests.test_novel_run import chapters, env  # noqa: F401 - fixture
from tests.test_volume_pipeline import TITLE, aio  # noqa: F401 - fixture

CF = "<html><title>Just a moment...</title>checking your browser challenge-platform cf-browser-verification</html>"
ARCHIVE = "https://novelarchive.st/novel?id=0123456789abcdef01234567"

# link -> is_novel_link
LINKS = {
    "https://atsu.moe/manga/x": True, "https://WWW.atsu.moe/x": True, "https://atsu.moe.evil.com/": False,
    "https://asurascans.com/novels/shadow-slave-a2cee785": True, "https://www.asuracomic.net/novels/x/chapter/5": True,
    "https://asurascans.com/comics/novels": False, "https://asurascans.com/comics/solo-max": False,
    "https://asurascans.com/novels/": False, "https://asurascans.com/novels": False, "https://asurascans.com/": False,
    "https://freewebnovel.io/old-slug": True, "https://freewebnovel.com/old-slug": False, "https://novelfull.com/x": False,
    "https://novelarchive.cc/novel?id=1": True, "https://lightnovel.to/novel/x": True, "https://lightnovel.top/novel/x": False,
    "https://mangafire.to/title/x": False, "not a link": False, "": False,
}


# -- links ---------------------------------------------------------------------------

def test_which_links_lead_to_a_novel():
    assert {u: is_novel_link(u) for u in LINKS} == LINKS
    assert not any(map(is_novel_link, (None, 5, ["https://atsu.moe/x"], b"https://atsu.moe/x")))


def test_the_screens_follow_the_same_rule(monkeypatch):
    if shutil.which("node") is None:
        pytest.skip("node not on PATH")
    for s in SITES:
        monkeypatch.setattr(type(s.source()), "built", True)
    rows = json.loads(json.dumps(sites.handler_capabilities()))
    module = (Path(__file__).resolve().parents[1] / "UI-source" / "src" / "lib" / "novel.js").as_uri()
    code = f"""const N = await import({json.dumps(module)}); const rows = {json.dumps([r for r in rows if r["novels"]])};
    const links = {json.dumps(list(LINKS))};
    process.stdout.write(JSON.stringify([links.map((l) => N.novelLink(l, rows)), N.novelLink(null, null),
      N.siteLabel("asura", rows), N.siteLabel("else", rows)]));"""
    r = subprocess.run(["node", "--input-type=module", "-e", code], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    got, none, *names = json.loads(r.stdout)
    assert {u: bool(k) for u, k in zip(LINKS, got)} == LINKS and none is None and names == ["Asura Scans", "else"]
    assert {k for k in got if k} == {"maybe", "path", "only"}


def test_every_host_has_its_handler_and_todays_host_is_the_one_asked():
    handlers = {s.name: sites.get_handler_by_name(s.name) for s in SITES}
    for host, site in HOSTS.items():
        for h in (host, f"www.{host}"):
            url = f"http://{h}{site.path or '/novel'}/Ab-1?id=2#volumes=k"
            assert sites.get_handler_for_url(url) is handlers[site.name], url
            assert canonical(url) == f"https://{site.hosts[0]}{site.path or '/novel'}/Ab-1?id=2#volumes=k"
    for s in SITES:  # a domain of the handler that no row knows would lose its novels
        assert {d.removeprefix("www.") for d in handlers[s.name].domains} == set(s.hosts)
        src = handlers[s.name].novel_source()
        assert type(src) is type(s.source()) and src.site == s.name and "~" not in s.name
    assert canonical("https://asuracomic.net/comics/x") == "https://asuracomic.net/comics/x"


def test_comics_do_not_notice_the_sites_without_comics():
    only = {s.name for s in SITES if s.only}
    assert len(only) == 4 and not only & {h.name for h in sites.iter_search_capable_handlers()}
    assert not only & {h.name for h in sites._BASE_HANDLERS}
    assert sites.get_handler_for_url("https://freewebnovel.com/x") is None


def test_a_link_is_refused_as_a_comic_without_a_request():
    for s in SITES:
        if s.only or s.path:
            h = sites.get_handler_by_name(s.name)
            with pytest.raises(NovelNotSupportedError):
                h.fetch_comic_context(f"https://{s.hosts[0]}{s.path or '/novel/'}x", None, None)


def test_a_session_for_a_novel_site_pauses_between_requests_and_never_repeats(monkeypatch):
    slept, asked = [], []
    monkeypatch.setattr("sites.hardening.time.sleep", slept.append)
    s = requests.Session()
    s.request = lambda method, url, **kw: asked.append(url) or Answer("no", 403)
    sites.get_handler_by_name("novelbuddy").configure_session(s, None)
    assert s.headers["Referer"] == "https://novelbuddy.me/"
    for _ in range(2):
        assert s.request("GET", "https://api.novelbuddy.me/titles/x").status_code == 403
    assert len(asked) == 2 and len(slept) == 1 and 0.5 < slept[0] < 1.4


# -- a site whose source is not written yet -------------------------------------------

@pytest.fixture
def unbuilt(monkeypatch):
    monkeypatch.setattr(type(BY_NAME["novelbuddy"].source()), "built", False)
    monkeypatch.setattr(type(BY_NAME["asura"].source()), "built", False)


def test_an_unbuilt_source_says_so():
    class Later(Unbuilt):
        site = "later"
    assert not Later().built and Later().search("x", None) == []
    with pytest.raises(SourceError, match="can't be downloaded yet"):
        Later().series("https://later.test/x", None)


def test_nothing_offers_an_unbuilt_site(unbuilt):
    assert not {"novelbuddy", "asura"} & {h.name for h, _s in sites.novel_sources()}
    rows = {r["name"]: r for r in sites.handler_capabilities()}
    assert rows["novelbuddy"]["novels"] is None is rows["asura"]["novels"] and rows["novelbuddy"]["display_name"] == "Novel Buddy"
    assert rows["atsumaru"]["novels"] == "maybe" and rows["mangafire"]["novels"] is None


@pytest.mark.parametrize("link", ["https://novelbuddy.com/x", "https://asurascans.com/novels/x"])
def test_a_link_to_an_unbuilt_site_ends_with_a_clear_message(aio, unbuilt, monkeypatch, tmp_path, capsys, link):  # noqa: F811
    monkeypatch.chdir(tmp_path)
    events = []
    monkeypatch.setattr(aio, "_emit", lambda kind, **f: events.append({"kind": kind, **f}))
    monkeypatch.setattr(sys, "argv", ["aio-dl.py", link, "--list-chapters"])
    with pytest.raises(SystemExit) as e:
        aio.main()
    assert "is a novel. Novels from this site can't be downloaded yet" in str(e.value.code)
    assert Reducer().apply(events[-1])["failureReason"] == FAILURE_TEXT["novel_unsupported"]
    told = U.listing_needs_check({"stdout": capsys.readouterr().out, "exitCode": 1})
    assert told["error"] == "novel_unsupported" and "can't be downloaded yet" in told["message"]


# -- reaching a site -------------------------------------------------------------------

def test_headers_go_out_with_one_request_and_pictures_are_asked_for_as_pictures():
    sent = []

    def request(url, **kw):
        sent.append(kw)
        return Answer(b"x" if "pic" in url else {"a": 1})
    net = Net(request)
    assert net.json("https://x.test/a") == {"a": 1} and net.json("https://x.test/a", {"X": "1"}) == {"a": 1}
    assert net.picture("https://x.test/pic") == b"x"
    assert sent == [{}, {"headers": {"X": "1"}}, {"headers": {"Accept": IMAGE_ACCEPT}}]


def test_the_shared_requests_pass_headers_on(aio):  # noqa: F811
    import aio_search_cli

    got = []

    class Scraper:
        def get(self, url, **kw):
            got.append(kw.get("headers", "none"))
            return Answer("ok")
    for mr in (aio.make_request, aio_search_cli._search_make_request_factory(timeout=5)):
        mr("https://x.test/a", Scraper())
        mr("https://x.test/a", Scraper(), headers={"A": "b"})
    assert got == ["none", {"A": "b"}] * 2


def test_a_page_without_a_charset_is_utf_8():
    r = requests.Response()
    r.status_code, r._content, r.encoding = 200, "caf\u00e9".encode(), "ISO-8859-1"
    r.headers["Content-Type"] = "text/html"
    assert Net(lambda url: r).page("https://x.test/") == "caf\u00e9"

    class Once(Answer):  # as curl_cffi's: no encoding can be set after the text was read
        read = False

        @property
        def text(self):
            self.read = True
            return self.content.decode(self.encoding)

        def __setattr__(self, name, value):
            assert name != "encoding" or not self.read
            super().__setattr__(name, value)
    once = Once("caf\u00e9", kind="text/html")
    once.encoding = "latin-1"
    assert Net(lambda url: once).page("https://x.test/") == "caf\u00e9"


def test_a_status_is_kept_with_its_error():
    def net(status):
        return Net(lambda url: Answer("long enough to be handed back " * 9, status))
    for status, kind in ((404, Gone), (410, Gone), (403, SourceError), (500, SourceError)):
        with pytest.raises(kind) as e:
            net(status).get("https://x.test/")
        assert e.value.status == status and type(e.value) is kind

    def dead(url):
        raise requests.ConnectionError("no route")
    with pytest.raises(SourceError) as e:
        Net(dead).get("https://x.test/")
    assert e.value.status == 0


@pytest.mark.parametrize("status", [403, 503, 200])
def test_a_check_is_passed_where_the_run_can(monkeypatch, status):
    seen = []
    monkeypatch.setattr(crawlee_utils, "rescue_cf_html", lambda url, scraper=None, **k: seen.append((url, scraper)) or '{"a": 1}')
    net = Net(lambda url: Answer(CF, status), session="S")
    assert net.page("https://x.test/a") == '{"a": 1}' and net.json("https://x.test/b") == {"a": 1}
    assert seen == [("https://x.test/a", "S"), ("https://x.test/b", "S")]


def test_a_check_that_stays_is_named_and_a_block_is_none(monkeypatch):
    def no(url, **k):
        raise RuntimeError("nothing can")
    monkeypatch.setattr(crawlee_utils, "rescue_cf_html", no)
    with pytest.raises(Check, match="x.test is behind a Cloudflare check"):
        Net(lambda url: Answer(CF, 403)).page("https://x.test/a")
    assert cf_state.pending_check("x.test")
    cf_state.reset()
    with pytest.raises(SourceError) as e:
        Net(lambda url: Answer(CF + "Sorry, you have been blocked", 403)).page("https://x.test/a")
    assert not isinstance(e.value, Check) and not cf_state.pending_check("x.test")


def test_a_page_that_is_gone_behind_the_check_is_gone(monkeypatch):
    def gone(url, **k):
        Answer("", 404).raise_for_status()
    monkeypatch.setattr(crawlee_utils, "rescue_cf_html", gone)
    with pytest.raises(Gone):
        Net(lambda url: Answer(CF, 403)).page("https://x.test/a")


def test_a_check_before_a_novels_list_is_reported_as_one(env, monkeypatch):  # noqa: F811
    def no(url, **k):
        raise crawlee_utils.InteractiveSolveBlocked("not here")
    monkeypatch.setattr(crawlee_utils, "rescue_cf_html", no)
    env.site.domains = ("volfake.test",)
    monkeypatch.setattr(env.aio, "make_request", lambda url, scraper, headers=None: Answer(CF, 403))
    env.src.units = lambda s, e, net: net.json("https://api.volfake.test/list")
    out = io.StringIO()
    with redirect_stdout(out), pytest.raises(SystemExit):
        env.run("--list-chapters")
    told = U.listing_needs_check({"stdout": out.getvalue(), "exitCode": 1})
    assert told["error"] == "needs_check" and "volfake.test" in told["message"]
    assert "Cloudflare check" in env.stop()  # a download names it too


# -- what a source may answer -----------------------------------------------------------

def test_a_page_may_come_with_remarks(env, capsys):  # noqa: F811
    env.src.text = lambda s, row, net: Page([["p", "", f"The text of {row['label']} is as long as it has to be.", []]], remarks=["no pictures here"])
    env.run("--chapters", "1")
    assert env.labels() == chapters(1) and "Chapter 1: no pictures here" in capsys.readouterr().out


def test_remarks_on_a_series_are_told(env, capsys):  # noqa: F811
    real = env.src.series

    def series(url, net):
        s = real(url, net)
        s.remarks = ["Volume 2 is not on this site"]
        return s
    env.src.series = series
    env.run("--list-chapters")
    listed = json.loads(capsys.readouterr().out)
    assert listed["remarks"] == ["Volume 2 is not on this site"] and listed["site_label"] == "volfake"
    env.run("--chapters", "1")
    assert "Volume 2 is not on this site" in capsys.readouterr().out


@pytest.mark.parametrize("kind", [Locked, Empty])
def test_a_chapter_without_a_text_for_us_is_not_saved_and_stops_nothing(env, kind):  # noqa: F811
    env.src.lists["g1"] = chapters(*range(1, 13))
    env.src.fail = {t: kind("no") for t in chapters(*range(2, 12))}
    env.run()
    assert env.labels() == chapters(1, 12) and env.src.asked.count("Chapter 2") == 1


@pytest.mark.parametrize("url,foreign", [("https://img.elsewhere.test/p", True), ("//broken", True), ("https://cdn.volfake.test/p", False)])
def test_a_picture_another_host_refuses_costs_only_itself(env, monkeypatch, url, foreign):  # noqa: F811
    env.src.text = lambda s, row, net: [["p", "", f"The text of {row['label']} is as long as it has to be.", []], ["img", url, "", ""]]
    asked = []

    def request(u, scraper, headers=None):
        if u != url:
            return env.request(u, scraper)
        asked.append(u)
        return Answer("no " * 60, 403)
    monkeypatch.setattr(env.aio, "make_request", request)
    if not foreign:
        assert "HTTP 403" in env.stop()
        return
    env.run()
    assert env.labels() == chapters(1, 2, 3, 4, 5) and len(asked) == 3, "a host that never answers is given up"
    assert env.meta()["novel"]["missing"] == 0


@pytest.mark.parametrize("said,want", [
    ("ongoing", "Ongoing"), ("OnGoing", "Ongoing"), (" Releasing ", "Ongoing"), ("complete", "Completed"), ("completed", "Completed"),
    ("hiatus", "Hiatus"), ("on_hiatus", "Hiatus"), ("canceled", "Cancelled"), ("Season 2", "Season 2"), ("", None), (None, None)])
def test_a_status_has_one_spelling(said, want):
    assert status_word(said) == Series("i", "t", "u", status=said).status == Hit("s", "u", "t", status=said).status == want


def test_check_all_without_completed_series_takes_an_ongoing_novel(env):  # noqa: F811
    """The ledger's word is what aio_core/updates.py checkable compares."""
    real = env.src.series

    def series(url, net):
        s = real(url, net)
        return Series(**{**vars(s), "status": "OnGoing"})
    env.src.series = series
    env.run()
    assert env.meta()["status"] == "Ongoing"


# -- reading many lists -------------------------------------------------------------------

def test_a_sweep_reads_one_novel_list_per_site_and_comics_as_before():
    def op(i, site, novel):
        return Op(op_id=i, lane="sweep", kind="list", owner="sweep", argv=[], site=site, novel=novel)

    def started(*ops):
        m = EngineModel()
        m.set_limit("sweep", 6)
        for o in ops:
            m.submit(o)
        return set(m.running), m
    comics = [op(f"c{n}", "asura", False) for n in range(3)]
    novels = [op(f"n{n}", "asura", True) for n in range(3)] + [op("b0", "novelbuddy", True)]
    assert started(*comics)[0] == {"c0", "c1", "c2"}
    running, m = started(*novels, *[op(f"c{n}", "asura", False) for n in range(3)])
    assert running == {"n0", "b0", "c0", "c1", "c2"}
    m.finished("n0", {})
    assert "n1" in m.running and "n2" not in m.running


# -- search ---------------------------------------------------------------------------------

class Finds(Source):
    def __init__(self, site, answer):
        self.site, self.answer = site, answer

    def search(self, query, net):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer() if callable(self.answer) else self.answer


def _status(kind, status):
    e = kind("x")
    e.status = status
    return e


def test_hanging_sites_share_one_deadline():
    hang = threading.Event()
    names = [s.name for s in SITES]
    start = time.monotonic()
    hits, errors = search("x", [(Finds(n, lambda: hang.wait(20)), None) for n in names] + [
        (Finds("fast", [Hit("fast", "u", "T", ai=True), Hit("fast", "v", "T")]), None)], 0.4)
    took = time.monotonic() - start
    hang.set()
    assert took < 1.2 and [h["url"] for h in hits] == ["v", "u"]
    assert [(e["site"], e["label"], e["kind"]) for e in errors] == [(n, label(n), "slow") for n in names]


def test_an_error_says_what_can_be_done():
    kinds = {"slow": [_status(SourceError, 0), _status(SourceError, 429), _status(SourceError, 502), TimeoutError()],
             "check": [_status(Check, 403)], "blocked": [_status(SourceError, 403)],
             "changed": [SourceError("odd"), KeyError("x"), _status(Gone, 404), BadBody("x")]}
    for kind, raised in kinds.items():
        for e in raised:
            hits, (error,) = search("x", [(Finds("novelbuddy", e), None)], 5)
            assert hits == [] and (error["kind"], error["label"]) == (kind, "Novel Buddy"), e


def test_a_hit_has_every_field_the_screens_read():
    (hit,), _ = search("x", [(Finds("asura", [Hit("asura", "u", "T")]), None)], 5)
    assert {k: hit[k] for k in ("label", "story", "fit", "why", "lacks", "suggested", "locked", "probe")} == {
        "label": "Asura Scans", "story": 1, "fit": 1, "why": [], "lacks": ["no italics or pictures"], "suggested": True, "locked": 0, "probe": None}


def test_a_link_as_a_hit():
    class One(Source):
        site = "atsumaru"

        def series(self, url, net):
            return Series("i", "T", "https://atsu.moe/manga/i", editions=[Edition("a", "A", 9, ai=True), Edition("b", "B", 5, locked=2)],
                          status="OnGoing", description="d" * 900)
    hit = of_link("u", One(), None)
    assert (hit["count"], hit["locked"], hit["ai"], hit["label"], hit["status"], len(hit["description"])) == (5, 2, False, "atsu.moe", "Ongoing", 600)


@pytest.fixture
def ask(aio, monkeypatch, capsys):  # noqa: F811
    """--search through the real main(), the site's answers by `reply(url)`."""
    import aio_search_cli

    def no(*a, **k):
        raise AssertionError("comics were searched")

    def run(query, reply, *argv):
        class Web:
            headers, cookies = {}, requests.cookies.RequestsCookieJar()

            def get(self, url, params=None, **_k):
                return reply(requests.Request("GET", url, params=params).prepare().url)
            request = None
        monkeypatch.setattr(aio_search_cli, "search_all", no)
        monkeypatch.setattr(aio_search_cli, "create_http_session", Web)
        monkeypatch.setattr(aio_search_cli.time, "sleep", lambda s: None)
        monkeypatch.setattr(sys, "argv", ["aio-dl.py", "--search", query, "--search-json", *argv])
        aio.main()
        return json.loads(capsys.readouterr().out)
    return run


def _atsu(medium="Novel"):
    def reply(url):
        if "allChapters" in url:
            return Answer({"chapters": [{"id": "c", "scanlationMangaId": "g", "index": 1, "title": "One", "pageCount": 0}]})
        return Answer({"mangaPage": {"id": "xyz", "title": "A Tale", "medium": medium, "chapters": [{"pageCount": 0}]}})
    return reply


@pytest.mark.parametrize("argv", [(), ("--search-kind", "novels"), ("--search-kind", "both")])
def test_a_pasted_novel_link_is_found_and_not_searched(ask, argv):
    data = ask("https://www.atsu.moe/manga/xyz", _atsu(), *argv)
    assert data["candidates"] == [] == data["novel_errors"] and data["query"] == "https://www.atsu.moe/manga/xyz"
    (hit,) = data["novels"]
    assert (hit["title"], hit["count"], hit["url"], hit["label"]) == ("A Tale", 1, "https://atsu.moe/manga/xyz", "atsu.moe")


def test_a_pasted_link_that_cannot_be_read_says_why(ask, unbuilt):
    data = ask("https://atsu.moe/manga/xyz", lambda url: Answer("busy", 503))
    assert data["novels"] == [] and [(e["site"], e["kind"]) for e in data["novel_errors"]] == [("atsumaru", "slow")]
    data = ask("https://novelbuddy.com/x", None)
    assert [(e["label"], e["kind"]) for e in data["novel_errors"]] == [("Novel Buddy", "unsupported")]


def test_a_comics_link_in_the_search_ends_as_before(ask):
    with pytest.raises(SystemExit, match="URL-mode is only supported"):
        ask("https://atsu.moe/manga/xyz", _atsu("Comic"))
    with pytest.raises(SystemExit, match="URL-mode is only supported"):
        ask("https://asurascans.com/comics/x", None)


def test_a_picked_novel_link_goes_on_to_the_download(ask, aio, monkeypatch):  # noqa: F811
    import aio_search_cli

    monkeypatch.setattr(aio_search_cli, "create_http_session", lambda: None)
    monkeypatch.setattr(aio_search_cli, "_novel_link", lambda *a: {"novels": [{"url": "https://atsu.moe/manga/xyz"}], "novel_errors": []})
    args = type("A", (), {"search": "https://atsu.moe/manga/xyz", "auto_pick": True})
    assert aio_search_cli.run_search_mode(args, None) == "https://atsu.moe/manga/xyz"


# -- an old address of a saved novel ----------------------------------------------------------

def test_an_old_host_never_reaches_the_source_or_the_folder(env, monkeypatch):  # noqa: F811
    from novels.sources import registry

    site = registry.Site("volfake", "Fake", ("volfake.test", "old.test"), "x", "X")
    monkeypatch.setitem(registry.HOSTS, "volfake.test", site)
    monkeypatch.setitem(registry.HOSTS, "old.test", site)
    real, seen = env.src.series, []
    env.src.series = lambda url, net: seen.append(url) or real(url, net)
    env.run("--chapters", "1")
    monkeypatch.setattr(sys, "argv", ["aio-dl.py", "http://www.old.test/s?x=1", "--output-dir", str(env.root), "--temp-dir", str(env.tmp)])
    env.events.clear()
    env.aio.main()
    assert seen[-1] == "https://volfake.test/s?x=1"
    assert [p.name for p in env.root.iterdir() if p.is_dir()] == [TITLE] and env.labels() == chapters(1, 2, 3, 4, 5)
    assert next(e for e in env.events if e["kind"] == "series")["url"] == "https://volfake.test/s?x=1"
