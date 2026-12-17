"""MangaKatana: a response that is not the chapter page is told apart from a page
whose image script changed.

Only the first is a passing fault worth waiting out (aio-dl.py, grep
_PAGE_UNAVAILABLE_BACKOFFS; the waits are tested in test_chapter_retry_resume.py).
"""

from types import SimpleNamespace

import pytest

from sites.base import ChapterPageUnavailableError
from sites.mangakatana import MangaKatanaSiteHandler

URL = "https://mangakatana.com/manga/x.1/c5"


def _images(html, status=200):
    resp = SimpleNamespace(text=html, status_code=status, url=URL)
    return MangaKatanaSiteHandler().get_chapter_images({"url": URL}, None, lambda u, s: resp)


def test_a_chapter_page_gives_its_images():
    html = ("<script>var thzq=['https://i1/1.jpg','https://i1/2.jpg',];"
            "x.attr('data-src', thzq[i]);</script>")
    assert _images(html) == ["https://i1/1.jpg", "https://i1/2.jpg"]


@pytest.mark.parametrize("html", ["", "<title>Busy</title><script>var a=1</script><p>Try  later</p>"])
def test_a_response_without_the_image_script_is_unavailable(html):
    with pytest.raises(ChapterPageUnavailableError) as e:
        _images(html, 503)
    assert (e.value.host, e.value.pages_total) == ("mangakatana.com", 0)
    assert "HTTP 503" in str(e.value) and URL in str(e.value)
    if html:
        assert "'Busy'" in str(e.value) and "'Try later'" in str(e.value)


def test_an_unreadable_image_script_is_a_layout_change_not_an_outage():
    with pytest.raises(RuntimeError, match="parse image array"):
        _images("<script>x.attr('data-src', thzq[i]);</script>")
