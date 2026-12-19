"""aio_core/library (P3 S2): the scan must hand the renderer EXACTLY what
UI-source/electron/library.js scanLibrary produced.

library.js and series-ledger.js were deleted in P3; the oracle is their git
1d8e8b5 copies (tests/old_electron.py), so the oracle tests skip in a clone
without that commit.

The equality test builds a fixture library on disk that hits the rules a port
gets wrong (collation of Turkish/case/number titles, Komikku and legacy names,
image-only series with mixed folder names, volumes, a junction, unreadable and
odd ledgers, sub-millisecond mtimes), runs library.js on it under node, runs the
Python scan with node's collator as the host, and compares the JSON.
The ledger helpers are checked against series-ledger.js on shared inputs.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import sys

import pytest

from aio_core.library import ledger_view as lv
from aio_core.library.scan import build, cache_path, scan_library, walk
from aio_core.rpc import wire_json
from tests import old_electron

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ELECTRON = os.path.join(REPO, "UI-source", "electron")
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="node not on PATH")
needs_oracle = pytest.mark.skipif(not old_electron.available(), reason=f"needs git {old_electron.REV}")


def node_json(script: str, *args) -> object:
    """Run `script` under node from the folder holding the 1d8e8b5 library.js /
    series-ledger.js, so `require('./library.js')` loads the oracle."""
    out = subprocess.run([NODE, "-e", script, *map(str, args)], capture_output=True, text=True,
                         encoding="utf-8", check=True, cwd=old_electron.old_electron_dir())
    return json.loads(out.stdout)


def node_collate(groups: list) -> list:
    script = ("const {rankGroup}=require('./core/library-host.js');let s='';process.stdin.on('data',d=>s+=d);"
              "process.stdin.on('end',()=>{const g=JSON.parse(s);"
              "process.stdout.write(JSON.stringify(g.map(x=>rankGroup(x.options,x.strings))))})")
    out = subprocess.run([NODE, "-e", script], input=json.dumps(groups), capture_output=True, text=True,
                         encoding="utf-8", check=True, cwd=ELECTRON)
    return json.loads(out.stdout)


def write(path, data=b"x" * 10, ns=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
    if ns is not None:
        os.utime(path, ns=(ns, ns))


def ledger(folder, obj_or_bytes):
    data = obj_or_bytes if isinstance(obj_or_bytes, bytes) else json.dumps(obj_or_bytes).encode("utf-8")
    write(os.path.join(folder, ".aio_series.json"), data)


@pytest.fixture
def library(tmp_path):
    root = str(tmp_path / "manga")
    thumbs = str(tmp_path / "thumb-cache")
    os.makedirs(thumbs)
    j = os.path.join
    ns = 1_700_000_000_212_500_000

    sl = j(root, "Solo Leveling")
    for i, name in enumerate(["Solo Leveling Ch 1-50.pdf", "Solo Leveling Ch 10.pdf", "Solo Leveling Ch 2.pdf",
                              "Solo Leveling Ch 5~5.PDF", "notes.txt", ".hidden.pdf"]):
        write(j(sl, name), ns=ns + i * 333_333)
    ledger(sl, {"site": "asura", "hid": "sl1", "url": "https://WWW.Asura.com/series/SL/", "anilist_id": 105398,
                "cover": "https://img.example/sl.jpg", "chapters_downloaded": [1, "2", 10, "5.5"]})
    write(cache_path(thumbs, "https://img.example/sl.jpg", "cover_"), b"j" * 200)

    fork = j(root, "Solo Leveling (2)")
    write(j(fork, "Solo Leveling Ch 51.pdf"), ns=ns)
    ledger(fork, {"site": "asura", "hid": "sl1", "title": "Solo Leveling"})
    write(cache_path(thumbs, j(fork, "Solo Leveling Ch 51.pdf")), b"p" * 200)

    other = j(root, "SL other source")
    write(j(other, "SL other source Ch 1.cbz"))
    ledger(other, {"site": "weeb", "url": "https://weeb.example/sl", "anilist_id": 105398})

    # "Ábc"/"ａbc" (full-width a): equal at base strength, so their order is the
    # stable readdir order, which the stricter default strength reverses; this
    # pair is what catches a title sort at the wrong strength.
    for title in ("istanbul", "İstanbul", "Abc 10", "abc 9", "Ünïcode Ttl", "Zeta", "Ábc", "ａbc"):
        write(j(root, title, f"{title}.epub"))

    kom = j(root, "Komikku Series")
    for name in ("Ch.005 - Start.cbz", "Vol.01 Ch.006.cbz", "Ch.005.5.cbz", "Komikku Series Vol.01.cbz",
                 "Komikku Series Vol.2~5.epub", "cover.png"):
        write(j(kom, name))
    ledger(kom, {"title": "Komikku Series", "volumes": {"schema": 1, "downloaded": ["3", 1], "ignored": []},
                 "chapters_downloaded": []})

    img = j(root, "Image Only")
    for d, pages in {"Chapter_10": ["1.jpg", "10.jpg", "2.PNG", "a.txt"], "Chapter_1.5": ["01.webp"],
                     "ch_2": ["b.jpg", "a.jpg"], "Chapter_1": ["x.avif", "Ábc.jpg", "ａbc.jpg"],
                     "Chapter_empty": ["readme.md"], "Chapter_Ábc": ["1.jpg"], "Chapter_ａbc": ["1.jpg"],
                     "Volume_3": ["1.jpg"]}.items():
        for k, page in enumerate(pages):
            write(j(img, "images", d, page), b"i" * (k + 7), ns=ns + k * 1_000_499)
    ledger(img, {"format": "none", "url": "https://x.example/img", "last_downloaded_at": "2026-01-01T00:00:00Z"})

    # Many chapter folders under the inconsistent order comparator (number,
    # else localeCompare: Chapter_10 / ch_20 / ch_x cycle). scan.py sorts them
    # with jsval.sort (V8's algorithm). Measured 2026-12-09: on folders listed in
    # readdir (name) order CPython's sorted() happened to agree on ~400 random
    # sets, so this case guards the comparator, not the algorithm; the
    # algorithm is proven in test_aio_core_update_check.py test_jsval_sort_is_v8s_sort.
    mixed = j(root, "Mixed Chapters")
    rnd = random.Random(5)
    names = set()
    while len(names) < 90:
        n = rnd.randint(0, 120)
        names.add(rnd.choice([f"Chapter_{n}", f"ch_{n}", f"Chapter_{n}.5", f"ch_{n}x",
                              rnd.choice(["ch_x", "Chapter_extra", "ch_Special", "Chapter_a", "ch_b"])]))
    for d in sorted(names):
        write(j(mixed, "images", d, "1.jpg"))
    ledger(mixed, {"format": "none", "url": "https://x.example/mixed"})

    vol_only = j(root, "Volume Only")
    write(j(vol_only, "images", "Volume_1", "1.jpg"))
    ledger(vol_only, {"volumes": {"schema": 1, "downloaded": []}})

    # Not series: empty, metadata-only, hidden, a plain file at the root.
    os.makedirs(j(root, "Empty"))
    ledger(j(root, "Meta Only"), {"url": "https://x.example/m"})
    write(j(root, ".aio_coord", "x.pdf"))
    write(j(root, "stray.pdf"))

    # Ledgers JSON.parse refuses → seriesMeta null.
    for name, raw in (("Bom Ledger", b'\xef\xbb\xbf{"url": "u"}'), ("NaN Ledger", b'{"a": NaN}'),
                      ("Bad Utf8", b'{"title": "caf\xe9"}')):
        write(j(root, name, f"{name}.cbz"))
        ledger(j(root, name), raw)
    # A ledger that is valid JSON but not an object.
    write(j(root, "Array Ledger", "Array Ledger.cbz"))
    ledger(j(root, "Array Ledger"), [1, 2])

    if os.name == "nt":  # a junction is a reparse point: Node's readdir calls it a link, not a folder
        target = j(str(tmp_path), "elsewhere")
        write(j(target, "Linked Ch 1.pdf"))
        subprocess.run(["cmd", "/c", "mklink", "/J", j(root, "Linked"), target], check=True, capture_output=True)
    return root, thumbs


OLD_SCAN = ("const {scanLibrary}=require('./library.js');"
            "process.stdout.write(JSON.stringify(scanLibrary(process.argv[1],process.argv[2])))")


@needs_oracle
def test_scan_equals_library_js(library):
    root, thumbs = library
    want = node_json(OLD_SCAN, root, thumbs)
    got = json.loads(wire_json(scan_library(root, thumbs, node_collate)))
    assert [e["title"] for e in got] == [e["title"] for e in want]
    for g, w in zip(got, want):
        assert g == w, g["title"]
    assert got == want
    titles = [e["title"] for e in got]
    assert "Linked" not in titles or os.name != "nt"
    assert "Empty" not in titles and "Meta Only" not in titles and "Volume Only" in titles


@needs_oracle
def test_one_broken_ledger_no_longer_fails_the_scan(library, capsys):
    root, thumbs = library
    # Each of these made library.js throw for the WHOLE library (a string list
    # has no .map; crypto cannot hash a number). A string chapters_downloaded
    # never reaches a .map in the scan, so it is listed with its ledger.
    for name, meta in (("Str Volumes", {"volumes": {"downloaded": "1,2"}}), ("Num Cover", {"cover": 5}),
                       ("Str Chapters", {"chapters_downloaded": "1,2"})):
        write(os.path.join(root, name, f"{name}.cbz"))
        ledger(os.path.join(root, name), meta)
    with pytest.raises(subprocess.CalledProcessError):
        node_json(OLD_SCAN, root, thumbs)  # library.js threw for the whole library
    got = scan_library(root, thumbs, node_collate)
    by = {e["title"]: e for e in got}
    assert by["Str Volumes"]["seriesMeta"] is None and by["Num Cover"]["seriesMeta"] is None
    assert by["Str Chapters"]["seriesMeta"] == {"chapters_downloaded": "1,2"}
    assert by["Solo Leveling"]["seriesMeta"]["hid"] == "sl1"
    assert "listed without it" in capsys.readouterr().err


def test_collate_failure_fails_the_scan(library):
    root, thumbs = library

    def refuse(groups):
        raise RuntimeError("host gone")
    with pytest.raises(RuntimeError, match="host gone"):
        build(walk(root), thumbs, refuse)


LABELS = [1, "1.0", "02", "0x10", "", " 3 ", None, True, "abc", "Abd", "1e3", "-0", 2.5, "١٢", "\x1c5", "\U0001F600", "￿"]


@needs_oracle
def test_ledger_view_matches_series_ledger_js():
    names = ["Foo Vol.01.cbz", "Foo Vol.2~5.pdf", "Foo Vol.03", "Vol.01 Ch.005.cbz", "Bar Vol.4.cbz",
             "Foo  Vol.7.epub", "Foo Vol.8.cbz", "Foo Vol.9.cbz\n", "Vol.10.zip"]
    titles = ["Foo", "Foo: The_Series. ", None, "", "a  b", "x\x1cy", "...", {"a": 1}]
    metas = [{}, None, [1], {"chapters_downloaded": [1, "2"]}, {"volumes": {}}, {"volumes": []},
             {"volumes": {"downloaded": ["1", 2], "language": "en"}, "language": "ko", "format": "cbz"},
             {"chapters_downloaded": []}]
    script = """
const L=require('./series-ledger.js');const a=JSON.parse(process.argv[1]);
process.stdout.write(JSON.stringify({
  labels: a.labels.map(L.itemLabel),
  sorted: L.sortedLabels(a.labels.filter(x=>x!==null&&x!==true)),
  vol: a.names.map(n=>[L.parseVolumeNumberFromName(n),L.parseVolumeNumberFromName(n,'Foo')]),
  raw: ['Volume_3','volume_2.5','Volume_1~5','Volume_x','Volume_4\\n'].map(L.parseRawVolumeDir),
  base: a.titles.map(L.volumeFileBase),
  views: a.metas.map(m=>[L.kindView(m,'chapter'),L.kindView(m,'volume'),L.trackedKinds(m),L.trackedKinds(m,{volumeFilesPresent:true})]),
}))"""
    want = node_json(script, json.dumps({"labels": LABELS, "names": names, "titles": titles, "metas": metas}))
    got = {
        "labels": [lv.item_label(x) for x in LABELS],
        "sorted": lv.sorted_labels([x for x in LABELS if x is not None and x is not True]),
        "vol": [[lv.parse_volume_number_from_name(n), lv.parse_volume_number_from_name(n, "Foo")] for n in names],
        "raw": [lv.parse_raw_volume_dir(n) for n in ["Volume_3", "volume_2.5", "Volume_1~5", "Volume_x", "Volume_4\n"]],
        "base": [lv.volume_file_base(t) for t in titles],
        "views": [[lv.kind_view(m, "chapter"), lv.kind_view(m, "volume"), lv.tracked_kinds(m),
                   lv.tracked_kinds(m, volume_files_present=True)] for m in metas],
    }
    assert json.loads(wire_json(got)) == want


def test_wire_json_writes_what_json_stringify_would():
    line = wire_json({"a": float("inf"), "b": [float("nan"), 1.5], "s": "x\ud800y", "k": "한"})
    assert json.loads(line) == {"a": None, "b": [None, 1.5], "s": "x\ud800y", "k": "한"}
    line.encode("utf-8")
    out = subprocess.run([NODE, "-e", "process.stdout.write(JSON.stringify(JSON.parse(process.argv[1]).s.length))",
                          line], capture_output=True, text=True, encoding="utf-8", check=True)
    assert json.loads(out.stdout) == 3


# ── the library thread and the cover worker ──

import http.server  # noqa: E402
import threading  # noqa: E402
from concurrent.futures import Future  # noqa: E402

from aio_core.library import covers as cv  # noqa: E402
from aio_core.library.service import Library  # noqa: E402


class FakeHost:
    """host.collate answers with node's collator (optionally held on a gate);
    host.pdfThumb writes a small file and records the call."""

    def __init__(self, gate=None):
        self.gate = gate
        self.collates = 0
        self.pdf = []

    def __call__(self, method, params):
        f = Future()
        if method == "host.collate":
            self.collates += 1
            if self.gate is not None and self.collates == 1:
                self.gate.wait(10)
            f.set_result(node_collate(params["groups"]))
        elif method == "host.pdfThumb":
            self.pdf.append(params["pdfPath"])
            write(params["outPath"], b"t" * 200)
            f.set_result({"ok": True})
        else:
            f.set_exception(RuntimeError(method))
        return f


def make_library(tmp_path, root, host):
    events = []
    lib = Library(str(tmp_path / "data"), lambda m, p: events.append((m, p)), host, lambda: str(tmp_path))
    os.environ["AIO_OUTPUT_DIR"] = root
    return lib, events


@pytest.fixture
def output_dir_env():
    old = os.environ.get("AIO_OUTPUT_DIR")
    yield
    if old is None:
        os.environ.pop("AIO_OUTPUT_DIR", None)
    else:
        os.environ["AIO_OUTPUT_DIR"] = old


def test_a_call_during_a_scan_gets_the_next_scan(tmp_path, output_dir_env):
    root = str(tmp_path / "manga")
    write(os.path.join(root, "A", "A.cbz"))
    gate = threading.Event()
    host = FakeHost(gate)
    lib, events = make_library(tmp_path, root, host)
    try:
        first = lib.methods()["core.library.scan"]({})
        while host.collates == 0:
            threading.Event().wait(0.01)
        write(os.path.join(root, "B", "B.cbz"))  # lands after scan 1 read the disk
        second = lib.methods()["core.library.scan"]({})
        third = lib.methods()["core.library.scan"]({})
        gate.set()
        assert [e["title"] for e in first.result(10)] == ["A"]
        assert [e["title"] for e in second.result(10)] == ["A", "B"]
        assert third.result(10) is second.result(10)  # one shared follow-up scan
        assert host.collates == 2
        assert [m for m, _ in events].count("library.changed") == 2
    finally:
        lib.stop()


def test_scan_queues_covers_and_sweeps_orphans(tmp_path, output_dir_env):
    root = str(tmp_path / "manga")
    write(os.path.join(root, "Web", "Web.cbz"))
    ledger(os.path.join(root, "Web"), {"cover": "https://img.example/w.jpg"})
    write(os.path.join(root, "Pdf", "Pdf Ch 1.pdf"))
    host = FakeHost()
    lib, events = make_library(tmp_path, root, host)
    orphan = os.path.join(lib.thumb_cache_dir, "cover_" + "0" * 32 + ".jpg")
    write(orphan)
    got = []
    lib.covers._download = lambda url, d: (got.append(url), write(cv.cache_path(d, url, "cover_"), b"c" * 200),
                                           cv.cache_path(d, url, "cover_"))[2]
    try:
        entries = lib.methods()["core.library.scan"]({}).result(10)
        assert not os.path.exists(orphan)
        assert all(e["thumbPath"] is None for e in entries)
        deadline = threading.Event()
        for _ in range(500):
            if len([m for m, _ in events if m == "library.thumb"]) == 2:
                break
            deadline.wait(0.01)
        thumbs = {p["folderPath"]: p["thumbPath"] for m, p in events if m == "library.thumb"}
        assert got == ["https://img.example/w.jpg"]
        assert host.pdf == [os.path.join(root, "Pdf", "Pdf Ch 1.pdf")]
        assert set(thumbs) == {os.path.join(root, "Web"), os.path.join(root, "Pdf")}
        again = {e["title"]: e for e in lib.methods()["core.library.scan"]({}).result(10)}
        assert again["Web"]["webCoverCached"] and again["Pdf"]["thumbPath"] == thumbs[os.path.join(root, "Pdf")]
    finally:
        lib.stop()


class _Server(http.server.BaseHTTPRequestHandler):
    hits: list = []

    def do_GET(self):  # noqa: N802
        type(self).hits.append((self.path, self.headers.get("Referer")))
        if self.path == "/old.jpg":
            self.send_response(302)
            self.send_header("Location", "/new.jpg")
            self.end_headers()
        elif self.path == "/loop.jpg":
            self.send_response(301)
            self.send_header("Location", "/loop.jpg")
            self.end_headers()
        elif self.path == "/tiny.jpg":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"x")
        elif self.path == "/moved":
            self.send_response(302)
            self.send_header("Location", "/표 지.jpg".encode("utf-8").decode("latin-1"))
            self.end_headers()
        elif self.path in ("/new.jpg", "/%ED%91%9C%20%EC%A7%80.jpg"):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"J" * 500)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *a):
        pass


def test_download_cover_keys_a_redirect_by_its_original_url(tmp_path):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Server)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    d = str(tmp_path / "thumbs")
    try:
        path = cv.download_cover(base + "/old.jpg", d)
        assert path == cv.cache_path(d, base + "/old.jpg", "cover_")
        assert open(path, "rb").read() == b"J" * 500
        assert _Server.hits == [("/old.jpg", base + "/"), ("/new.jpg", base + "/")]
        cv.download_cover(base + "/old.jpg", d)
        assert len(_Server.hits) == 2  # cached: the next scan does not download again
        for bad, why in (("/loop.jpg", "Too many redirects"), ("/tiny.jpg", "too small"), ("/gone.jpg", "HTTP 404")):
            with pytest.raises(RuntimeError, match=why):
                cv.download_cover(base + bad, d)
        assert sorted(os.listdir(d)) == [os.path.basename(path)]  # no temp or partial files
    finally:
        srv.shutdown()


def test_referer_matches_what_library_js_sent():
    assert cv._referer("https://Swebtoon-phinf.pstatic.net/a.jpg") == "https://www.webtoons.com/"
    assert cv._referer("https://IMG.Example.com:443/x/y.jpg?q=1") == "https://img.example.com/"
    assert cv._referer("http://h.example:8080/a") == "http://h.example:8080/"


def test_covers_with_raw_spaces_or_korean_names_download(tmp_path):
    """Ledgers hold the cover URL as scraped; Node's http.get escaped it, urllib refuses it."""
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Server)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    d = str(tmp_path / "thumbs")
    try:
        for url in (base + "/표 지.jpg", base + "/moved"):
            assert cv.download_cover(url, d) == cv.cache_path(d, url, "cover_")  # keyed by the stored URL
    finally:
        srv.shutdown()
    assert cv._request_url("https://x/a%20b/c.jpg?w=1&u=%2F#f") == "https://x/a%20b/c.jpg?w=1&u=%2F"
    assert cv._request_url("https://만화.example:8080/a") == f"https://{'만화'.encode('idna').decode()}.example:8080/a"


def test_a_prose_only_series_is_listed(tmp_path):
    """`--format none` saves prose as images/Chapter_<n>/<n>.txt and no image."""
    chapter = tmp_path / "Novel" / "images" / "Chapter_1"
    chapter.mkdir(parents=True)
    (chapter / "1.txt").write_text("prose", encoding="utf-8")
    entry, = scan_library(str(tmp_path), None, node_collate)
    assert (entry["chapterCount"], entry["imageCount"], entry["totalSize"], entry["coverImagePath"]) == (1, 0, 5, None)
