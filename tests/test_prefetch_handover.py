"""A chapter takes over what its background prefetch got, finished pages and
half-received ones, and a prefetch worker never writes where the chapter reads.

WHAT BROKE. The prefetch downloaded into the chapter's own folder. One page short,
or 300s late because a CDN trickled one image, and the whole folder was wiped: 112
finished pages of Tower of God 284 were downloaded again, and the slow page
restarted from byte 0 until the chapter was filled from another site
(bench/library-refresh/logs/tower-of-god/download-1.log). A worker still running
after that kept writing into the folder, where a rescue's pages may be by then.

The end-to-end tests drive the real main() with the fake sites of
tests/test_multisource_rescue.py; pages come from a local HTTP server that trickles
or cuts chosen pages, so the Range requests and the resumed bytes are real.

Cross-file: aio-dl.py — `_ImgPrefetchJob`, `_consume_image_prefetch`,
`_adopt_prefetched_pages`, `_prefetched_chapter`, `_release_image_prefetch`,
`_PagePartials`;
sites/base.py — `fast_download_images(partials=)`; queue and dedupe:
tests/test_image_prefetch.py.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

import pytest
import requests

import sites.base as base
from aio_core import resumable
from tests.test_chapter_retry_resume import downloads  # noqa: F401  (fixture)
from tests.test_multisource_rescue import (  # noqa: F401  (fixtures)
    A_SLICE, ALT_LAG, ALT_URL, P_SLICE, PRIMARY_URL, _cbz_for, _pages, _pages_of, _run, _Site,
    aio, env,
)

curl_only = pytest.mark.skipif(not base._CURL_CFFI_AVAILABLE, reason="curl_cffi not installed")

PREFETCH = ("--prefetch-image-workers", "4", "--image-prefetch-depth", "1",
            "--image-prefetch-parallel", "1", "--inline-chapter-backoff", "0")


# ── local image server ─────────────────────────────────────────────────────

class _Images(BaseHTTPRequestHandler):
    """/<site>/<label>/<page>. `behave[(site, label, page)]`:
      ("trickle", seconds) the whole object takes that long; honors Range
      ("cut",)             always closes half-way and ignores Range
      ("404",)
    """
    protocol_version = "HTTP/1.1"
    objects = None      # callable(site, label, page) -> bytes
    behave: dict = {}
    log: list = []      # (site, label, page, Range header)
    lock = threading.Lock()

    def log_message(self, *args):
        pass

    def do_GET(self):
        site, label, page = self.path.strip("/").split("/")
        key = (site, label, int(page))
        rng = self.headers.get("Range")
        with self.lock:
            self.log.append((*key, rng))
        how = self.behave.get(key, ("whole",))
        if how[0] == "404":
            self.send_error(404)
            return
        obj = self.objects(*key)
        start = int(rng[6:].rstrip("-")) if rng and how[0] != "cut" else 0
        body = obj[start:]
        self.send_response(206 if start else 200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        if start:
            self.send_header("Content-Range", f"bytes {start}-{len(obj) - 1}/{len(obj)}")
        self.end_headers()
        try:
            if how[0] == "trickle":
                step = max(1, int(len(obj) * 0.05 / how[1]))
                for i in range(0, len(body), step):
                    self.wfile.write(body[i:i + step])
                    self.wfile.flush()
                    time.sleep(0.05)
            elif how[0] == "cut":
                self.wfile.write(body[:len(body) // 2])
                self.close_connection = True
            else:
                self.wfile.write(body)
        except OSError:
            self.close_connection = True


class _Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    request_queue_size = 64     # the default 5 stalls a burst of connects for seconds

    def handle_error(self, request, client_address):
        pass    # the client cuts trickling transfers on purpose


@pytest.fixture
def images():
    _Images.behave, _Images.log = {}, []
    srv = _Server(("127.0.0.1", 0), _Images)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}"
    finally:
        srv.shutdown()
        srv.server_close()


class _FastSite(_Site):
    """A fake site on the curl_cffi path. `calls` records, per download call, the
    chapter and what `partials` it was given: None, or {page: bytes held}."""

    SUPPORTS_FAST_DOWNLOAD = base._CURL_CFFI_AVAILABLE
    domains = ()

    def __init__(self, url, *args, **kw):
        super().__init__(*args, **kw)
        self.url = url
        self.calls = []

    def get_chapter_images(self, chapter, scraper, make_request):
        paths = super().get_chapter_images(chapter, scraper, make_request)
        label = chapter["chap"]
        return [f"{self.url}/{self.name}/{label}/{i}" for i in range(1, len(paths) + 1)]

    def fast_download_images(self, tasks, **kw):
        given = kw.get("partials")
        self.calls.append((tasks[0][1].split("/")[-2], None if given is None
                           else {i: len(p.data) for i, p in given.items() if p.data}))
        return super().fast_download_images(tasks, **kw)


LABELS = [str(c) for c in range(1, 9)]


@pytest.fixture(scope="module", autouse=True)
def _rendered():
    """The fake pages are drawn on first use, which would eat the short waits and
    deadlines these tests set."""
    for story in range(1, len(LABELS) + ALT_LAG + 1):
        _pages(story, P_SLICE, "PNG")
        _pages(story, A_SLICE, "JPEG")


@pytest.fixture
def fast(aio, env, images, monkeypatch):
    labels = LABELS
    primary = _FastSite(images, "primaryfake", "primary.test", labels, lambda c: int(c), P_SLICE, "PNG")
    alt = _FastSite(images, "altfake", "alt.test", labels, lambda c: int(c) + ALT_LAG, A_SLICE, "JPEG")
    env["sites"].update({PRIMARY_URL: primary, ALT_URL: alt})
    by_name = {"primaryfake": primary, "altfake": alt}
    _Images.objects = staticmethod(lambda site, label, page: by_name[site].page_bytes(label, page))

    def probe(url, folder, name, scraper, cleanup=True):
        # The rescue's few-page probes always use dl_image.
        site, label, page = url.split("/")[-3:]
        path = os.path.join(folder, name)
        with open(path, "wb") as fh:
            fh.write(by_name[site].page_bytes(label, int(page)))
        return path

    monkeypatch.setattr(aio, "dl_image", probe)
    _ceiling(aio, monkeypatch, 2)
    return primary, alt


def _ceiling(aio, monkeypatch, multiplier):
    """Length of one attempt, in --http-timeout units."""
    monkeypatch.setattr(base, "_FAST_DL_CEILING_MULTIPLIER", multiplier)
    monkeypatch.setattr(aio, "_FAST_DL_CEILING_MULTIPLIER", multiplier)


def _requests(label, site="primaryfake"):
    """{page: [Range header of each request]}"""
    out: dict = {}
    for s, c, page, rng in _Images.log:
        if (s, c) == (site, label):
            out.setdefault(page, []).append(rng)
    return out


def _until(cond, seconds=60):  # only a hang gets there; 10 s was too short on a busy machine
    deadline = time.monotonic() + seconds
    while not cond():
        assert time.monotonic() < deadline
        time.sleep(0.01)


@pytest.fixture
def prefetch_ahead(aio, monkeypatch):
    """Fake chapters finish before a worker picks the next one up, and a job not
    begun is taken back: let it begin downloading first."""
    real = aio._consume_image_prefetch

    def consume(label):
        job = aio._image_prefetch_jobs.get(str(label))
        if job is not None:
            _until(lambda: job.downloading or job.done.is_set())
        return real(label)

    monkeypatch.setattr(aio, "_consume_image_prefetch", consume)


def _tmp_dir(tmp_path):
    return next(p for p in tmp_path.iterdir() if p.name.startswith("tmp_"))


# ── end to end, curl_cffi path ─────────────────────────────────────────────

@curl_only
def test_a_slow_page_survives_the_hand_over_and_finished_pages_are_not_asked_for_again(
        aio, env, fast, prefetch_ahead, monkeypatch, capsys):
    # Page 3 needs 10s, an attempt lasts 6s, and the chapter waits 3s for its
    # prefetch: the hand-over lands inside the first attempt.
    _Images.behave[("primaryfake", "2", 3)] = ("trickle", 10.0)
    monkeypatch.setattr(aio, "_PREFETCH_WAIT_S", 3.0)
    monkeypatch.setattr(aio, "_wait_image_prefetch", _join_generously(aio))
    _run(aio, monkeypatch, extra=(*PREFETCH, "--http-timeout", "3", "--verbose"))
    got = _requests("2")
    assert all(got[p] == [None] for p in got if p != 3), got
    # One whole request, then only continuations.
    assert got[3][0] is None and len(got[3]) > 1 and all(r for r in got[3][1:]), got[3]
    pages, ci = _pages_of(_cbz_for(env["out"], 2))
    assert pages == _pages(2, P_SLICE, "PNG") and "<AioRescue" not in ci
    out = capsys.readouterr().out
    assert "stopping it and taking over its pages" in out
    assert "Using prefetched files for 9/10 image(s)" in out


def _join_generously(aio):
    """The real wait, but the join (second wait of a job, its stop is set) gets
    20s: _PREFETCH_WAIT_S caps it too, and these tests shrink that one."""
    real = aio._wait_image_prefetch
    return lambda job, seconds: real(job, 20.0 if job.stop.is_set() else seconds)


@curl_only
def test_a_prefetch_one_page_short_keeps_the_rest(aio, env, fast, prefetch_ahead, monkeypatch, capsys):
    primary, _alt = fast
    _Images.behave[("primaryfake", "2", 3)] = ("404",)
    real = primary.fast_download_images

    def heal(tasks, **kw):
        # The prefetch's call is the one for all 10 pages; by the time the
        # chapter asks for what is missing, the page exists.
        if len(tasks) < 10:
            _Images.behave.clear()
        return real(tasks, **kw)

    monkeypatch.setattr(primary, "fast_download_images", heal)
    _run(aio, monkeypatch, extra=(*PREFETCH, "--verbose"))
    assert _requests("2") == {p: [None, None] if p == 3 else [None] for p in range(1, 11)}
    pages, _ci = _pages_of(_cbz_for(env["out"], 2))
    assert pages == _pages(2, P_SLICE, "PNG")
    assert "ended with 1/10 page(s) missing; keeping the rest" in capsys.readouterr().out


@curl_only
def test_the_chapter_deadline_does_not_cost_an_inline_retry_the_bytes(aio, env, fast, monkeypatch):
    # No prefetch. The attempt lasts 6s and outlasts the 3s deadline, which ends
    # the chapter's first try with page 3 half received.
    _Images.behave[("primaryfake", "2", 3)] = ("trickle", 10.0)
    _run(aio, monkeypatch, extra=("--http-timeout", "3", "--chapter-deadline-seconds", "3",
                                  "--inline-chapter-retries", "3", "--inline-chapter-backoff", "0"))
    got = _requests("2")
    assert got[3][0] is None and len(got[3]) > 1 and all(got[3][1:]), got[3]
    assert all(got[p] == [None] for p in got if p != 3), got
    pages, ci = _pages_of(_cbz_for(env["out"], 2))
    assert pages == _pages(2, P_SLICE, "PNG") and "<AioRescue" not in ci


@curl_only
def test_unfinished_bytes_stay_with_the_primary_and_end_with_the_chapter(aio, env, fast, monkeypatch):
    # Page 3 of chapter 5 never completes; the alt's chapter 3 holds story 5.
    primary, alt = fast
    _Images.behave[("primaryfake", "5", 3)] = ("cut",)
    _run(aio, monkeypatch, extra=("--http-max-retries", "2", "--inline-chapter-backoff", "0"))
    pages, ci = _pages_of(_cbz_for(env["out"], 5))
    assert pages == _pages(5, A_SLICE, "JPEG") and "<AioRescue" in ci
    ch5 = [held for label, held in primary.calls if label == "5"]
    assert ch5[0] == {} and set(ch5[1]) == {3}      # the near-miss retry gets them
    assert alt.calls and all(given is None for _label, given in alt.calls)
    assert [held for label, held in primary.calls if label == "6"][-1] == {}


# ── end to end, threaded path ──────────────────────────────────────────────

def test_a_worker_that_never_stops_cannot_change_a_rescued_chapter(aio, env, prefetch_ahead, monkeypatch):
    """Page 1 of chapter 5 hangs in the prefetch. The chapter goes on without it,
    fails on page 8, and is filled from the alt; the hung page arrives right after
    the alt's pages did, under the same file name."""
    env["sites"][PRIMARY_URL] = _Site("primaryfake", "primary.test", LABELS, lambda c: int(c),
                                      P_SLICE, "PNG", missing={("5", 8)})
    env["sites"][ALT_URL] = _Site("altfake", "alt.test", LABELS, lambda c: int(c) + ALT_LAG,
                                  A_SLICE, "JPEG")
    alt_count = len(_pages(5, A_SLICE, "JPEG"))
    inner = aio.dl_image
    release, landed = threading.Event(), threading.Event()
    late, alt_pages, lock = [], [], threading.Lock()

    def dl_image(url, folder, name, scraper, cleanup=True):
        if aio._in_background_prefetch() and url.endswith("primary.test/img/5/1"):
            release.wait(60)
            os.makedirs(folder, exist_ok=True)
            late.append(inner(url, folder, name, scraper, cleanup))
            landed.set()
            return late[0]
        path = inner(url, folder, name, scraper, cleanup)
        if "alt.test/img/3/" in url and os.path.basename(folder) == "ch_5":
            with lock:
                alt_pages.append(path)
                last = len(alt_pages) == alt_count
            if last:
                release.set()
                assert landed.wait(10)
        return path

    monkeypatch.setattr(aio, "dl_image", dl_image)
    monkeypatch.setattr(aio, "_PREFETCH_WAIT_S", 0.3)
    _run(aio, monkeypatch, extra=PREFETCH)
    assert late and os.path.basename(os.path.dirname(os.path.dirname(late[0]))) == ".prefetch"
    pages, ci = _pages_of(_cbz_for(env["out"], 5))
    assert "<AioRescue" in ci and pages == _pages(5, A_SLICE, "JPEG")


def _miss_in_prefetch(aio, monkeypatch, ending):
    """The background download never gets the page whose URL ends with `ending`."""
    inner = aio.dl_image

    def dl_image(url, folder, name, scraper, cleanup=True):
        if aio._in_background_prefetch() and url.endswith(ending):
            return None
        return inner(url, folder, name, scraper, cleanup)

    monkeypatch.setattr(aio, "dl_image", dl_image)


def test_a_failed_page_list_keeps_the_prefetched_pages_for_the_retry(
        aio, env, prefetch_ahead, monkeypatch, downloads):
    # Page 9 is missing, so the chapter asks for a list of its own.
    labels = [str(c) for c in range(1, 4)]
    primary = env["sites"][PRIMARY_URL] = _Site(
        "primaryfake", "primary.test", labels, lambda c: int(c), P_SLICE, "PNG")
    env["alts"].clear()
    _miss_in_prefetch(aio, monkeypatch, "/img/2/9")
    real, calls = primary.get_chapter_images, []

    def images(ch, s, mr):
        calls.append(ch["chap"])
        if ch["chap"] == "2" and calls.count("2") == 2:     # prefetch, then the chapter
            raise RuntimeError("list endpoint 500")
        return real(ch, s, mr)

    primary.get_chapter_images = images
    _run(aio, monkeypatch, extra=PREFETCH)
    assert calls.count("2") == 3
    assert len([u for u in downloads if "/img/2/" in u]) == 10
    pages, _ci = _pages_of(_cbz_for(env["out"], 2))
    assert pages == _pages(2, P_SLICE, "PNG")


# ── a page list that differs between the prefetch and the chapter ──────────

@pytest.fixture
def relisted(aio, env, prefetch_ahead, monkeypatch):
    """Chapter 2's page list can change per request: `site.relist(request number,
    urls)` returns the entries to serve. `site.job` is its prefetch job."""
    site = env["sites"][PRIMARY_URL] = _Site(
        "primaryfake", "primary.test", ["1", "2", "3"], lambda c: int(c), P_SLICE, "PNG")
    env["alts"].clear()
    site.relist, site.job = (lambda nth, urls: urls), None
    real, asked = site.get_chapter_images, []

    def images(ch, s, mr):
        urls = real(ch, s, mr)
        if ch["chap"] != "2":
            return urls
        asked.append(1)
        return site.relist(len(asked), urls)

    site.get_chapter_images = images
    consume = aio._consume_image_prefetch

    def remember(label):
        if str(label) == "2" and "2" in aio._image_prefetch_jobs:
            site.job = aio._image_prefetch_jobs["2"]
        return consume(label)

    monkeypatch.setattr(aio, "_consume_image_prefetch", remember)
    monkeypatch.setattr(aio, "_LIST_RETRY_BACKOFF", 0.0)
    return site


def _swap_3_and_4(urls):
    return [*urls[:2], urls[3], urls[2], *urls[4:]]


def _order(env):
    """The saved chapter 2 as page numbers of the story."""
    want = _pages(2, P_SLICE, "PNG")
    return [want.index(p) + 1 for p in _pages_of(_cbz_for(env["out"], 2))[0]]


IN_ORDER = list(range(1, 11))
SWAPPED = _swap_3_and_4(IN_ORDER)


def test_a_whole_prefetch_keeps_its_own_order(aio, env, relisted, downloads, monkeypatch):
    relisted.relist = lambda nth, urls: urls if nth == 1 else _swap_3_and_4(urls)
    _run(aio, monkeypatch, extra=PREFETCH)
    assert _order(env) == IN_ORDER
    assert len([u for u in downloads if "/img/2/" in u]) == 10


def test_a_page_that_could_not_be_moved_is_not_filled_from_another_order(
        aio, env, relisted, monkeypatch):
    relisted.relist = lambda nth, urls: urls if nth == 1 else _swap_3_and_4(urls)
    real = os.replace

    def replace(src, dst):
        if f".prefetch{os.sep}" in str(src) and "2_0004" in str(src) and ".prefetch" not in str(dst):
            raise PermissionError("held open by a scanner")
        return real(src, dst)

    monkeypatch.setattr(aio.os, "replace", replace)
    _run(aio, monkeypatch, extra=PREFETCH)
    assert _order(env) == SWAPPED


def test_a_worker_finishing_after_the_move_does_not_vouch_for_the_gap(
        aio, env, relisted, monkeypatch):
    release, inner = threading.Event(), aio.dl_image

    def dl_image(url, folder, name, scraper, cleanup=True):
        if aio._in_background_prefetch() and url.endswith("/img/2/4"):
            release.wait(30)
        return inner(url, folder, name, scraper, cleanup)

    def relist(nth, urls):
        if nth == 1:
            return urls
        release.set()
        assert relisted.job.done.wait(10)
        return _swap_3_and_4(urls)

    relisted.relist = relist
    monkeypatch.setattr(aio, "dl_image", dl_image)
    monkeypatch.setattr(aio, "_PREFETCH_WAIT_S", 0.5)
    _run(aio, monkeypatch, extra=PREFETCH)
    assert _order(env) == SWAPPED


def _with_bytes(site, urls, pages):
    """`urls` with the given page numbers of chapter 2 as in-process bytes."""
    num = lambda u: int(u.rsplit("/", 1)[1])
    return [{"type": "binary_image", "data": site.page_bytes("2", num(u)), "extension": ".png"}
            if num(u) in pages else u for u in urls]


def test_a_list_with_bytes_and_urls_is_taken_over_whole(aio, env, relisted, downloads, monkeypatch):
    lists = []

    def relist(nth, urls):
        lists.append(nth)
        return _with_bytes(relisted, urls, {1, 5})

    relisted.relist = relist
    _run(aio, monkeypatch, extra=PREFETCH)
    assert _order(env) == IN_ORDER and lists == [1]
    assert len([u for u in downloads if "/img/2/" in u]) == 8


def test_bytes_of_a_fresh_list_never_sit_beside_the_old_lists_files(
        aio, env, relisted, monkeypatch):
    # The prefetch misses page 9, so the chapter asks again and gets 1 and 2 swapped.
    def relist(nth, urls):
        if nth > 1:
            urls = [urls[1], urls[0], *urls[2:]]
        return _with_bytes(relisted, urls, {1})

    relisted.relist = relist
    _miss_in_prefetch(aio, monkeypatch, "/img/2/9")
    _run(aio, monkeypatch, extra=PREFETCH)
    assert _order(env) == [2, 1, *IN_ORDER[2:]]


def test_a_whole_prefetch_asks_for_no_second_list(aio, env, relisted, downloads, monkeypatch):
    lists = []

    def relist(nth, urls):
        lists.append(nth)
        return [u.replace("/img/", f"/mint{nth}/") for u in urls]

    relisted.relist = relist
    _run(aio, monkeypatch, extra=PREFETCH)
    assert lists == [1] and _order(env) == IN_ORDER
    assert len([u for u in downloads if "/2/" in u]) == 10


# ── handlers whose page list IS the download (MangaDex, MangaReader, Kagane) ──

@pytest.fixture
def bytes_site(aio, env, prefetch_ahead):
    """Every page comes as bytes, under MangaDex's entry shape. `site.fetched` =
    (chapter, page) per page download."""
    site = env["sites"][PRIMARY_URL] = _Site(
        "primaryfake", "primary.test", ["1", "2", "3"], lambda c: int(c), P_SLICE, "PNG")
    env["alts"].clear()
    site.fetched = []

    def images(ch, s, mr):
        out = []
        for i in range(1, len(_pages(int(ch["chap"]), P_SLICE, "PNG")) + 1):
            site.fetched.append((ch["chap"], i))
            out.append({"type": "binary_image", "data": site.page_bytes(ch["chap"], i),
                        "extension": ".png", "name": f"{i:04d}.png"})
        return out

    site.get_chapter_images = images
    return site


def test_a_prefetched_chapter_of_bytes_is_downloaded_once(aio, env, bytes_site, monkeypatch, capsys):
    _run(aio, monkeypatch, extra=(*PREFETCH, "--verbose"))
    assert len(bytes_site.fetched) == len(set(bytes_site.fetched))
    for chap in (1, 2, 3):
        pages, _ci = _pages_of(_cbz_for(env["out"], chap))
        assert pages == _pages(chap, P_SLICE, "PNG")
    assert "Using prefetched files for 10/10 image(s)" in capsys.readouterr().out


def test_an_empty_page_in_the_background_is_asked_for_again(aio, env, bytes_site, monkeypatch):
    real = bytes_site.page_bytes

    def page_bytes(label, i):
        first = bytes_site.fetched.count(("2", 4)) == 1
        return b"" if (label, i) == ("2", 4) and first else real(label, i)

    bytes_site.page_bytes = page_bytes
    _run(aio, monkeypatch, extra=PREFETCH)
    assert _pages_of(_cbz_for(env["out"], 2))[0] == _pages(2, P_SLICE, "PNG")


def test_a_collapsed_chapter_of_bytes_is_downloaded_once(aio, env, bytes_site, monkeypatch):
    # 2.1 and 2.2 become one chapter 2, whose pages are numbered through.
    story = {"1": 1, "2.1": 2, "2.2": 3, "3": 4}
    bytes_site.labels, bytes_site.story_of = list(story), story.__getitem__

    def images(ch, s, mr):
        out = []
        for i in range(1, 11):
            bytes_site.fetched.append((ch["chap"], i))
            out.append({"type": "binary_image", "data": bytes_site.page_bytes(ch["chap"], i),
                        "extension": ".png", "name": f"{i:04d}.png"})
        return out

    bytes_site.get_chapter_images = images
    _run(aio, monkeypatch, extra=(*PREFETCH, "--collapse-splits"))
    assert len(bytes_site.fetched) == len(set(bytes_site.fetched)) == 40
    assert _pages_of(_cbz_for(env["out"], 2))[0] == _pages(2, P_SLICE, "PNG") + _pages(3, P_SLICE, "PNG")


def test_bytes_that_could_not_be_written_are_fetched_again(aio, env, bytes_site, monkeypatch):
    real = os.replace

    def replace(src, dst):
        if f".prefetch{os.sep}ch_2" in str(src) and ".pending_2_0004" in str(src):
            raise OSError(28, "No space left on device")
        return real(src, dst)

    monkeypatch.setattr(aio.os, "replace", replace)
    _run(aio, monkeypatch, extra=PREFETCH)
    assert bytes_site.fetched.count(("2", 4)) == 2 and bytes_site.fetched.count(("3", 4)) == 1
    assert _pages_of(_cbz_for(env["out"], 2))[0] == _pages(2, P_SLICE, "PNG")


def test_a_rejected_page_that_cannot_be_deleted_is_not_reused_by_the_retry(
        aio, env, relisted, monkeypatch):
    # The prefetch misses page 9, so the new order's 3 and 4 are fetched again:
    # the old page 4 stays (held open), and its replacement fails once.
    relisted.relist = lambda nth, urls: urls if nth == 1 else _swap_3_and_4(urls)
    inner, failed = aio.dl_image, []

    def dl_image(url, folder, name, scraper, cleanup=True):
        if aio._in_background_prefetch():
            if url.endswith("/img/2/9"):
                return None
        elif name.startswith("2_0004") and not failed:
            failed.append(url)
            return None
        return inner(url, folder, name, scraper, cleanup)

    real = os.remove

    def remove(path, *a, **kw):
        if "2_0004" in str(path):
            raise PermissionError("held open by a scanner")
        return real(path, *a, **kw)

    monkeypatch.setattr(aio, "dl_image", dl_image)
    monkeypatch.setattr(aio.os, "remove", remove)
    _run(aio, monkeypatch, extra=PREFETCH)
    assert failed and _order(env) == SWAPPED


class _Killed(BaseException):
    """Stands in for the process dying: not an Exception, so nothing catches it."""


def test_a_kill_during_the_take_over_leaves_nothing_that_passes_for_a_finished_chapter(
        aio, env, prefetch_ahead, monkeypatch, tmp_path):
    labels = ["1", "2", "3"]
    env["sites"][PRIMARY_URL] = _Site("primaryfake", "primary.test", labels, lambda c: int(c),
                                      P_SLICE, "PNG")
    env["alts"].clear()
    real, moved = os.replace, []

    def replace(src, dst):
        if f".prefetch{os.sep}ch_2" in str(src):
            if len(moved) == 4:
                raise _Killed()
            moved.append(dst)
        return real(src, dst)

    monkeypatch.setattr(aio.os, "replace", replace)
    with pytest.raises(_Killed):
        _run(aio, monkeypatch, extra=PREFETCH)
    tmp = _tmp_dir(tmp_path)
    left = os.listdir(tmp / "ch_2")
    assert len(left) == 4 and not any(n.endswith("_complete") for n in left)
    assert resumable.cached_chapters(str(tmp)) == 1         # chapter 1 only

    monkeypatch.setattr(aio.os, "replace", real)
    with aio._image_prefetch_lock:                          # a new process has none
        aio._image_prefetch_seen.clear()
        aio._image_prefetch_jobs.clear()
    _run(aio, monkeypatch, extra=PREFETCH)
    for chap in (1, 2, 3):
        pages, _ci = _pages_of(_cbz_for(env["out"], chap))
        assert pages == _pages(chap, P_SLICE, "PNG")


# ── the hand-over itself ───────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _fresh_prefetch_state(aio):
    """The fake series reuse chapter numbers, and _image_prefetch_seen outlives a
    main() call."""
    def clear():
        with aio._image_prefetch_lock:
            aio._image_prefetch_seen.clear()
            aio._image_prefetch_jobs.clear()
    clear()
    yield
    clear()


class _ListSite:
    name = "s"
    SUPPORTS_FAST_DOWNLOAD = False

    def __init__(self, entries=("https://cdn/a/1.jpg", "https://cdn/a/2.jpg"), gate=None,
                 stash=None):
        self.entries, self.gate = entries, gate
        self.stash = {"_aux_assets": ["the worker's"]} if stash is None else stash
        self.asked = threading.Event()

    def get_item_images(self, chapter, scraper, make_request):
        self.asked.set()
        if self.gate is not None:
            self.gate.wait(30)
        chapter.update(self.stash)
        return list(self.entries)


def _enqueue(aio, tmp_path, site, chapter=None):
    folder = tmp_path / ".prefetch" / "ch_5"
    aio._start_image_prefetch(chapter or {"chap": "5"}, str(folder), None, site, 2)
    return aio._image_prefetch_jobs["5"], folder


def _writes():
    def dl_image(url, folder, name, scraper, cleanup=True):
        path = os.path.join(folder, name)
        with open(path, "wb") as fh:
            fh.write(url.encode())
        return path
    return dl_image


def _take(aio, tmp_path, monkeypatch, site, chapter=None):
    """Prefetch chapter 5, take it over -> (_prefetched_chapter's answer, the
    foreground's chapter dict)."""
    monkeypatch.setattr(aio, "dl_image", _writes())
    chapter = chapter or {"chap": "5"}
    queued, _folder = _enqueue(aio, tmp_path, site, chapter)
    assert queued.done.wait(10)
    job = aio._consume_image_prefetch("5")
    tdir = str(tmp_path / "ch_5")
    manifest = aio._adopt_prefetched_pages(job, tdir, "5")
    return aio._prefetched_chapter(job, manifest, "s", chapter, tdir, "5"), chapter


def test_the_page_list_comes_with_its_text_order_and_notes(aio, tmp_path, monkeypatch):
    text = {"type": "text", "paragraphs": ["hello"], "title": "Afterword"}
    blob = {"type": "binary_image", "data": b"x" * 300, "extension": ".png"}
    site = _ListSite([text, blob, "https://cdn/a/2.jpg"], stash={"_missing_pages": [7]})
    (entries, files), chapter = _take(aio, tmp_path, monkeypatch, site)
    assert entries == [text, {"type": "binary_image", "extension": ".png"}, "https://cdn/a/2.jpg"]
    assert files == {1: "5_0001.png", 2: "5_0002.jpg"}
    assert chapter == {"chap": "5", "_missing_pages": [7]}
    assert blob["data"]             # the handler may keep its own list


def test_a_chapter_with_music_gets_a_fresh_list(aio, tmp_path, monkeypatch):
    got, chapter = _take(aio, tmp_path, monkeypatch, _ListSite())
    assert got is None and chapter == {"chap": "5"}
    aio._image_prefetch_seen.clear()
    merged = {"chap": "5", "_merged_parts": [{"chap": "5.1"}, {"chap": "5.2"}]}
    shutil.rmtree(tmp_path / "ch_5")
    assert _take(aio, tmp_path, monkeypatch, _ListSite(), merged)[0] is None


def test_a_job_no_worker_picked_up_is_taken_back_at_once(aio, tmp_path, monkeypatch):
    import queue
    q = queue.Queue()
    monkeypatch.setattr(aio, "_image_prefetch_queue", q)
    monkeypatch.setattr(aio, "_ensure_image_prefetch_workers", lambda: None)
    site = _ListSite()
    job, folder = _enqueue(aio, tmp_path, site)
    t0 = time.monotonic()
    assert aio._consume_image_prefetch("5") is None
    assert time.monotonic() - t0 < 1.0
    q.put(None)
    aio._image_prefetch_worker_loop()       # the worker finds it later and drops it
    assert job.done.is_set() and not site.asked.is_set() and not folder.exists()


def test_a_job_still_waiting_for_its_page_list_is_not_joined(aio, tmp_path, monkeypatch):
    gate = threading.Event()
    site = _ListSite(gate=gate)
    monkeypatch.setattr(aio, "dl_image", _writes())
    monkeypatch.setattr(aio, "_PREFETCH_WAIT_S", 1.5)
    chapter = {"chap": "5"}
    job, folder = _enqueue(aio, tmp_path, site, chapter)
    # What a killed run left there must not be handed over as this job's.
    folder.mkdir(parents=True)
    (folder / "5_0001.jpg").write_bytes(b"old")
    aio._write_pages_manifest(str(folder), "s", 2, [(1, "https://cdn/a/1.jpg", "", "")])
    assert site.asked.wait(5)
    t0 = time.monotonic()
    assert aio._consume_image_prefetch("5") is None
    assert time.monotonic() - t0 < 2.5      # the wait, no join
    gate.set()
    assert job.done.wait(5)
    _until(lambda: not folder.exists())     # cleaned up just after done is set
    assert chapter == {"chap": "5"}         # the worker had its own copy


def test_a_worker_that_ignores_the_stop_bounds_the_wait_and_keeps_its_bytes(aio, tmp_path, monkeypatch):
    gate, writes = threading.Event(), _writes()

    def dl_image(url, folder, name, scraper, cleanup=True):
        if url.endswith("2.jpg"):
            gate.wait(30)
        return writes(url, folder, name, scraper)

    monkeypatch.setattr(aio, "dl_image", dl_image)
    monkeypatch.setattr(aio, "_PREFETCH_WAIT_S", 0.5)
    picked_up, folder = _enqueue(aio, tmp_path, _ListSite())
    _until(lambda: picked_up.downloading)
    t0 = time.monotonic()
    job = aio._consume_image_prefetch("5")
    assert time.monotonic() - t0 < 2.5
    assert job is not None and not job.done.is_set()
    tdir = tmp_path / "ch_5"
    manifest = aio._adopt_prefetched_pages(job, str(tdir), "5")
    assert manifest["urls"]["1"] == "https://cdn/a/1.jpg"
    assert sorted(os.listdir(tdir)) == [".pages.json", "5_0001.jpg"]
    aio._release_image_prefetch(job)
    gate.set()
    _until(lambda: job.done.is_set() and not folder.exists())
    assert sorted(os.listdir(tdir)) == [".pages.json", "5_0001.jpg"]


def test_the_stop_ends_retries_and_url_variants_on_the_threaded_path(aio, tmp_path, monkeypatch):
    stop, asked = threading.Event(), []

    class Scraper:
        def get(self, url, **kw):
            asked.append(url)
            stop.set()
            raise requests.exceptions.ConnectTimeout("silence")

    monkeypatch.setattr(aio.time, "sleep", lambda s: None)
    aio._PREFETCH_TLS.stop = stop
    try:
        assert aio.dl_image("https://cdn.test/a/1.jpg", str(tmp_path), "5_0001.jpg", Scraper()) is None
        assert len(asked) == 1
        # Not asked to stop: the watchdog of the chapter the foreground is on
        # still must not end it (RACE-2).
        stop.clear()
        watchdog = threading.Event()
        watchdog.set()
        monkeypatch.setattr(aio, "_CHAPTER_CANCEL", watchdog)
        assert aio._chapter_cancelled() is False
    finally:
        aio._PREFETCH_TLS.stop = None
    assert aio._chapter_cancelled() is True


class _Trickle(BaseHTTPRequestHandler):
    """200 KB at about 10 KB/s."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", "200000")
        self.end_headers()
        self.server.asked.append(self.path)
        try:
            for _ in range(200):
                self.wfile.write(b"x" * 1000)
                self.wfile.flush()
                time.sleep(0.1)
        except OSError:
            self.close_connection = True


@pytest.fixture
def trickle():
    srv = _Server(("127.0.0.1", 0), _Trickle)
    srv.asked = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv, f"http://127.0.0.1:{srv.server_port}"
    finally:
        srv.shutdown()
        srv.server_close()


def _stop_after_first_byte(aio, tmp_path, call):
    """Run `call` in a prefetch thread, stop it 1s into the transfer -> seconds
    it took to end after that."""
    stop = threading.Event()

    def work():
        aio._PREFETCH_TLS.stop = stop
        call()

    t = threading.Thread(target=work, daemon=True)
    t.start()
    time.sleep(1.5)
    assert t.is_alive()
    stop.set()
    t0 = time.monotonic()
    t.join(30)
    return time.monotonic() - t0


def test_the_stop_ends_a_trickling_page_on_the_threaded_path(aio, tmp_path, trickle):
    srv, url = trickle
    took = _stop_after_first_byte(aio, tmp_path, lambda: aio.dl_image(
        f"{url}/a/1.jpg", str(tmp_path), "5_0001.jpg", requests.Session()))
    assert took < 5 and len(srv.asked) == 1
    assert not [f for f in os.listdir(tmp_path) if f.startswith("5_")]


def test_the_stop_ends_trickling_url_variants(aio, tmp_path, trickle):
    # A 404 on the first URL sends the variants to a pool of their own.
    srv, url = trickle

    class Scraper(requests.Session):
        def get(self, u, **kw):
            if u.endswith("/a/1.jpg"):
                r = requests.Response()
                r.status_code, r.url, r._content = 404, u, b""
                return r
            return super().get(u, **kw)

    took = _stop_after_first_byte(aio, tmp_path, lambda: aio.dl_image(
        f"{url}/a/1.jpg", str(tmp_path), "5_0001.jpg", Scraper()))
    assert took < 5 and len(srv.asked) > 1
    assert os.listdir(tmp_path) == []


def test_the_chapter_deadline_still_lets_a_foreground_page_finish(aio, tmp_path, trickle, monkeypatch):
    _srv, url = trickle
    watchdog = threading.Event()
    monkeypatch.setattr(aio, "_CHAPTER_CANCEL", watchdog)
    threading.Timer(0.5, watchdog.set).start()
    ok, _err, _ct = aio._try_download_url(
        f"{url}/a/1.jpg", str(tmp_path / "x"), "5_0001.jpg", requests.Session(), 1, 0)
    assert ok and (tmp_path / "x").stat().st_size == 200_000


def test_waiting_for_a_prefetch_sends_heartbeats(aio, monkeypatch):
    # The supervisor kills a worker that is silent for --job-stall-timeout.
    beats = []
    monkeypatch.setattr(aio, "_hb", lambda *a: beats.append(a))
    job = aio._ImgPrefetchJob({"chap": "9"}, "nowhere", None, None, 1, 1, "9")
    assert aio._wait_image_prefetch(job, 2.5) is False
    assert 2 <= len(beats) <= 4
    beats.clear()
    job.done.set()
    assert aio._wait_image_prefetch(job, 2.5) is True and beats == []


# ── which bytes belong to which page ───────────────────────────────────────

def _tasks(urls):
    return [(i, u, "dir", f"5_{i:04d}.jpg") for i, u in enumerate(urls, 1)]


def _held(aio, urls, site="s"):
    store = aio._PagePartials()
    pages = store.for_list(site, len(urls), _tasks(urls))
    for i in range(1, len(urls) + 1):
        pages[i] = object()
    return store


def test_partials_follow_the_page_across_rotated_tokens_only(aio):
    old = [f"https://cdn/x/{i}.jpg?t=1" for i in (1, 2, 3)]
    new = [f"https://cdn/x/{i}.jpg?t=2" for i in (1, 2, 3)]
    assert set(_held(aio, old).for_list("s", 3, _tasks(new))) == {1, 2, 3}
    assert _held(aio, old).for_list("other", 3, _tasks(old)) == {}
    assert _held(aio, old).for_list("s", 4, _tasks(old + ["https://cdn/x/4.jpg"])) == {}
    assert set(_held(aio, old).for_list("s", 3, _tasks([old[0], old[2], old[1]]))) == {1}
    # One path for every page: only the full URL tells them apart.
    proxy = [f"https://proxy/?url={i}&t=1" for i in (1, 2)]
    assert _held(aio, proxy).for_list("s", 2, _tasks([u + "0" for u in proxy])) == {}
    assert set(_held(aio, proxy).for_list("s", 2, _tasks(proxy))) == {1, 2}


def test_taking_over_partials_empties_the_source(aio):
    urls = ["https://cdn/x/1.jpg"]
    a, b = _held(aio, urls), aio._PagePartials()
    b.take(a)
    assert a.for_list("s", 1, _tasks(urls)) == {} and set(b.for_list("s", 1, _tasks(urls))) == {1}
    b.clear()
    assert b.for_list("s", 1, _tasks(urls)) == {}


def test_files_are_matched_by_url_never_by_position(aio):
    old = [f"https://cdn/x{i}/{i}.jpg" for i in (1, 2)]
    new = [f"https://cdn/y{i}/{i}.jpg" for i in (1, 2)]
    manifest = {"site": "s", "count": 2, "urls": {str(i): u for i, u in enumerate(old, 1)}}
    files = ["5_0001.jpg", "5_0002.webp"]

    def reuse(tasks, files=files):
        return aio._resumable_pages(manifest, "s", 2, tasks, files, "5")

    assert reuse(_tasks(old)) == {1: "5_0001.jpg", 2: "5_0002.webp"}
    assert reuse(_tasks(new)) == {}
    assert reuse(_tasks([old[0], new[1]])) == {1: "5_0001.jpg"}
    # Two files for one page: which is the current one is unknown.
    assert reuse(_tasks(old), ["5_0001.jpg", "5_0001.webp", "5_0002.jpg"]) == {2: "5_0002.jpg"}


# ── sites/base.py: partials across calls ───────────────────────────────────

class _Plain(base.BaseSiteHandler):
    name = "plain"
    domains = ()


def _cut_then(images, tmp_path, partials):
    """One attempt at page 1 of chapter 1, which the server cuts half-way."""
    return _Plain().fast_download_images(
        [(1, f"{images}/s/1/1", str(tmp_path), "1_0001.jpg")],
        timeout=2.0, attempts=1, partials=partials)


@curl_only
def test_an_object_that_changed_between_calls_is_fetched_whole(images, tmp_path):
    a, b = _pages(1, P_SLICE, "PNG")[0], _pages(2, P_SLICE, "PNG")[0]
    n = min(len(a), len(b))                     # same length: only the bytes differ
    current = [a[:n]]
    _Images.objects = staticmethod(lambda *key: current[0])
    _Images.behave[("s", "1", 1)] = ("cut",)
    partials: dict = {}
    assert _cut_then(images, tmp_path, partials)[0][1] is None
    assert 0 < len(partials[1].data) < n
    current[0] = b[:n]
    _Images.behave.clear()
    got = _Plain().fast_download_images(
        [(1, f"{images}/s/1/1", str(tmp_path), "1_0001.jpg")],
        timeout=2.0, attempts=3, partials=partials)[0][1]
    with open(got, "rb") as fh:
        assert fh.read() == b[:n]
    assert [r[3] is None for r in _Images.log] == [True, False, True]
    assert partials == {}                       # a finished page holds nothing


@curl_only
def test_held_bytes_are_bounded(images, tmp_path, monkeypatch):
    _Images.objects = staticmethod(lambda *key: _pages(1, P_SLICE, "PNG")[0])
    _Images.behave[("s", "1", 1)] = ("cut",)
    monkeypatch.setattr(base, "_FAST_DL_PARTIALS_MAX_BYTES", 1000)
    partials: dict = {}
    _cut_then(images, tmp_path, partials)
    assert not partials[1].data
