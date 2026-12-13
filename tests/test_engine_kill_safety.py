"""A Stop (a process kill) never costs a good file or finished resume work.

Pins plan `sync-temp/plans/android-shared-ui.md` §17.6 (P5 S1): Stop is
a process kill on desktop (tree-kill) and on Android (the engine's own process),
so every writer a Stop can land inside goes through atomic_io.

How a kill is simulated: `atomic_io.commit` is replaced by one that raises a
BaseException (no `except Exception` in the engine can swallow it) at the worst
moment for the old code: the new bytes are complete in the temp, the rename has
not happened. An in-place writer had already truncated the destination by then.
tests/test_atomic_io.py kills a REAL child process mid-write; this file proves
each engine writer actually routes through that helper.

Offline: real zipfile/pypdf/Pillow round trips in tmp_path; no network.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import time
import zipfile

import pytest
from PIL import Image

import atomic_io

aio = importlib.import_module("aio-dl")

with open(aio.__file__, encoding="utf-8") as _fh:
    SRC = _fh.read()


class _Killed(BaseException):
    """Stands in for the process dying: not an Exception, so nothing catches it."""


@pytest.fixture
def die_before_swap(monkeypatch):
    def _commit(_tmp, _final):
        raise _Killed()
    monkeypatch.setattr(atomic_io, "commit", _commit)


def _jpeg(path, color=(200, 30, 30), size=(64, 96)):
    Image.new("RGB", size, color).save(path, "JPEG", quality=90)
    return str(path)


def _visible(folder):
    return sorted(n for n in os.listdir(folder) if not atomic_io.is_temp_name(n))


# --- run_params.json: a torn one made the next run rm_tree every finished chapter

def _params(tmp_path):
    p = tmp_path / "run_params.json"
    p.write_text(json.dumps({"gating_hash": "abc", "params": {"format": "cbz"}}, indent=4))
    return p


_CACHE = {"saved_at": 1.0, "alternatives": [{"site": "x", "url": "https://x/1"}]}


def test_mid_run_cache_rewrite_keeps_run_params_whole_when_killed(tmp_path, die_before_swap):
    p = _params(tmp_path)
    before = p.read_bytes()
    with pytest.raises(_Killed):
        aio._persist_multi_source_cache(str(p), _CACHE)
    assert p.read_bytes() == before
    # ...which is what keeps the next run from rm_tree-ing the tmp folder.
    assert json.loads(before)["gating_hash"] == "abc"


def test_mid_run_cache_rewrite_lands(tmp_path):
    p = _params(tmp_path)
    aio._persist_multi_source_cache(str(p), _CACHE)
    data = json.loads(p.read_text())
    assert data["gating_hash"] == "abc" and data["multi_source_cache"] == _CACHE
    assert _visible(tmp_path) == sorted(os.listdir(tmp_path))


def test_every_run_params_and_run_meta_write_is_atomic():
    # No in-place `open(..., "w")` may target either file anywhere in the engine.
    for name in ("params_path", "meta_path"):
        assert not re.search(rf'open\(\s*{name}\s*,\s*["\']w', SRC), name
    assert SRC.count("atomic_io.write_json(params_path") == 2
    assert "atomic_io.write_json(meta_path" in SRC


# --- final archives: a killed rebuild destroyed the previous good one ----------

def _good_archive(path):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("0000.jpg", b"GOOD")
    return path.read_bytes()


def _cbz_cache(tmp_path, n, pages=2):
    p = tmp_path / f"{n}.cbz"
    with zipfile.ZipFile(p, "w") as z:
        for i in range(pages):
            z.writestr(f"{i:04d}.jpg", b"page%d" % i)
    return {"type": "cbz_cache", "path": str(p), "chap": n}


def test_series_cbz_survives_a_kill_during_its_rebuild(tmp_path, die_before_swap):
    out = tmp_path / "lib" / "Series.cbz"
    out.parent.mkdir()
    good = _good_archive(out)
    with pytest.raises(_Killed):
        aio.build_cbz_from_content([_cbz_cache(tmp_path, 1)], str(out), "S",
                                   {"hid": "h"}, [], "en")
    assert out.read_bytes() == good


def test_series_cbz_rebuild_replaces_and_leaves_no_temp(tmp_path):
    out = tmp_path / "lib" / "Series.cbz"
    out.parent.mkdir()
    _good_archive(out)
    aio.build_cbz_from_content([_cbz_cache(tmp_path, 1), _cbz_cache(tmp_path, 2)],
                               str(out), "S", {"hid": "h"}, [], "en")
    with zipfile.ZipFile(out) as z:
        names = z.namelist()
    assert names == ["0000.jpg", "0001.jpg", "0002.jpg", "0003.jpg", "ComicInfo.xml"]
    assert _visible(out.parent) == sorted(os.listdir(out.parent))


def test_legacy_per_chapter_cbz_survives_a_kill(tmp_path, die_before_swap):
    out = tmp_path / "Ch.1.cbz"
    good = _good_archive(out)
    with pytest.raises(_Killed):
        aio.build_cbz([_jpeg(tmp_path / "1_0001.jpg")], str(out), "S", {"hid": "h"}, [], "en")
    assert out.read_bytes() == good


def _pdf(path, pages=1):
    from pypdf import PdfWriter
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=72, height=72)
    with open(path, "wb") as fh:
        w.write(fh)
    return str(path)


def test_series_pdf_survives_a_kill_during_its_merge(tmp_path, die_before_swap):
    out = tmp_path / "Series.pdf"
    out.write_bytes(b"%PDF-GOOD")
    with pytest.raises(_Killed):
        aio.merge_pdf_files([_pdf(tmp_path / "1.pdf"), _pdf(tmp_path / "2.pdf")], str(out), None)
    assert out.read_bytes() == b"%PDF-GOOD"


def test_series_pdf_merge_lands(tmp_path):
    from pypdf import PdfReader
    out = tmp_path / "Series.pdf"
    out.write_bytes(b"%PDF-GOOD")
    aio.merge_pdf_files([_pdf(tmp_path / "1.pdf", 2), _pdf(tmp_path / "2.pdf", 3)], str(out),
                        {"/Title": "S"})
    assert len(PdfReader(str(out)).pages) == 5
    assert _visible(tmp_path) == sorted(os.listdir(tmp_path))


def test_per_chapter_copies_are_atomic():
    # --keep-chapters copies of the cached per-chapter CBZ/PDF.
    assert not re.search(r"shutil\.copy2?\(\s*src_(cbz|pdf)\s*,\s*ch_out_path", SRC)
    assert SRC.count("atomic_io.copy_file(src_cbz, ch_out_path)") == 2
    assert SRC.count("atomic_io.copy_file(src_pdf, ch_out_path)") == 2


def test_txt_output_survives_a_kill(tmp_path, die_before_swap):
    out = tmp_path / "Series.txt"
    out.write_text("GOOD", encoding="utf-8")
    with pytest.raises(_Killed):
        aio.write_text_file(["para"], str(out), title="T")
    assert out.read_text(encoding="utf-8") == "GOOD"


def test_txt_output_lands(tmp_path):
    out = tmp_path / "Series.txt"
    aio.write_text_file(["  one ", "two"], str(out), title=" T ")
    with open(out, encoding="utf-8") as fh:
        assert fh.read() == "T\n\none\ntwo\n\n"


# --- EPUB: staging leftovers were packed into the next build ------------------

def _epub_items(tmp_path):
    return [{"type": "image", "path": _jpeg(tmp_path / f"1_000{i}.jpg")} for i in range(2)]


def test_epub_never_packs_a_dead_builds_leftovers(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    hid = "h1"
    old = time.time() - aio._EPUB_STAGING_STALE_S - 60
    # A killed build under the pre-fix fixed name, and one under the new shape.
    for name in (f"temp_epub_{hid}", f"temp_epub_{hid}_deadbeef"):
        junk = tmp_path / name / "EPUB" / "images"
        junk.mkdir(parents=True)
        (junk / "LEFTOVER.jpg").write_bytes(b"x")
        for d in (junk, tmp_path / name):
            os.utime(d, (old, old))
    # A live concurrent build of the same series: fresh, must survive.
    (tmp_path / f"temp_epub_{hid}_live").mkdir()
    out = tmp_path / "Series.epub"
    aio.build_epub(_epub_items(tmp_path), str(out), "S", "en", "vertical",
                   {"hid": hid}, [])
    with zipfile.ZipFile(out) as z:
        names = z.namelist()
    assert names[0] == "mimetype"
    assert not any("LEFTOVER" in n for n in names)
    assert sum(n.startswith("EPUB/images/") for n in names) == 2
    left = sorted(n for n in os.listdir(tmp_path) if n.startswith("temp_epub_"))
    assert left == [f"temp_epub_{hid}_live"]


def test_epub_survives_a_kill_during_its_zip(tmp_path, monkeypatch, die_before_swap):
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "Series.epub"
    good = _good_archive(out)
    with pytest.raises(_Killed):
        aio.build_epub(_epub_items(tmp_path), str(out), "S", "en", "vertical", {"hid": "h"}, [])
    assert out.read_bytes() == good


# --- in-place transcodes in a chapter dir --------------------------------------

def test_webp_recompress_killed_mid_swap_leaves_no_page_under_a_final_name(tmp_path, die_before_swap):
    src = _jpeg(tmp_path / "1_0001.jpg")
    with pytest.raises(_Killed):
        aio.recompress_chapter_images_to_webp([src], quality=80, method=0)
    # A resume's prefetch matcher takes the first `1_0001.*`: only the original may exist.
    assert _visible(tmp_path) == ["1_0001.jpg"]


def test_webp_recompress_lands(tmp_path):
    src = _jpeg(tmp_path / "1_0001.jpg")
    out = aio.recompress_chapter_images_to_webp([src], quality=80, method=0)
    assert [os.path.basename(p) for p in out] == ["1_0001.webp"]
    assert os.listdir(tmp_path) == ["1_0001.webp"]


@pytest.mark.parametrize("policy,ext", [("avif", ".avif"), ("jxl", ".jxl")])
def test_modernize_killed_mid_swap_leaves_no_page_under_a_final_name(tmp_path, die_before_swap, policy, ext):
    src = _jpeg(tmp_path / "1_0001.jpg", size=(256, 256))
    with pytest.raises(_Killed):
        aio.recompress_chapter_images_modern([src], policy=policy, gray_quality=1.0,
                                             color_quality=50, min_saving=1.0)
    assert _visible(tmp_path) == ["1_0001.jpg"]


def test_modernize_keeps_only_the_winner_and_no_temps(tmp_path):
    src = _jpeg(tmp_path / "1_0001.jpg", size=(256, 256))
    out = aio.recompress_chapter_images_modern([src], policy="jxl+avif", gray_quality=1.0,
                                               color_quality=50, min_saving=1.0)
    assert len(out) == 1 and os.path.splitext(out[0])[1] in (".jxl", ".avif", ".jpg")
    assert os.listdir(tmp_path) == [os.path.basename(out[0])]


# --- finished EPUB / "none" chapters -------------------------------------------

def _finished(tmp_path):
    tdir = tmp_path / "ch_1"
    (tdir / "processed").mkdir(parents=True)
    items = [{"type": "image", "path": _jpeg(tdir / "processed" / f"p_1_000{i}.jpg")} for i in (2, 1)]
    text = tdir / "processed" / "1_text_00.xhtml"
    text.write_text("<p/>", encoding="utf-8")
    items.append({"type": "xhtml", "path": str(text), "title": "T"})
    aio._save_chapter_content(str(tdir), "epub", str(tdir), items)
    return str(tdir), items


def test_a_finished_chapter_is_collected_as_it_was_made(tmp_path):
    tdir, items = _finished(tmp_path)
    assert aio._load_chapter_content(tdir, "epub", tdir) == items
    assert aio._recorded_text(tdir)


def test_a_finished_chapter_is_made_again_when_it_no_longer_fits(tmp_path):
    tdir, items = _finished(tmp_path)
    assert aio._load_chapter_content(tdir, "none", tdir) == []      # another format's
    with open(items[0]["path"], "ab") as fh:
        fh.write(b"x")
    assert aio._load_chapter_content(tdir, "epub", tdir) == []      # a file changed
    tdir, items = _finished(tmp_path / "b")
    os.remove(items[1]["path"])
    assert aio._load_chapter_content(tdir, "epub", tdir) == []      # a file gone
    with open(os.path.join(tdir, aio._CONTENT_RECORD), "w") as fh:
        fh.write('{"format": "epub"')
    assert aio._load_chapter_content(tdir, "epub", tdir) == []
    assert aio._load_chapter_content(str(tmp_path), "epub", str(tmp_path)) == []  # an older version's folder


# --- resume-state ordering -------------------------------------------------------

def test_an_adopted_prefetch_loses_its_marker_before_it_is_modified():
    i = SRC.index('log_verbose(f"  [Img Prefetch] Using prefetched downloads for Ch {n}")')
    assert "os.remove(prefetch_marker_path)" in SRC[i:i + 900]


def test_rm_tree_deletes_the_resume_markers_before_the_tree(tmp_path, monkeypatch):
    # Every rm_tree (end-of-run cleanup, mismatched params, chapter resets) must
    # never leave a marker vouching for a half-deleted folder: rmtree's order is
    # arbitrary on ext4/f2fs.
    run = tmp_path / "tmp_h"
    ch = run / "ch_1"
    ch.mkdir(parents=True)
    (run / "run_params.json").write_text("{}")
    (ch / ".processed_complete").write_text("")
    (ch / "1_0001.jpg").write_bytes(b"x")
    order = []
    real_remove, real_rmtree = os.remove, aio.shutil.rmtree
    def remove(p):
        real_remove(p)                      # raises for an absent marker: not recorded
        order.append(os.path.basename(p))

    monkeypatch.setattr(aio.os, "remove", remove)
    monkeypatch.setattr(aio.shutil, "rmtree", lambda p, **kw: (order.append("TREE"), real_rmtree(p, **kw)))
    aio.rm_tree(str(ch))
    assert order[0] == ".processed_complete" and order[-1] == "TREE"
    order.clear()
    aio.rm_tree(str(run))
    assert order[0] == "run_params.json" and order[-1] == "TREE"
    assert not run.exists()
    assert set(aio._RESUME_MARKERS) >= {"run_params.json", ".processed_complete",
                                        ".download_complete", ".download_prefetched"}


def test_pdf_caches_are_not_deleted_before_the_ledger_is_written():
    # The old loop removed processed/<n>.pdf right after the merge; a Stop
    # before the ledger write then resumed into "cached PDF missing" for every
    # chapter. The caches now go with the tmp folder, as CBZ's always did.
    assert not re.search(r'if item\.get\("type"\) == "pdf" and item\.get\("path"\):\s*\n\s*try:\s*\n\s*os\.remove\(item\["path"\]\)', SRC)


def test_library_sidecars_are_atomic():
    for pattern in (
        r'open\(\s*details_path\s*,\s*["\']w',            # details.json (3 writers)
        r'shutil\.copy2?\([^)]*cover',                     # cover.jpg / .cover.jpg
        r'open\(\s*missed_log_path\s*,\s*["\']w',
        r'shutil\.copy\(missed_log_path',
    ):
        assert not re.search(pattern, SRC), pattern
