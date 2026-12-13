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
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile

import pytest

from metadata_editor import _as_text, read_metadata, update_metadata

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
