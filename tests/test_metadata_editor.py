"""metadata_editor.py: rewriting the metadata embedded in the user's own books.

It rebuilds an archive in place, so the rules here are about not losing
anything (pages, cover, permission bits, the book itself when a rewrite fails)
and about writing what a reader can parse.

The payload shape comes from UI-source/src/components/LibraryTab.jsx
MetadataEditorPanel, which sends Writers / Pencillers / Genres as JSON ARRAYS.
Cross-file: aio_core/ops.py core.metadata.* (the caller; its folder and lease
guards are in tests/test_aio_core_engine.py), atomic_io.py (the swap).
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile

import pytest

from PIL import Image

import metadata_editor
from metadata_editor import _as_text, read_metadata, update_metadata
from tests.test_cli_flag_parsing import _load_aio_dl_module

PAGE = b"page bytes"
COVER = b"cover bytes"


@pytest.fixture
def book(tmp_path):
    """One chapter CBZ with a page and no ComicInfo.xml, as a path string."""
    path = tmp_path / "Ch.001.cbz"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("0001.jpg", PAGE)
    return str(path)


@pytest.fixture
def cover(tmp_path):
    path = tmp_path / "picked" / "cover.png"
    path.parent.mkdir()
    path.write_bytes(COVER)
    return str(path)


def members(path):
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def comic_info(path):
    """The raw tree: element PRESENCE matters, which read_metadata hides."""
    return ET.fromstring(members(path)["ComicInfo.xml"])


def test_as_text_collapses_the_shapes_callers_send():
    assert _as_text(None) == ""
    assert _as_text("Solo") == "Solo"
    assert _as_text(["A", "B"]) == "A, B"
    assert _as_text(("A",)) == "A"
    # Blank members are dropped, not joined into ", , ".
    assert _as_text(["A", "", "  ", "B"]) == "A, B"
    # Stringified rather than rejected.
    assert _as_text(2020) == "2020"


def test_list_fields_round_trip(book):
    update_metadata(book, {"title": "T", "writers": ["A", "B"], "pencillers": [], "genres": ["x", "y"]})
    meta = read_metadata(book)
    assert (meta["title"], meta["writers"], meta["genres"]) == ("T", "A, B", "x, y")


def test_a_blank_value_removes_the_element(book):
    """Readers treat a present-but-empty tag as a real value."""
    update_metadata(book, {"publisher": "Shueisha"})
    assert comic_info(book).findtext("Publisher") == "Shueisha"
    update_metadata(book, {"publisher": ""})
    assert comic_info(book).find("Publisher") is None


def test_a_field_not_sent_is_kept_and_an_unknown_one_is_not_written(book):
    update_metadata(book, {"writers": "A", "publisher": "P"})
    update_metadata(book, {"publisher": "Q", "Manga": "YesAndRightToLeft"})
    root = comic_info(book)
    assert (root.findtext("Writer"), root.findtext("Publisher")) == ("A", "Q")
    assert root.find("Manga") is None


def test_title_also_writes_series(book):
    """Komikku and Mihon group by <Series>; writing only <Title> would rename
    the chapter and leave it grouped under the old name."""
    update_metadata(book, {"title": "Renamed"})
    root = comic_info(book)
    assert (root.findtext("Title"), root.findtext("Series")) == ("Renamed", "Renamed")


def test_pages_survive_a_rewrite(book):
    update_metadata(book, {"title": "T"})
    assert members(book)["0001.jpg"] == PAGE


def test_a_cover_is_embedded_kept_by_a_text_edit_and_replaced_by_a_new_one(book, cover, tmp_path):
    update_metadata(book, {}, cover)  # a cover-only edit is a real edit
    assert members(book)["0000_cover.png"] == COVER
    assert members(book)["0001.jpg"] == PAGE

    update_metadata(book, {"title": "Renamed"})
    assert members(book)["0000_cover.png"] == COVER

    other = tmp_path / "picked" / "other.jpg"
    other.write_bytes(b"second")
    update_metadata(book, {}, str(other))
    # Not both: two 0000_cover members would leave the old one as page 1.
    assert [n for n in members(book) if n.startswith("0000_cover")] == ["0000_cover.jpg"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits; Windows chmod only moves the read-only flag")
def test_a_rewrite_keeps_the_files_permissions(book):
    """os.replace carries the TEMP's mode, so atomic_io.commit has to restore the
    original's: other apps (Android) or users (a NAS) read the library folder."""
    os.chmod(book, 0o664)
    update_metadata(book, {"title": "T"})
    assert stat.S_IMODE(os.stat(book).st_mode) == 0o664


def test_a_rewrite_swaps_in_place_and_a_failed_one_changes_nothing(book, monkeypatch):
    """The temp lives beside the book (a rename cannot cross volumes), named so
    the library scan and Device Sync skip it."""
    folder = os.path.dirname(book)
    seen = []
    real_replace = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: (seen.append((a, b)), real_replace(a, b)))
    update_metadata(book, {"title": "T"})
    (temp, dest), = seen
    assert dest == book and os.path.dirname(temp) == folder
    assert os.path.basename(temp).startswith(".tmp_")

    before = sorted(os.listdir(folder))

    def busy(_a, _b):
        raise OSError("busy")

    monkeypatch.setattr(os, "replace", busy)
    with pytest.raises(OSError):
        update_metadata(book, {"title": "U"})
    assert sorted(os.listdir(folder)) == before
    assert comic_info(book).findtext("Title") == "T"


def test_the_cli_reads_the_edit_as_utf8_on_any_code_page(book):
    """metadata_cli.py gets UTF-8 JSON on stdin; a Western Windows code page garbled it into the book."""
    cli = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "metadata_cli.py")
    title = "Caf\u00e9 \u2013 \ud45c\uc9c0"
    r = subprocess.run([sys.executable, cli, "update", book], capture_output=True,
                       input=json.dumps({"title": title}, ensure_ascii=False).encode("utf-8"),
                       env={**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"})
    assert r.returncode == 0, r.stderr
    with zipfile.ZipFile(book) as z:
        assert ET.fromstring(z.read("ComicInfo.xml")).findtext("Title") == title


@pytest.fixture
def pdf(tmp_path):
    """Three story pages told apart by width, and no cover."""
    pytest.importorskip("pypdf")
    path = tmp_path / "Ch 1.pdf"
    pages = [Image.new("RGB", (w, 50), "white") for w in (100, 200, 300)]
    pages[0].save(path, "PDF", save_all=True, append_images=pages[1:], resolution=72.0)
    return str(path)


def _widths(path):
    from pypdf import PdfReader
    return [round(float(p.mediabox.width)) for p in PdfReader(path).pages]


def _picked(tmp_path, name, width):
    path = tmp_path / name
    Image.new("RGB", (width, 100), "red").save(path)  # saved at 100 dpi: width * 0.72 pt
    return str(path)


def test_a_pdf_cover_keeps_the_first_story_page_and_is_replaced_by_the_next_cover(pdf, tmp_path):
    update_metadata(pdf, {}, _picked(tmp_path, "one.png", 500))
    assert _widths(pdf) == [360, 100, 200, 300]
    update_metadata(pdf, {"title": "T"})  # a text edit keeps the cover and its mark
    update_metadata(pdf, {}, _picked(tmp_path, "two.png", 600))
    assert _widths(pdf) == [432, 100, 200, 300]
    assert read_metadata(pdf)["title"] == "T"


def test_a_pdf_cover_is_still_known_after_the_chapters_are_merged(pdf, tmp_path):
    update_metadata(pdf, {}, _picked(tmp_path, "one.png", 500))
    merged = str(tmp_path / "merged.pdf")
    _load_aio_dl_module().merge_pdf_files([pdf, pdf], merged, {"/Title": "M"})
    update_metadata(merged, {}, _picked(tmp_path, "two.png", 600))
    assert _widths(merged) == [432, 100, 200, 300, 360, 100, 200, 300]


def test_a_pdf_cover_edit_leaves_the_users_files_beside_the_picked_image_alone(pdf, tmp_path):
    cover = _picked(tmp_path, "one.png", 500)
    mine = tmp_path / "one.png.pdf"
    mine.write_bytes(b"mine")
    update_metadata(pdf, {}, cover)
    assert mine.read_bytes() == b"mine"


# What MetadataEditorPanel sends: every field on every save, the three list fields as arrays.
PDF_EDIT = {"title": "T\u00e9st \ud45c\uc9c0", "writers": ["A", "B"], "pencillers": ["C", "D"],
            "genres": ["Action", "Drama"], "publisher": "Shueisha", "synopsis": "Line one\nLine two"}
PDF_SHOWN = {"title": "T\u00e9st \ud45c\uc9c0", "writers": "A, B", "pencillers": "C, D",
             "genres": "Action, Drama", "publisher": "Shueisha", "synopsis": "Line one\nLine two"}
PDF_BLANK = {"title": "", "writers": [], "pencillers": [], "genres": [], "publisher": " ", "synopsis": ""}


def _info(path):
    from pypdf import PdfReader
    info = PdfReader(path).metadata or {}
    return {key: str(info[key]) for key in info}


def _set_info(path, entries, indirect=False):
    """Give the PDF info entries the way another program would."""
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import NameObject, TextStringObject
    writer = PdfWriter()
    for page in PdfReader(path).pages:
        writer.add_page(page)
    writer.add_metadata(entries)
    if indirect:
        for key, value in entries.items():
            writer._info[NameObject(key)] = writer._add_object(TextStringObject(value))
    with open(path, "wb") as f:
        writer.write(f)


def test_every_pdf_field_the_editor_offers_comes_back(pdf):
    update_metadata(pdf, PDF_EDIT)
    assert read_metadata(pdf) == PDF_SHOWN
    assert _info(pdf)["/Keywords"] == "Action, Drama"  # the entry other apps show
    assert _widths(pdf) == [100, 200, 300]
    # Reopened and saved unchanged: nothing doubles up.
    before = _info(pdf)
    update_metadata(pdf, read_metadata(pdf))
    assert _info(pdf) == before


def test_blanked_pdf_fields_are_removed_and_the_files_other_entries_kept(pdf):
    other = {"/Producer": "Scanner 3", "/CreationDate": "D:20200101000000Z", "/Custom": "mine"}
    _set_info(pdf, other)
    update_metadata(pdf, PDF_EDIT)
    assert other.items() <= _info(pdf).items()
    update_metadata(pdf, PDF_BLANK)
    assert _info(pdf) == other
    assert set(read_metadata(pdf).values()) == {""}


def test_a_pdf_field_not_sent_is_kept(pdf):
    update_metadata(pdf, PDF_EDIT)
    update_metadata(pdf, {"publisher": "Q"})
    assert read_metadata(pdf) == {**PDF_SHOWN, "publisher": "Q"}
    assert _info(pdf)["/Keywords"] == "Action, Drama"


@pytest.mark.parametrize("indirect", [False, True])
def test_a_pdfs_own_keywords_are_not_genres_and_survive_every_edit(pdf, indirect):
    _set_info(pdf, {"/Keywords": "scan; 300dpi", "/Author": "Z"}, indirect=indirect)
    meta = read_metadata(pdf)
    assert (meta["genres"], meta["writers"]) == ("", "Z")
    json.dumps(meta)  # metadata_cli.py prints it
    update_metadata(pdf, {"genres": []})
    assert _info(pdf)["/Keywords"] == "scan; 300dpi"
    update_metadata(pdf, {"genres": ["Action", "Drama"]})
    update_metadata(pdf, {"genres": ["Horror"]})
    assert read_metadata(pdf)["genres"] == "Horror"
    assert _info(pdf)["/Keywords"] == "scan; 300dpi, Horror"
    update_metadata(pdf, {"genres": []})
    assert read_metadata(pdf)["genres"] == ""
    assert _info(pdf)["/Keywords"] == "scan; 300dpi"


def test_the_author_the_downloader_writes_fills_the_writers_field(pdf, tmp_path):
    """The form always sends writers back, so one it could not show was erased by the next save."""
    merged = str(tmp_path / "Series.pdf")
    _load_aio_dl_module().merge_pdf_files([pdf], merged, {"/Title": "S", "/Author": "A, B"})
    meta = read_metadata(merged)
    assert (meta["title"], meta["writers"], meta["genres"]) == ("S", "A, B", "")


def test_a_pdf_edit_without_its_library_fails_instead_of_reporting_a_save(pdf, tmp_path, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(metadata_editor, "HAS_PYPDF", False)
        with pytest.raises(RuntimeError, match="pypdf"):
            update_metadata(pdf, {"title": "T"})
    monkeypatch.setattr(metadata_editor, "HAS_PIL", False)
    with pytest.raises(RuntimeError, match="Pillow"):
        update_metadata(pdf, {"title": "T"}, _picked(tmp_path, "one.png", 500))


# ── a download replaces the book while it is being edited ──

def _epub(path, chapters):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="EPUB/content.opf"/></rootfiles></container>')
        z.writestr("EPUB/content.opf", '<package xmlns="http://www.idpf.org/2007/opf"><metadata '
                   'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Old</dc:title></metadata></package>')
        for n in range(chapters):
            z.writestr(f"EPUB/ch{n}.xhtml", "<p/>")


def _cbz(path, chapters):
    with zipfile.ZipFile(path, "w") as z:
        for n in range(chapters):
            z.writestr(f"ch{n}.jpg", PAGE)


def _interrupt(monkeypatch, path, newer, times):
    """Copy `newer` over the book late in the edit, after the editor read it,
    the first `times` edits. In place, as atomic_io.commit does on Windows when
    the editor holds the book open."""
    real, left = metadata_editor.ET.tostring, [times]

    def tostring(*a, **k):
        if left[0]:
            left[0] -= 1
            shutil.copyfile(newer, path)
            os.utime(path, (left[0] + 1, left[0] + 1))  # seconds: every edit sees a new mtime
        return real(*a, **k)
    monkeypatch.setattr(metadata_editor.ET, "tostring", tostring)


@pytest.mark.parametrize("make, ext", [(_cbz, "cbz"), (_epub, "epub")])
def test_a_book_extended_during_an_edit_keeps_its_new_chapters(tmp_path, monkeypatch, make, ext):
    path, newer = str(tmp_path / f"S.{ext}"), str(tmp_path / f"newer.{ext}")
    make(path, 5)
    make(newer, 8)
    _interrupt(monkeypatch, path, newer, 1)
    update_metadata(path, {"title": "New"})
    assert sum(os.path.basename(n).startswith("ch") for n in members(path)) == 8
    assert read_metadata(path)["title"] == "New"


def test_a_book_that_never_stops_changing_is_left_to_its_writer(tmp_path, monkeypatch):
    path, newer = str(tmp_path / "S.cbz"), str(tmp_path / "newer.cbz")
    _cbz(path, 5)
    _cbz(newer, 8)
    _interrupt(monkeypatch, path, newer, 99)
    with pytest.raises(RuntimeError, match="keeps changing"):
        update_metadata(path, {"title": "New"})
    assert members(path) == members(newer)
    assert sorted(os.listdir(tmp_path)) == ["S.cbz", "newer.cbz"]  # no temp left
