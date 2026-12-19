"""--split writes real part files, end to end through main(), offline.

build_book_part is module-level in aio-dl.py; the name helpers it calls were
once locals of main(), so the first part raised NameError. --split only stays on
with --no-retry-missed-chapters (grep "split is disabled while" in aio-dl.py),
so every run here passes it. Pages are inline blobs (the fake site), so no
network is touched. The part-cutting rule itself (sites/book_buffer.py) is
covered by tests/test_rescue_pairing.py.
"""
from __future__ import annotations

import io
import os
import sys
import zipfile

import pytest
from PIL import Image

from sites.base import BaseSiteHandler, SiteComicContext
from tests.test_cli_flag_parsing import _load_aio_dl_module

URL = "https://splitfake.test/title/abc"
TITLE = "Split Saga"
PAGES = 2
SHADES = {"1": 40, "1.5": 80, "2": 120, "3": 160}
COVER_SHADE = 240


@pytest.fixture(scope="module")
def aio():
    return _load_aio_dl_module()


def _png(shade):
    buf = io.BytesIO()
    Image.new("RGB", (40, 60), (shade, shade, shade)).save(buf, "PNG")
    return buf.getvalue()


class _Site(BaseSiteHandler):
    name = "splitfake"

    def __init__(self):
        self.labels = list(SHADES)
        self.missing = set()
        self.fetched = []
        # No "title" in the comic dict: sites/omegascans.py does the same, and
        # only SiteComicContext.title is guaranteed.
        self.comic = {"cover": "https://splitfake.test/cover.jpg"}

    def configure_session(self, scraper, args):
        pass

    def fetch_comic_context(self, url, scraper, make_request):
        return SiteComicContext(comic=dict(self.comic), title=TITLE, identifier="abc")

    def extract_additional_metadata(self, context):
        return {}

    def get_chapters(self, context, scraper, language, make_request):
        return [{"hid": f"c{c}", "chap": c, "title": ""} for c in self.labels]

    def get_chapter_images(self, chapter, scraper, make_request):
        self.fetched.append(chapter["chap"])
        if chapter["chap"] in self.missing:
            return []
        data = _png(SHADES[chapter["chap"]])
        return [{"type": "binary_image", "data": data, "extension": ".png"}] * PAGES


@pytest.fixture
def run(aio, monkeypatch, tmp_path):
    site = _Site()
    monkeypatch.setattr(aio, "resolve_site_handler", lambda url, _site: site)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIO_COORD_ENABLED", "0")
    (tmp_path / "tmp").mkdir()

    def _cover(url, folder, name, scraper, cleanup=True):
        path = os.path.join(folder, name)
        with open(path, "wb") as f:
            f.write(_png(COVER_SHADE))
        return path

    monkeypatch.setattr(aio, "dl_image", _cover)

    def _run(*argv):
        monkeypatch.setattr(sys, "argv", [
            "aio-dl.py", URL, "--output-dir", str(tmp_path / "manga"),
            "--temp-dir", str(tmp_path / "tmp"), "--image-prefetch-depth", "0",
            "--no-retry-missed-chapters", *argv,
        ])
        aio.main()

    _run.site = site
    _run.folder = tmp_path / "manga" / TITLE
    return _run


def _books(folder, fmt):
    return sorted(n for n in os.listdir(folder) if n.endswith(f".{fmt}"))


def _cbz_shades(path):
    with zipfile.ZipFile(path) as z:
        return [Image.open(io.BytesIO(z.read(n))).convert("L").getpixel((5, 5))
                for n in sorted(z.namelist()) if n != "ComicInfo.xml"]


PARTS = ["Split Saga Ch 1-1~5", "Split Saga Ch 2-3"]


def _near(got, want):
    # Pages may be re-encoded as JPEG on the way, so compare within its error.
    return len(got) == len(want) and all(abs(a - b) <= 4 for a, b in zip(got, want))


def test_cbz_parts_hold_every_page_and_the_cover_opens_the_first(run):
    run("--format", "cbz", "--split", "2ch")
    assert _books(run.folder, "cbz") == [f"{p}.cbz" for p in PARTS]
    first = _cbz_shades(run.folder / f"{PARTS[0]}.cbz")
    second = _cbz_shades(run.folder / f"{PARTS[1]}.cbz")
    assert _near(first, [COVER_SHADE, 40, 40, 80, 80]), first
    assert _near(second, [120, 120, 160, 160]), second


def test_size_split_smaller_than_the_cover_writes_one_part_per_chapter(run):
    run("--format", "cbz", "--split", "1B")
    assert _books(run.folder, "cbz") == [
        "Split Saga Ch 1-1.cbz", "Split Saga Ch 1~5-1~5.cbz",
        "Split Saga Ch 2-2.cbz", "Split Saga Ch 3-3.cbz"]
    assert _near(_cbz_shades(run.folder / "Split Saga Ch 1-1.cbz"), [COVER_SHADE, 40, 40])


def test_epub_parts_have_their_own_contents(run):
    run("--format", "epub", "--split", "2ch")
    assert _books(run.folder, "epub") == [f"{p}.epub" for p in PARTS]
    with zipfile.ZipFile(run.folder / f"{PARTS[1]}.epub") as z:
        nav = z.read("EPUB/nav.xhtml").decode("utf-8")
        opf = z.read("EPUB/content.opf").decode("utf-8")
        assert any(n.startswith("EPUB/images/img_") for n in z.namelist())
    assert 'href="page_0.xhtml">Chapter 2<' in nav and ">Chapter 3<" in nav
    assert "Chapter 1" not in nav
    assert "<dc:title>Split Saga (Ch 2-3)</dc:title>" in opf


def test_pdf_parts_merge_their_chapters(run):
    from pypdf import PdfReader
    run("--format", "pdf", "--split", "2ch", "--keep-chapters")
    for part, chapters in zip(PARTS, (("1", "1~5"), ("2", "3"))):
        reader = PdfReader(run.folder / f"{part}.pdf")
        want = sum(len(PdfReader(run.folder / f"{TITLE} Ch {c}.pdf").pages) for c in chapters)
        assert len(reader.pages) == want > 0
        assert reader.metadata.title == f"{TITLE} ({part[len(TITLE) + 1:]})"


def test_pdf_parts_leave_the_chapter_caches_a_resume_collects(run):
    """A run stopped after a part must not download that part's chapters again."""
    run("--format", "pdf", "--split", "2ch", "--no-cleanup")
    assert run.site.fetched == list(SHADES)
    run.site.fetched.clear()
    run("--format", "pdf", "--split", "2ch", "--no-cleanup")
    assert run.site.fetched == []


def test_cover_with_no_chapter_writes_no_part_and_does_not_crash(run, capsys):
    """Every chapter missed: the CBZ cover is the book's only content, and there
    is no chapter to name a part after."""
    run.site.missing = set(SHADES)
    run("--format", "cbz", "--split", "2ch")
    assert _books(run.folder, "cbz") == []
    assert "no split part was written" in capsys.readouterr().out


def test_cover_survives_a_missed_first_chapter(run):
    run.site.missing = {"1"}
    run("--format", "cbz", "--split", "2ch")
    assert _books(run.folder, "cbz") == ["Split Saga Ch 1~5-2.cbz", "Split Saga Ch 3-3.cbz"]
    first = _cbz_shades(run.folder / "Split Saga Ch 1~5-2.cbz")
    assert _near(first, [COVER_SHADE, 80, 80, 120, 120]), first


def test_no_final_file_writes_no_parts(run):
    run("--format", "cbz", "--split", "2ch", "--keep-chapters", "--no-final-file")
    assert _books(run.folder, "cbz") == [
        f"{TITLE} Ch 1.cbz", f"{TITLE} Ch 1~5.cbz", f"{TITLE} Ch 2.cbz", f"{TITLE} Ch 3.cbz"]
