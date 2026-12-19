"""library_state.py: the payload behind `aio-dl.py --scan-library`, and the rule
that a scan never writes into the library.

The app's own grid uses aio_core/library/scan.py; this module serves the CLI,
--refresh-library-metadata, api.py and gui.py. Its identity and grouping rules are
in tests/test_series_folder_identity.py, its volume rules in
tests/test_volume_pipeline.py.
"""

from __future__ import annotations

import json
import zipfile

import pytest

import library_state as ls


@pytest.fixture
def series(tmp_path):
    folder = tmp_path / "manga" / "Halves"
    folder.mkdir(parents=True)
    (folder / ".aio_series.json").write_text(
        json.dumps({"title": "Halves", "url": "https://example.test/h"}), encoding="utf-8")
    return folder


def cbz(path, **files):
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name.replace("_", ".", 1), data)


def test_scan_payload_is_json_with_decimal_chapters(series):
    """Chapter numbers are Decimals inside the module; without to_jsonable the
    dump raises and --scan-library prints nothing."""
    for label in ("1", "1~5"):
        cbz(series / f"Halves Ch {label}.cbz")
    entry, = json.loads(json.dumps(ls.to_jsonable(ls.scan_library(str(series.parent)))))
    assert (entry["name"], entry["url"]) == ("Halves", "https://example.test/h")
    assert sorted(entry["chapter_numbers"], key=float) == ["1", "1.5"]
    assert (entry["latest_chapter"], entry["next_update"]) == ("1.5", "1.5-")


def test_a_scan_writes_nothing_into_the_series_folder(series):
    """Scans run concurrently, and other readers (Komikku, Mihon) watch the
    folder. Writing a cover out of a book needs the explicit write_cache=True."""
    cbz(series / "Halves Ch 1.cbz", **{"0001_png": b"page", "cover_jpg": b"cover"})
    before = sorted(p.name for p in series.iterdir())
    ls.scan_library(str(series.parent))
    assert ls.find_cover_path(str(series)) is None
    assert sorted(p.name for p in series.iterdir()) == before

    written = ls.find_cover_path(str(series), write_cache=True)
    with open(written, "rb") as handle:
        assert handle.read() == b"cover"  # a member named cover outranks page 1


def test_a_cover_file_in_the_folder_wins(series):
    cbz(series / "Halves Ch 1.cbz", **{"0001_png": b"page"})
    (series / "cover.jpg").write_bytes(b"komikku")
    assert ls.find_cover_path(str(series), write_cache=True) == str(series / "cover.jpg")
