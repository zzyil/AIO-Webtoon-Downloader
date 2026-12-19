"""aio-dl.py's two offline maintenance modes, run through its real main().

--refresh-library-metadata rewrites metadata across a library; --build-final-file
merges a series folder's per-chapter PDFs into one. Neither has a button in the
app: they are CLI features, and these are their only end-to-end tests. No
network: every refresh case stops before the AniList lookup.

Cross-file: aio-dl.py _refresh_library_metadata, build_final_pdf_from_chapter_folder,
_validate_build_final_cli.
"""

from __future__ import annotations

import importlib
import json
import sys

import pytest

pypdf = pytest.importorskip("pypdf")


@pytest.fixture
def engine(monkeypatch, capsys):
    """run(*argv) -> (exit code, stdout). sys.argv is swapped because main()
    and _validate_build_final_cli both read it."""
    mod = importlib.import_module("aio-dl")

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["aio-dl.py", *map(str, argv)])
        capsys.readouterr()
        try:
            code = mod.main()
        except SystemExit as exc:
            code = exc.code
        return code or 0, capsys.readouterr().out

    return run


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "manga"
    root.mkdir()
    return root


# --- --refresh-library-metadata --------------------------------------------


def test_refresh_on_an_empty_library_names_the_folder_it_swept(engine, library):
    code, out = engine("--refresh-library-metadata", "-o", library)
    assert code == 0
    assert f"No series with .aio_series.json found in {library}." in out


@pytest.mark.parametrize("argv,shown", [
    (["NoSuchSeries"], "nosuchseries"),
    (["--", "-dash first-"], "-dash first-"),
])
def test_refresh_filter_narrows_the_sweep(engine, library, argv, shown):
    """The positional is the same one a download URL uses. With a series present
    but filtered out, the mode returns before any lookup."""
    series = library / "Eleceed"
    series.mkdir()
    (series / ".aio_series.json").write_text(
        json.dumps({"title": "Eleceed", "url": "https://x/y"}), encoding="utf-8")
    code, out = engine("--refresh-library-metadata", "-o", library, *argv)
    assert code == 0
    assert f"matching ['{shown}']" in out


# --- --build-final-file ----------------------------------------------------


def chapter_pdf(path, pages):
    writer = pypdf.PdfWriter()
    for _ in range(pages):
        # The width marks the chapter, so a merged file shows its page order.
        writer.add_blank_page(width=100 + pages, height=72)
    with open(path, "wb") as handle:
        writer.write(handle)


def widths(path):
    return [int(p.mediabox.width) for p in pypdf.PdfReader(str(path)).pages]


def test_build_final_merges_in_chapter_order_and_is_repeatable(engine, library):
    """Chapter 10 sorts after 2, and the combined file from the first run is not
    an input of the second (the page count would double every time)."""
    series = library / "Some Series"
    series.mkdir()
    for number, pages in ((1, 1), (2, 2), (10, 3)):
        chapter_pdf(series / f"Some Series Ch {number}.pdf", pages)
    for _ in range(2):
        code, _out = engine("--build-final-file", "--", series)
        assert code == 0
        assert widths(series / "Some Series.pdf") == [101, 102, 102, 103, 103, 103]


def test_build_final_has_no_cbz_branch(engine, library):
    """It merges PDFs only. Nothing may offer it as the repair for a skipped
    CBZ rebuild while this holds."""
    series = library / "Some Series"
    series.mkdir()
    for number in (1, 2):
        (series / f"Some Series Ch {number:03d}.cbz").write_bytes(b"PK")
    _code, out = engine("--build-final-file", "--", series)
    assert "No per-chapter PDFs found" in out
    assert sorted(p.name for p in series.iterdir()) == ["Some Series Ch 001.cbz", "Some Series Ch 002.cbz"]
