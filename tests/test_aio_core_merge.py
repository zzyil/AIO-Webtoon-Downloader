"""aio_core/library/merge.py + chapters.py against the JS they port
(UI-source/electron/series-merge.js, library.js's chapter helpers). Those files
were deleted in P3; the oracle is their git 1d8e8b5 copies (tests/old_electron.py),
and a test that needs them skips in a clone without that commit.

Three layers:
  (a) every scenario of the retired tools/_test_series_merge.js (the JS's own
      offline suite), asserted against the Python port;
  (b) oracles: the ORIGINAL JS runs under node on the same disk state. Dry
      runs compare the result objects (keys and their order included); real
      runs happen on two identical copies of a fixture library and compare the
      resulting trees and parsed ledgers; mergeSeriesMetaObjects and the
      chapter helpers compare on shared inputs;
  (c) the deliberate departures (merge.py header): containment by realpath,
      no target aliasing, never overwriting, removal errors, injected busy /
      collate, ledger re-read at write time.
The freshest-member choice uses node's collator (library-host.js rankGroup),
which is what the desktop host answers host.collate with.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys

import pytest

from aio_core import jsval
from aio_core.library import chapters as ch
from aio_core.library import merge as mg
from aio_core.library.scan import normalize_series_url
from aio_core.rpc import wire_json
from tests import old_electron

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ELECTRON = os.path.join(REPO, "UI-source", "electron")
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="node not on PATH")
WIN = os.name == "nt"
j = os.path.join


# ── node ──

def node_json(script: str, *args, cwd: str = None) -> object:
    """Run `script` under node; by default from the folder holding the 1d8e8b5
    series-merge.js / library.js / series-ledger.js (skips without that commit)."""
    if cwd is None:
        if not old_electron.available():
            pytest.skip(f"needs git {old_electron.REV}")
        cwd = old_electron.old_electron_dir()
    out = subprocess.run([NODE, "-e", script, *map(str, args)], capture_output=True, text=True,
                         encoding="utf-8", check=True, cwd=cwd)
    return json.loads(out.stdout, object_pairs_hook=_pairs)


def _pairs(items):
    """Parsed JSON objects that remember key order (compared as lists)."""
    return _Ordered(items)


class _Ordered(dict):
    """A dict whose equality also requires the same key order."""

    def __init__(self, items):
        super().__init__(items)
        self.order = [k for k, _ in items]

    def __eq__(self, other):
        return isinstance(other, dict) and list(self.keys()) == list(other.keys()) and dict.__eq__(self, other)

    __hash__ = None


def ordered(obj):
    """A Python result as node would print it (JSON.stringify's values) with key order kept."""
    return json.loads(wire_json(obj), object_pairs_hook=_pairs)


def node_collate(groups: list) -> list:
    script = ("const {rankGroup}=require('./core/library-host.js');let s='';process.stdin.on('data',d=>s+=d);"
              "process.stdin.on('end',()=>{const g=JSON.parse(s);"
              "process.stdout.write(JSON.stringify(g.map(x=>rankGroup(x.options,x.strings))))})")
    out = subprocess.run([NODE, "-e", script], input=json.dumps(groups), capture_output=True, text=True,
                         encoding="utf-8", check=True, cwd=ELECTRON)
    return json.loads(out.stdout)


JS_MERGE = """
const {mergeSeriesFolders}=require('./series-merge.js');const a=JSON.parse(process.argv[1]);
mergeSeriesFolders({targetFolder:a.target,sourceFolders:a.sources,dryRun:a.dry,libraryRoot:a.root,
  runningDownloads:a.running||[]})
 .then(r=>process.stdout.write(JSON.stringify(r)),e=>process.stdout.write(JSON.stringify({__threw:String(e)})));"""


def js_merge(target, sources, root, dry=True, running=None):
    return node_json(JS_MERGE, json.dumps({"target": target, "sources": sources, "dry": dry, "root": root,
                                           "running": running or []}))


def busy_like_js(running):
    """The JS runningDownloads rule, as a busy callback (the ported JS tests use it)."""
    def busy(folders, metas):
        urls = {normalize_series_url(jsval.get(m, "url")) for m in metas} - {""}
        for job in running:
            u = normalize_series_url(job.get("url"))
            if not u or u in urls:
                return job.get("title") or job.get("url") or ""
        return None
    return busy


def py_merge(target, sources, root, dry=True, running=(), collate=node_collate):
    try:
        return mg.merge_series_folders(target, sources, dry_run=dry, library_root=root,
                                       busy=busy_like_js(list(running)), collate=collate)
    except Exception as e:  # noqa: BLE001 - compared with the JS rejecting
        return {"__threw": repr(e)}


# ── fixtures (tools/_test_series_merge.js mkSeries) ──

def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode("utf-8"))


def mk_series(root, name, chapters=(), meta=None, extra=None, image_chapters=(), no_meta=False):
    d = j(root, name)
    os.makedirs(d, exist_ok=True)
    for c in chapters:
        write(j(d, f"Ch.{str(c).zfill(3)}.cbz"), f"chapter {c}")
    for c in image_chapters:
        write(j(d, "images", f"Chapter_{c}", "0001.webp"), "page")
    for f, body in (extra or {}).items():
        write(j(d, f), body)
    if not no_meta:
        meta = meta or {}
        write(j(d, ".series_hid"), str(meta.get("hid") or "H"))
        full = {"url": "https://mangadex.org/title/544240b7", "hid": "544240b7", "site": "mangadex",
                "chapters_downloaded": [str(c) for c in chapters]}
        full.update(meta)
        write(j(d, ".aio_series.json"), json.dumps(full, indent=2))
    return d


def read_meta(d):
    with open(j(d, ".aio_series.json"), encoding="utf-8") as f:
        return json.load(f)


def ls(d):
    return sorted(os.listdir(d))


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


@pytest.fixture
def root(tmp_path):
    r = str(tmp_path / "lib")
    os.makedirs(r)
    return r


def junction(link, target):
    subprocess.run(["cmd", "/c", "mklink", "/J", link, target], check=True, capture_output=True)


# ═════ (a) tools/_test_series_merge.js, scenario by scenario ═════

def test_merges_a_rename_fork(root):
    target = mk_series(root, "Isekai de Slow Life o (Ganbou)", chapters=range(1, 60),
                       meta={"title": "Isekai de Slow Life o (Ganbou)", "last_downloaded_at": "2026-05-23T21:08:45Z"})
    fork = mk_series(root, "Isekai de Slow Life wo (Ganbou)", chapters=[60, 61, 62, 63, 64],
                     meta={"title": "Isekai de Slow Life wo (Ganbou)", "last_downloaded_at": "2026-08-20T00:18:41Z"},
                     extra={"cover.jpg": "COVER", "details.json": "{}"})
    res = py_merge(target, [fork], root, dry=False)
    assert res["ok"] is True, res
    assert res["chaptersBefore"] == 59 and res["chaptersAfter"] == 64
    assert res["removed"] == [fork] and not os.path.exists(fork)
    files = ls(target)
    for c in (1, 59, 60, 64):
        assert f"Ch.{str(c).zfill(3)}.cbz" in files
    assert "cover.jpg" in files and "details.json" in files
    meta = read_meta(target)
    assert len(meta["chapters_downloaded"]) == 64
    assert meta["hid"] == "544240b7"
    assert meta["title"] == "Isekai de Slow Life wo (Ganbou)"


def test_dry_run_touches_nothing(root):
    target = mk_series(root, "A", chapters=[1, 2])
    fork = mk_series(root, "A renamed", chapters=[3])
    before = (ls(target), ls(fork))
    res = py_merge(target, [fork], root, dry=True)
    assert res["ok"] is True and res["dryRun"] is True
    assert res["plans"][0]["moves"] == ["Ch.003.cbz"]
    assert res["plans"][0]["willRemoveSource"] is True
    assert res["chaptersAfter"] == 3
    assert (ls(target), ls(fork)) == before


def test_dry_run_is_the_default(root):
    target = mk_series(root, "A", chapters=[1])
    fork = mk_series(root, "A2", chapters=[2])
    res = mg.merge_series_folders(target, [fork], library_root=root, busy=lambda f, m: None, collate=node_collate)
    assert res["dryRun"] is True
    assert os.path.exists(j(fork, "Ch.002.cbz"))


def test_collision_keeps_the_source_copy(root):
    target = mk_series(root, "A", chapters=[1, 2])
    fork = mk_series(root, "A2", chapters=[2, 3])
    write(j(fork, "Ch.002.cbz"), "FORK COPY")
    res = py_merge(target, [fork], root, dry=False)
    assert res["ok"] is True
    assert res["plans"][0]["collisions"] == ["Ch.002.cbz"]
    assert read(j(target, "Ch.002.cbz")) == "chapter 2"
    assert os.path.exists(fork) and res["kept"] == [fork]
    assert os.path.exists(j(target, "Ch.003.cbz"))


def test_same_chapter_under_a_different_filename_collides(root):
    target = mk_series(root, "A", chapters=[])
    write(j(target, "Ch.060 - Learning Alchemy.cbz"), "TARGET")
    fork = mk_series(root, "A2", chapters=[60])
    res = py_merge(target, [fork], root, dry=False)
    assert res["plans"][0]["collisions"] == ["Ch.060.cbz"]
    assert res["plans"][0]["moves"] == []
    assert not os.path.exists(j(target, "Ch.060.cbz"))
    assert os.path.exists(fork)


def test_two_sources_with_the_same_chapter_only_first_moves(root):
    target = mk_series(root, "A", chapters=[1])
    fa = mk_series(root, "A2", chapters=[2])
    fb = mk_series(root, "A3", chapters=[2, 3])
    res = py_merge(target, [fa, fb], root, dry=True)
    assert res["plans"][0]["moves"] == ["Ch.002.cbz"]
    assert res["plans"][1]["collisions"] == ["Ch.002.cbz"]
    assert res["plans"][1]["moves"] == ["Ch.003.cbz"]


def test_combined_range_blocks_covered_chapters(root):
    target = mk_series(root, "A", chapters=[], meta={"chapters_downloaded": []})
    write(j(target, "A Ch 1-50.pdf"), "COMBINED")
    fork = mk_series(root, "A2", chapters=[])
    write(j(fork, "A Ch 25.pdf"), "single")
    write(j(fork, "A Ch 60.pdf"), "single")
    res = py_merge(target, [fork], root, dry=True)
    assert res["plans"][0]["collisions"] == ["A Ch 25.pdf"]
    assert res["plans"][0]["moves"] == ["A Ch 60.pdf"]


def test_image_dirs_collide_on_number(root):
    target = mk_series(root, "A", image_chapters=["5"], meta={"chapters_downloaded": ["5"]})
    fork = mk_series(root, "A2", image_chapters=["5.0", "6"], meta={"chapters_downloaded": ["5", "6"]})
    res = py_merge(target, [fork], root, dry=True)
    assert res["plans"][0]["collisions"] == ["images/Chapter_5.0"]
    assert res["plans"][0]["moves"] == ["images/Chapter_6"]


def test_unrecognized_file_keeps_the_source(root):
    target = mk_series(root, "A", chapters=[1])
    fork = mk_series(root, "A2", chapters=[2], extra={"notes.txt": "mine"})
    res = py_merge(target, [fork], root, dry=False)
    assert res["plans"][0]["leftovers"] == ["notes.txt"]
    assert res["plans"][0]["willRemoveSource"] is False
    assert os.path.exists(j(fork, "notes.txt"))
    assert os.path.exists(j(target, "Ch.002.cbz"))


def test_redundant_cover_dropped_not_moved(root):
    target = mk_series(root, "A", chapters=[1], extra={"cover.jpg": "TARGET COVER"})
    fork = mk_series(root, "A2", chapters=[2], extra={"cover.jpg": "FORK COVER"})
    res = py_merge(target, [fork], root, dry=False)
    assert res["plans"][0]["redundant"] == ["cover.jpg"]
    assert read(j(target, "cover.jpg")) == "TARGET COVER"
    assert not os.path.exists(fork)


def test_image_only_merge_one_dir_at_a_time(root):
    target = mk_series(root, "A", image_chapters=[1, 2], meta={"chapters_downloaded": ["1", "2"]})
    fork = mk_series(root, "A2", image_chapters=[2, 3], meta={"chapters_downloaded": ["2", "3"]})
    res = py_merge(target, [fork], root, dry=False)
    assert res["plans"][0]["moves"] == ["images/Chapter_3"]
    assert res["plans"][0]["collisions"] == ["images/Chapter_2"]
    assert os.path.exists(j(target, "images", "Chapter_3", "0001.webp"))
    assert os.path.exists(j(fork, "images", "Chapter_2"))


def test_refuses_outside_the_root(root, tmp_path):
    elsewhere = str(tmp_path / "elsewhere")
    target = mk_series(root, "A", chapters=[1])
    outside = mk_series(elsewhere, "B", chapters=[2])
    res = py_merge(target, [outside], root, dry=False)
    assert res["ok"] is False and res["error"] == "outside_library"
    assert os.path.exists(j(outside, "Ch.002.cbz"))


def test_refuses_a_nested_path(root):
    target = mk_series(root, "A", chapters=[1])
    res = py_merge(target, [j(root, "A", "images")], root, dry=True)
    assert res["error"] == "outside_library"


def test_refuses_unrelated_series(root):
    target = mk_series(root, "A", chapters=[1])
    other = mk_series(root, "B", chapters=[1], meta={"url": "https://mangadex.org/title/OTHER", "hid": "OTHER",
                                                     "site": "mangadex"})
    res = py_merge(target, [other], root, dry=False)
    assert res["ok"] is False and res["error"] == "identity_mismatch"
    assert os.path.exists(j(other, "Ch.001.cbz"))


def test_refuses_same_hid_from_different_sites(root):
    target = mk_series(root, "A", chapters=[1], meta={"hid": "gvHMj", "site": "atsumaru",
                                                      "url": "https://atsu.moe/manga/gvHMj"})
    other = mk_series(root, "B", chapters=[2], meta={"hid": "gvHMj", "site": "comix",
                                                     "url": "https://comix.to/title/gvHMj-x"})
    assert py_merge(target, [other], root)["error"] == "identity_mismatch"


def test_allows_shared_anilist_id(root):
    target = mk_series(root, "No More Love With the Girls", chapters=[1],
                       meta={"url": "https://mangakatana.com/manga/x.1", "hid": "x.1", "site": "mangakatana",
                             "anilist_id": 146858})
    other = mk_series(root, "Rom-Com", chapters=[2], meta={"url": "https://atsu.moe/manga/kVGsS", "hid": "kVGsS",
                                                           "site": "atsumaru", "anilist_id": 146858})
    res = py_merge(target, [other], root)
    assert res["ok"] is True, res
    assert res["plans"][0]["moves"] == ["Ch.002.cbz"]


def test_refuses_while_this_series_downloads(root):
    target = mk_series(root, "A", chapters=[1])
    fork = mk_series(root, "A2", chapters=[2])
    res = py_merge(target, [fork], root, dry=False,
                   running=[{"title": "A", "url": "https://www.mangadex.org/title/544240b7/"}])
    assert res == {"ok": False, "error": "download_running", "title": "A"}
    assert os.path.exists(j(fork, "Ch.002.cbz"))


def test_refuses_when_a_running_url_is_unknown(root):
    target = mk_series(root, "A", chapters=[1])
    fork = mk_series(root, "A2", chapters=[2])
    res = py_merge(target, [fork], root, dry=True, running=[{"title": "something", "url": ""}])
    assert res["error"] == "download_running"


def test_unrelated_download_does_not_block(root):
    target = mk_series(root, "A", chapters=[1])
    fork = mk_series(root, "A2", chapters=[2])
    res = py_merge(target, [fork], root, dry=False,
                   running=[{"title": "Other", "url": "https://mangadex.org/title/UNRELATED"}])
    assert res["ok"] is True and not os.path.exists(fork)


def test_refuses_missing_empty_and_target_as_source(root):
    target = mk_series(root, "A", chapters=[1])
    assert py_merge(target, [], root)["error"] == "no_sources"
    assert py_merge(None, [target], root)["error"] == "no_target"
    assert py_merge(target, [target], root)["error"] == "target_is_source"
    assert py_merge(target, [j(root, "nope")], root)["error"] == "missing_folder"
    assert py_merge(target, [target], None)["error"] == "no_library_root"


def test_meta_unions_and_takes_freshest_display():
    merged = mg.merge_series_meta_objects(
        {"url": "https://a/1", "hid": "H", "site": "mangadex", "title": "Old", "chapters_downloaded": ["1", "2"],
         "status": "Releasing", "last_downloaded_at": "2026-01-01T00:00:00Z", "total_available_at_download": 10},
        [{"url": "https://a/1", "hid": "H", "site": "mangadex", "title": "New", "chapters_downloaded": ["3"],
          "status": "Finished", "last_downloaded_at": "2026-08-20T00:00:00Z", "total_available_at_download": None,
          "anilist_id": 115455}], node_collate)
    assert merged["chapters_downloaded"] == ["1", "2", "3"]
    assert merged["hid"] == "H" and merged["title"] == "New" and merged["status"] == "Finished"
    assert merged["anilist_id"] == 115455
    assert merged["total_available_at_download"] == 10


def test_meta_normalizes_and_sorts_numerically():
    merged = mg.merge_series_meta_objects({"chapters_downloaded": ["4.0", "10", "2"]},
                                          [{"chapters_downloaded": [4, "5.50", "extra"]}])
    assert merged["chapters_downloaded"] == ["2", "4", "5.5", "10", "extra"]


def test_meta_skipped_and_ignored_disjoint_from_downloaded():
    merged = mg.merge_series_meta_objects(
        {"chapters_downloaded": ["1"], "chapters_skipped_fragments": ["1.1"], "chapters_ignored": ["2"]},
        [{"chapters_downloaded": ["1.1", "2"], "chapters_ignored": ["3"]}])
    assert merged["chapters_downloaded"] == ["1", "1.1", "2"]
    assert merged["chapters_skipped_fragments"] == []
    assert merged["chapters_ignored"] == ["3"]


def test_meta_emptied_ignored_drops_the_key():
    merged = mg.merge_series_meta_objects({"chapters_downloaded": ["1"], "chapters_ignored": ["1"]}, [{}])
    assert "chapters_ignored" not in merged


def test_meta_final_file_chapters_union_per_format():
    merged = mg.merge_series_meta_objects({"final_file_chapters": {"cbz": ["1", "2"]}},
                                          [{"final_file_chapters": {"cbz": ["3"], "pdf": ["1"]}}])
    assert merged["final_file_chapters"] == {"cbz": ["1", "2", "3"], "pdf": ["1"]}


def test_meta_all_unknown_totals_stay_null():
    assert mg.merge_series_meta_objects({"total_available_at_download": None}, [{}])[
        "total_available_at_download"] is None


def test_plan_marker_files_are_neither_moved_nor_leftovers(root):
    target = mk_series(root, "A", chapters=[1])
    fork = mk_series(root, "A2", chapters=[2])
    write(j(fork, ".mangafire_hid"), "544240b7")
    plan = mg.plan_folder_merge(target, fork)
    assert [m["name"] for m in plan["moves"]] == ["Ch.002.cbz"]
    assert plan["leftovers"] == [] and plan["canRemoveSource"] is True


# ═════ (b) oracles: the JS itself ═════

def rich_library(root):
    """Sources exercising every bucket and parser branch; returns (target, sources)."""
    target = mk_series(root, "Target", chapters=[1, 2], image_chapters=["7"],
                       meta={"title": "T", "last_downloaded_at": "2026-01-01T00:00:00Z",
                             "final_file_chapters": {"cbz": ["1", "2"]},
                             "volumes": {"schema": 1, "downloaded": ["1"], "format": "cbz"}},
                       extra={"Ch.005 - Old Title.cbz": "t5", "Target Ch 10-12.pdf": "range",
                              "cover.png": "TC"})
    s1 = mk_series(root, "Source One", chapters=[2, 3],
                   meta={"title": "S1", "last_downloaded_at": "2026-09-01T00:00:00Z",
                         "chapters_ignored": ["3", "40"], "total_available_at_download": 99,
                         "volumes": {"schema": 1, "downloaded": [2, "1.0"], "ignored": ["2", "9"],
                                     "language": "en", "last_downloaded_at": "2026-02-02"}},
                   extra={"Ch.005.cbz": "dup by number", "Vol.01 Ch.006.cbz": "v6", "Ch.007a - x.CBZ": "7a",
                          "Source One Ch 5~5.pdf": "5.5", "Source One Ch 11.epub": "in range",
                          "Source One Ch 20-22.pdf": "r", "Source One Ch 1~5-2.pdf": "r2",
                          "cover.png": "SC", "COVER.JPG": "sj", "details.json": "{}", "download_params.json": "{}",
                          "notes.txt": "keep", ".DS_Store": "", ".mangafire_hid": "x",
                          "images/Chapter_7.0/1.jpg": "a", "images/ch_8/1.jpg": "b", "images/Chapter_x/1.jpg": "c",
                          "images/readme.txt": "r", "images/Volume_3/1.jpg": "v", "sub/deep.cbz": "d"})
    s2 = mk_series(root, "Source Two", chapters=[3, 4],
                   meta={"title": "S2", "last_downloaded_at": "2026-09-01T00:00:00Z"},
                   extra={"Ch.008.cbz": "8 again", "Two Ch 6.pdf": "6 again", "cover.webp": "w",
                          "images/Chapter_8/1.jpg": "8"})
    s3 = mk_series(root, "Source Three", chapters=[30], meta={"last_downloaded_at": "2025-12-31"},
                   extra={"cover.jpeg": "c3"})  # NOT cover.jpg: see test_two_sources_with_one_singleton
    if WIN:  # a junction inside a source is a leftover (never moved, never followed)
        elsewhere = j(os.path.dirname(root), "junction-target")
        write(j(elsewhere, "Ch.099.cbz"), "far")
        junction(j(s1, "linked"), elsewhere)
        junction(j(s1, "images", "Chapter_50"), elsewhere)
    return target, [s1, s2, s3]


def test_dry_run_equals_series_merge_js(root):
    target, sources = rich_library(root)
    js = js_merge(target, sources, root, dry=True)
    py = py_merge(target, sources, root, dry=True)
    assert "__threw" not in js, js
    assert list(py.keys()) == list(js.keys())
    assert ordered(py) == js
    assert js["plans"][0]["leftovers"]  # the fixture really exercised the buckets
    assert js["plans"][1]["collisions"] and js["plans"][0]["redundant"]


DRY_CASES = {
    "refusal_identity": lambda r: (mk_series(r, "A", [1]),
                                   [mk_series(r, "B", [2], meta={"hid": "Z", "url": "https://x/z"})]),
    "refusal_missing": lambda r: (mk_series(r, "A", [1]), [j(r, "nope")]),
    "refusal_nested": lambda r: (mk_series(r, "A", [1], image_chapters=[1]), [j(r, "A", "images")]),
    "refusal_root_itself": lambda r: (mk_series(r, "A", [1]), [r]),
    "refusal_no_sources": lambda r: (mk_series(r, "A", [1]), ["", "   ", 5, None]),
    "refusal_target_is_source": lambda r: (mk_series(r, "A", [1]), [j(r, "A"), j(r, "A") + ("\\" if WIN else "/")]),
    "string_source_and_dedupe": lambda r: (mk_series(r, "A", [1]), [mk_series(r, "B", [2]),
                                                                    j(r, "B"), j(r, "x", "..", "B")]),
    "source_is_a_file": lambda r: (mk_series(r, "A", [1]), [(write(j(r, "file.cbz"), "x"), j(r, "file.cbz"))[1]]),
    "no_target_meta": lambda r: (mk_series(r, "A", [1], no_meta=True), [mk_series(r, "B", [2])]),
    "array_ledger": lambda r: (mk_series(r, "A", [1]),
                               [(mk_series(r, "B", [2]), write(j(r, "B", ".aio_series.json"), "[1,2]"), j(r, "B"))[2]]),
    "bom_ledger": lambda r: (mk_series(r, "A", [1]),
                             [(mk_series(r, "B", [2]),
                               write(j(r, "B", ".aio_series.json"), b'\xef\xbb\xbf{"url":"https://mangadex.org/title/544240b7"}'),
                               j(r, "B"))[2]]),
    # A string field iterates by character and its .length is chaptersBefore.
    "string_chapters": lambda r: (mk_series(r, "A", [1], meta={"chapters_downloaded": "1,2,10"}),
                                  [mk_series(r, "B", [2])]),
    "number_chapters_throws": lambda r: (mk_series(r, "A", [1]),
                                         [mk_series(r, "B", [2], meta={"chapters_downloaded": 7})]),
    "object_chapters_throws": lambda r: (mk_series(r, "A", [1], meta={"chapters_downloaded": {"a": 1}}),
                                         [mk_series(r, "B", [2])]),
    "url_identity": lambda r: (mk_series(r, "A", [1], meta={"site": "", "hid": "", "url": "HTTPS://WWW.X.com/s/"}),
                               [mk_series(r, "B", [2], meta={"site": "", "hid": "", "url": "https://x.com/s"})]),
}


@pytest.mark.parametrize("case", sorted(DRY_CASES))
def test_dry_run_cases_equal_series_merge_js(root, case):
    target, sources = DRY_CASES[case](root)
    js = js_merge(target, sources, root, dry=True)
    py = py_merge(target, sources, root, dry=True)
    if "__threw" in js:
        assert "__threw" in py, (js, py)
        return
    assert list(py.keys()) == list(js.keys())
    assert ordered(py) == js


def snapshot(base):
    """Relative tree: dirs, file bytes, and parsed ledgers (bytes differ by design)."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(base):
        rel = os.path.relpath(dirpath, base)
        out[rel] = "<dir>"
        for f in filenames:
            p = j(dirpath, f)
            if f == ".aio_series.json":
                try:
                    out[j(rel, f)] = ("ledger", json.loads(read(p)))
                except ValueError:
                    out[j(rel, f)] = ("raw", open(p, "rb").read())
            else:
                out[j(rel, f)] = open(p, "rb").read()
    return out


def relative(obj, base):
    if isinstance(obj, str):
        return obj.replace(base, "<ROOT>")
    if isinstance(obj, list):
        return [relative(x, base) for x in obj]
    if isinstance(obj, dict):
        return {k: relative(v, base) for k, v in obj.items()}
    return obj


REAL_CASES = {
    "rich": rich_library,
    "rename_fork": lambda r: (mk_series(r, "A", range(1, 6), meta={"title": "a", "last_downloaded_at": "2026-05-23"},
                                        extra={"cover.jpg": "x"}),
                              [mk_series(r, "B", [5, 6, 7], meta={"title": "b", "last_downloaded_at": "2026-08-20"},
                                         extra={"cover.jpg": "y", "details.json": "{}"})]),
    "image_only": lambda r: (mk_series(r, "A", image_chapters=[1, 2], meta={"chapters_downloaded": ["1", "2"]}),
                             [mk_series(r, "B", image_chapters=[2, 3], meta={"chapters_downloaded": ["2", "3"]}),
                              mk_series(r, "C", image_chapters=["3.0", 4], meta={"chapters_downloaded": ["3", "4"]})]),
    # Identity by anilist_id only; equal freshest stamps (first member wins);
    # the target ledger carries keys merge never touches.
    "anilist_three_way": lambda r: (
        mk_series(r, "A", [1, 2], meta={"site": "s1", "hid": "h1", "url": "", "anilist_id": 7, "x_custom": [1],
                                        "last_downloaded_at": "2026-03-03", "title": "a", "format": "cbz",
                                        "chapters_skipped_fragments": ["2.1"]}),
        [mk_series(r, "B", [3], meta={"site": "s2", "hid": "h2", "url": "", "anilist_id": 7,
                                      "last_downloaded_at": "2026-03-03", "title": "b", "genres": ["g"]}),
         mk_series(r, "C", [3, 4], meta={"site": "s3", "hid": "h3", "url": "", "anilist_id": 7,
                                         "total_available_at_download": 12}, extra={"x.txt": "keep"})]),
}


@pytest.mark.parametrize("case", sorted(REAL_CASES))
def test_real_run_equals_series_merge_js(tmp_path, case):
    roots = {}
    for side in ("js", "py"):
        r = str(tmp_path / side / "lib")
        os.makedirs(r)
        roots[side] = (r, REAL_CASES[case](r))
    jr, (jt, js_sources) = roots["js"]
    pr, (pt, py_sources) = roots["py"]
    assert snapshot(jr) == snapshot(pr)
    js = js_merge(jt, js_sources, jr, dry=False)
    py = py_merge(pt, py_sources, pr, dry=False)
    assert "__threw" not in js and "__threw" not in py, (js, py)
    assert list(py.keys()) == list(js.keys())
    assert relative(ordered(py), pr) == relative(js, jr)
    assert snapshot(pr) == snapshot(jr)


META_CASES = [
    ({"chapters_downloaded": ["1"], "volumes": {"schema": 2, "downloaded": [], "x": 1}},
     [{"volumes": {"downloaded": ["3", 1], "format": "epub", "total_available_at_download": 4,
                   "last_downloaded_at": "b"}},
      {"volumes": {"downloaded": [], "ignored": [1, "5"], "format": None, "language": "ko",
                   "total_available_at_download": 9, "last_downloaded_at": "a"}}]),
    ({"10": "index key", "b": 1, "2": "x", "final_file_chapters": {"pdf": ["1"], "3": ["2"], "1": []}},
     [{"final_file_chapters": {"cbz": ["1.0"], "1": ["7"]}}]),
    ({"last_downloaded_at": "2026-01-01", "title": "same stamp first"},
     [{"last_downloaded_at": "2026-01-01", "title": "same stamp second"}]),
    ({"last_downloaded_at": "a-10", "title": "t"},
     [{"last_downloaded_at": "a-9", "title": "s1"}, {"last_downloaded_at": "A-9", "title": "s2", "cover": None},
      {"last_downloaded_at": 5, "title": "n"}]),
    (None, [None, {"chapters_downloaded": ["x", "1e3", "0x10", "-0", " 3 "], "total_available_at_download": -0.0},
            {"chapters_ignored": "12", "total_available_at_download": 7.5}]),
    ([1, 2], [{"chapters_downloaded": ["1"]}]),
    ({"chapters_downloaded": ["1"], "chapters_ignored": ["2"]}, [{"chapters_ignored": ["1", "2", "3"]}]),
]


@pytest.mark.parametrize("i", range(len(META_CASES)))
def test_merge_meta_objects_equal_series_merge_js(i):
    target, sources = META_CASES[i]
    script = ("const {mergeSeriesMetaObjects}=require('./series-merge.js');const a=JSON.parse(process.argv[1]);"
              "process.stdout.write(JSON.stringify(mergeSeriesMetaObjects(a.t,a.s)))")
    want = node_json(script, json.dumps({"t": target, "s": sources}))
    got = mg.merge_series_meta_objects(target, sources, node_collate)
    assert ordered(got) == want


CHAPTER_NAMES = [
    "Ch.005 - x.cbz", "Vol.01 Ch.006.cbz", "Vol.x1  Ch.006.5.cbz", "ch.007A.pdf", "Ch.007.5b - t.epub",
    "Ch.abc.cbz", "Ch.0.cbz", "Title Ch 1-50.pdf", "Title Ch 1~5-10~5.pdf", "Title Ch 5~5.pdf", "Title Ch 5~5~5.pdf",
    "Title Ch 005.pdf", "Title Ch 5 extra.pdf", "Title Ch -3.pdf", "Title Ch 1.5.cbz", "Title Ch .5.cbz",
    "Title Ch ١٢.pdf", "Title Ch ٣ - ٤.pdf", "Title Ch 1٣-4.pdf", "Title Ch 3-٤.pdf", "Title Ch 3 - 4.pdf", "Title Ch 3\u3000-\u30004.pdf",
    "Title Ch 2-1.pdf", "Title.pdf", "Title Ch .pdf", "A Ch 1 Ch 2.cbz", "Ch.005", "noext", ".hidden",
    "Title Ch 9.pdf\n", "Ch.010\n.cbz", "Title Ch 1e3.pdf", "Title Ch Infinity.pdf", "Ch.99999999999999999999.cbz",
    "Title Ch 10000000000000000000000-10000000000000000000001.pdf", "Ch.٥.cbz", "Vol.1\tCh.4.cbz",
]
SITE_CHAPTERS = ["1", "2.5", "10", "51", "x", 3, "1e1", " 4", "7.0"]
DIR_NAMES = ["Chapter_5", "Chapter_5.0", "chapter_-1", "CH_2.50", "ch_3abc", "Chapter_", "Chapter_x", "Volume_3",
             "Chapter_٣", "Chapter_1.", "xChapter_1", "Chapter_007"]


def test_chapter_helpers_equal_library_js(tmp_path):
    folder = str(tmp_path / "S")
    for d in DIR_NAMES:
        os.makedirs(j(folder, "images", d))
    write(j(folder, "images", "Chapter_9"), "a FILE named like a chapter")
    if WIN:
        junction(j(folder, "images", "Chapter_77"), str(tmp_path))
    script = """
const L=require('./library.js');const a=JSON.parse(process.argv[1]);
const x=(names)=>{const r=L.extractChaptersFromFiles(names.map(name=>({name})));return {chapters:[...r.chapters],ranges:r.ranges}};
process.stdout.write(JSON.stringify({
  each: a.names.map(n=>x([n])), all: x(a.names),
  device: [...L.getChaptersOnDevice(a.names.map(name=>({name})), a.site)],
  deviceNoSite: [...L.getChaptersOnDevice(a.names.map(name=>({name})), null)],
  tokens: a.dirs.map(L.imageChapterToken),
  images: [...L.getImageChaptersOnDevice(a.folder)], missing: [...L.getImageChaptersOnDevice(a.folder+'x')],
  komikku: a.names.map(n=>{const m=n.match(L.KOMIKKU_CH_RE);return m?m[1]:null}),
}))"""
    want = node_json(script, json.dumps({"names": CHAPTER_NAMES, "site": SITE_CHAPTERS, "dirs": DIR_NAMES,
                                         "folder": folder}))

    def x(names):
        r = ch.extract_chapters_from_files([{"name": n} for n in names])
        return {"chapters": list(r["chapters"]), "ranges": r["ranges"]}

    got = {
        "each": [x([n]) for n in CHAPTER_NAMES], "all": x(CHAPTER_NAMES),
        "device": list(ch.get_chapters_on_device([{"name": n} for n in CHAPTER_NAMES], SITE_CHAPTERS)),
        "deviceNoSite": list(ch.get_chapters_on_device([{"name": n} for n in CHAPTER_NAMES], None)),
        "tokens": [ch.image_chapter_token(d) for d in DIR_NAMES],
        "images": list(ch.get_image_chapters_on_device(folder)),
        "missing": list(ch.get_image_chapters_on_device(folder + "x")),
        "komikku": [(lambda m: m.group(1) if m else None)(ch.KOMIKKU_CH_RE.match(n)) for n in CHAPTER_NAMES],
    }
    assert ordered(got) == want


def test_chapter_numbers_for_file_equal_series_merge_js():
    """The private range expansion (chapterNumbersForFile) through its only
    observable: which of two files collides. Checked directly on names whose
    expansion matters, against the JS function body run on the same names."""
    names = ["A Ch 1-3.pdf", "A Ch 1~5-3~5.pdf", "A Ch 3-1.pdf", "A Ch 1-5002.pdf", "A Ch 1-5001.pdf", "Ch.004.cbz",
             "A Ch 2.5-2.7.pdf"]
    if not old_electron.available():
        pytest.skip(f"needs git {old_electron.REV}")
    src = open(j(old_electron.old_electron_dir(), "series-merge.js"), encoding="utf-8").read()
    start = src.index("function chapterNumbersForFile")
    body = src[start:src.index("\n}\n", start) + 3]
    script = ("const {extractChaptersFromFiles}=require('./library.js');" + body +
              "process.stdout.write(JSON.stringify(JSON.parse(process.argv[1]).map(n=>[...chapterNumbersForFile(n)])))")
    want = node_json(script, json.dumps(names))
    assert [list(mg.chapter_numbers_for_file(n)) for n in names] == want


def test_resolve_equals_node_path_resolve():
    paths = ["C:\\a\\b\\", "C:/a/./b/../c. ", "C:\\a\\b. ", "\\\\srv\\share\\", "\\\\srv\\share\\x\\", "C:\\",
             "rel\\x", "..\\y", "\\rooted"] if WIN else ["/a/b/", "/a/./b/../c", "rel/x", "../y", "//a", "///a"]
    want = node_json("const p=require('path');process.stdout.write(JSON.stringify("
                     "JSON.parse(process.argv[1]).map(x=>p.resolve(x))))", json.dumps(paths), cwd=ELECTRON)
    old = os.getcwd()
    os.chdir(ELECTRON)  # node ran with this cwd
    try:
        assert [mg._resolve(p) for p in paths] == want
    finally:
        os.chdir(old)


# ═════ (c) the departures ═════

@pytest.mark.skipif(not WIN, reason="junctions are Windows reparse points")
def test_junction_source_is_outside_the_library(root, tmp_path):
    target = mk_series(root, "A", chapters=[1])
    real = mk_series(str(tmp_path / "far"), "B", chapters=[2])
    junction(j(root, "B"), real)
    res = py_merge(target, [j(root, "B")], root, dry=False)
    assert res["error"] == "outside_library"
    assert os.path.exists(j(real, "Ch.002.cbz"))


@pytest.mark.skipif(not WIN, reason="junctions are Windows reparse points")
def test_junction_to_a_sibling_series_is_outside_the_library(root):
    """Its realpath IS a direct child of the root, so only the link check stops
    it: merging through the alias would move (and remove) the sibling's files."""
    target = mk_series(root, "A", chapters=[1])
    sibling = mk_series(root, "C", chapters=[2])
    junction(j(root, "B"), sibling)
    res = py_merge(target, [j(root, "B")], root, dry=False)
    assert res == {"ok": False, "error": "outside_library", "folder": j(root, "B")}
    assert os.path.exists(j(sibling, "Ch.002.cbz"))
    assert py_merge(j(root, "B"), [sibling], root)["error"] == "outside_library"  # as the target too


@pytest.mark.skipif(not WIN, reason="needs a case-insensitive filesystem")
def test_case_variant_of_the_target_is_target_is_source(root):
    target = mk_series(root, "Series", chapters=[1], extra={"cover.jpg": "c"})
    res = py_merge(target, [j(root, "SERIES")], root, dry=False)
    assert res["error"] == "target_is_source"
    assert os.path.exists(j(target, "Ch.001.cbz")) and os.path.exists(j(target, ".aio_series.json"))


def test_case_variant_of_the_root_is_inside(root):
    if not WIN:
        pytest.skip("case-insensitive paths only on Windows")
    target = mk_series(root, "A", chapters=[1])
    fork = mk_series(root, "B", chapters=[2])
    res = py_merge(target, [fork], root.upper(), dry=True)
    assert res["ok"] is True  # the JS string check refused this (documented departure 1)


def test_move_entry_never_overwrites(tmp_path):
    a, b = str(tmp_path / "a.cbz"), str(tmp_path / "b.cbz")
    write(a, "SOURCE")
    write(b, "DEST")
    with pytest.raises(FileExistsError):
        mg.move_entry(a, b)
    assert read(b) == "DEST" and read(a) == "SOURCE"
    da, db = str(tmp_path / "da"), str(tmp_path / "db")
    write(j(da, "1.jpg"), "s")
    write(j(db, "1.jpg"), "d")
    with pytest.raises(FileExistsError):
        mg.move_entry(da, db)
    assert read(j(db, "1.jpg")) == "d" and read(j(da, "1.jpg")) == "s"
    mg.move_entry(da, str(tmp_path / "new" / "dc"))
    assert read(str(tmp_path / "new" / "dc" / "1.jpg")) == "s" and not os.path.exists(da)


def test_cross_device_fallback_copies_exclusively(tmp_path, monkeypatch):
    import errno
    real_rename = mg._rename_no_replace

    def exdev(src, dst):
        raise OSError(errno.EXDEV, "cross-device")
    monkeypatch.setattr(mg, "_rename_no_replace", exdev)
    src = str(tmp_path / "src")
    write(j(src, "1.jpg"), "one")
    write(j(src, "sub", "2.jpg"), "two")
    mg.move_entry(src, str(tmp_path / "dst"))
    assert read(str(tmp_path / "dst" / "sub" / "2.jpg")) == "two" and not os.path.exists(src)
    write(j(src, "1.jpg"), "new")
    write(str(tmp_path / "dst2" / "1.jpg"), "old")
    with pytest.raises(FileExistsError):
        mg.move_entry(j(src, "1.jpg"), str(tmp_path / "dst2" / "1.jpg"))
    assert read(str(tmp_path / "dst2" / "1.jpg")) == "old" and os.path.exists(j(src, "1.jpg"))
    assert real_rename is not exdev


def test_a_file_appearing_after_the_plan_is_not_overwritten(root, monkeypatch):
    target = mk_series(root, "A", chapters=[1])
    fork = mk_series(root, "A2", chapters=[2])
    real_plan = mg.plan_folder_merge

    def plan_then_race(t, s, claims=None):
        p = real_plan(t, s, claims)
        write(j(target, "Ch.002.cbz"), "ARRIVED")  # e.g. a download landed meanwhile
        return p
    monkeypatch.setattr(mg, "plan_folder_merge", plan_then_race)
    with pytest.raises(FileExistsError):
        mg.merge_series_folders(target, [fork], dry_run=False, library_root=root, busy=lambda f, m: None,
                                collate=node_collate)
    assert read(j(target, "Ch.002.cbz")) == "ARRIVED"
    assert os.path.exists(j(fork, "Ch.002.cbz")) and os.path.exists(fork)


def test_two_sources_with_one_singleton(tmp_path):
    """Two sources each holding cover.jpg: the JS planned BOTH moves and its
    second rename replaced the first copy (shown below). The port claims
    destinations across sources (merge.py departure 10): the second cover is
    redundant, the merge completes, B's cover stays, and C (whose only extra
    was the redundant cover) is still removed."""
    sides = {}
    for side in ("js", "py"):
        r = str(tmp_path / side)
        os.makedirs(r)
        sides[side] = (r, mk_series(r, "A", [1]), [mk_series(r, "B", [2], extra={"cover.jpg": "B"}),
                                                    mk_series(r, "C", [3], extra={"cover.jpg": "C"})])
    r, t, s = sides["js"]
    js = js_merge(t, s, r, dry=False)
    assert js["ok"] is True and js["moved"].count("cover.jpg") == 2
    assert read(j(t, "cover.jpg")) == "C"  # B's moved copy was replaced
    r, t, s = sides["py"]
    plan = py_merge(t, s, r, dry=True)["plans"][1]
    assert plan["moves"] == ["Ch.003.cbz"] and plan["redundant"] == ["cover.jpg"] and plan["willRemoveSource"]
    res = py_merge(t, s, r, dry=False)
    assert res["ok"] and res["removed"] == s and res["moved"].count("cover.jpg") == 1
    assert read(j(t, "cover.jpg")) == "B"


def test_two_sources_with_one_unnumbered_archive_name(tmp_path):
    """Same idea for an archive with no chapter number: the second source's
    copy is a collision (kept in its folder), never a second move."""
    r = str(tmp_path / "lib")
    os.makedirs(r)
    t = mk_series(r, "A", [1])
    s = [mk_series(r, "B", [2], extra={"Extras.cbz": "B"}), mk_series(r, "C", [3], extra={"Extras.cbz": "C"})]
    res = py_merge(t, s, r, dry=False)
    assert res["plans"][1]["collisions"] == ["Extras.cbz"] and res["kept"] == [s[1]]
    assert read(j(t, "Extras.cbz")) == "B" and read(j(s[1], "Extras.cbz")) == "C"


def test_read_only_files_do_not_stop_removal(root):
    target = mk_series(root, "A", chapters=[1])
    fork = mk_series(root, "A2", chapters=[2])
    os.chmod(j(fork, ".series_hid"), stat.S_IREAD)
    res = py_merge(target, [fork], root, dry=False)
    assert res["removed"] == [fork] and not os.path.exists(fork) and "removeErrors" not in res


def test_removal_failure_is_reported_not_raised(root, monkeypatch):
    target = mk_series(root, "A", chapters=[1])
    fork = mk_series(root, "A2", chapters=[2])
    fork2 = mk_series(root, "A3", chapters=[3])

    def refuse(path, **kw):
        if path == fork:
            raise PermissionError(13, "in use", path)
        return real(path, **kw)
    real = shutil.rmtree
    monkeypatch.setattr(mg.shutil, "rmtree", refuse)
    res = py_merge(target, [fork, fork2], root, dry=False)
    assert res["ok"] is True
    assert res["kept"] == [fork] and res["removed"] == [fork2]
    assert res["removeErrors"][0]["folder"] == fork and "in use" in res["removeErrors"][0]["error"]
    assert list(res)[-1] == "removeErrors"
    assert os.path.exists(j(target, "Ch.002.cbz"))


def test_busy_gets_every_folder_and_meta_and_refuses_dry_runs(root):
    target = mk_series(root, "A", chapters=[1])
    fork = mk_series(root, "A2", chapters=[2])
    seen = []

    def busy(folders, metas):
        seen.append((folders, [m["chapters_downloaded"] for m in metas]))
        return "Live one"
    res = mg.merge_series_folders(target, [fork], dry_run=True, library_root=root, busy=busy, collate=node_collate)
    assert res == {"ok": False, "error": "download_running", "title": "Live one"}
    assert seen == [([target, fork], [["1"], ["2"]])]
    assert mg.merge_series_folders(target, [fork], library_root=root, busy=lambda f, m: "",
                                   collate=node_collate)["error"] == "download_running"


def test_collate_decides_the_freshest_member():
    t = {"last_downloaded_at": "2026-01-01", "title": "old"}
    s = [{"last_downloaded_at": "2026-02-01", "title": "new"}]
    assert mg.merge_series_meta_objects(t, s, node_collate)["title"] == "new"
    reverse = lambda groups: [[-r for r in node_collate(groups)[0]]]  # noqa: E731
    assert mg.merge_series_meta_objects(t, s, reverse)["title"] == "old"
    with pytest.raises(RuntimeError, match="collator"):
        mg.merge_series_meta_objects(t, s)
    calls = []
    mg.merge_series_meta_objects(t, [dict(t, title="x")], lambda g: calls.append(g))
    assert calls == []  # equal stamps need no host call


def test_ledger_write_keeps_a_write_that_landed_after_the_plan(root, monkeypatch):
    target = mk_series(root, "A", chapters=[1], meta={"chapters_ignored": ["9"]})
    fork = mk_series(root, "A2", chapters=[2])
    real_move = mg.move_entry

    def move_and_record(frm, to):
        real_move(frm, to)
        meta = read_meta(target)
        meta["chapters_downloaded"].append("5")  # another writer finished chapter 5
        write(j(target, ".aio_series.json"), json.dumps(meta))
    monkeypatch.setattr(mg, "move_entry", move_and_record)
    res = py_merge(target, [fork], root, dry=False)
    assert res["ok"] is True
    meta = read_meta(target)
    assert meta["chapters_downloaded"] == ["1", "2", "5"] and meta["chapters_ignored"] == ["9"]


def test_huge_range_does_not_hang():
    assert list(mg.chapter_numbers_for_file("A Ch 10000000000000000000000-10000000000000000000001.pdf")) == ["1e+22"]


def test_ledger_values_are_what_json_stringify_writes(root):
    target = mk_series(root, "A", chapters=[1])
    write(j(target, ".aio_series.json"), json.dumps({"site": "mangadex", "hid": "544240b7",
                                                      "chapters_downloaded": ["1"]})[:-1] +
          ', "total_available_at_download": 1e400}')
    fork = mk_series(root, "A2", chapters=[2])
    assert py_merge(target, [fork], root, dry=False)["ok"] is True
    raw = read(j(target, ".aio_series.json"))
    assert "Infinity" not in raw and read_meta(target)["total_available_at_download"] is None
    assert read_meta(target)["chapters_downloaded"] == ["1", "2"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
