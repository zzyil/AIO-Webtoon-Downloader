"""MangaReader: an empty page body fails the chapter. aio-dl.py leaves out an entry
without bytes and does not count it, so returning one saved a short chapter as
complete. Cross-file: sites/mangareader.py get_chapter_images."""

from types import SimpleNamespace

import pytest

from sites.mangareader import MangaReaderSiteHandler

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 300


def _pages(bodies):
    cards = "".join(f'<div class="iv-card" data-url="https://cdn/{i}.png"></div>'
                    for i in range(len(bodies)))

    def get(url, **_kw):
        if "/image/list/" in url:
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"html": cards})
        body = bodies[int(url.rsplit("/", 1)[1][:-4])]
        return SimpleNamespace(raise_for_status=lambda: None, content=body)

    reader = SimpleNamespace(text='<div id="wrapper" data-reading-id="7"></div>')
    return MangaReaderSiteHandler().get_chapter_images(
        {"chap": "1", "url": "https://mangareader.to/read/x"},
        SimpleNamespace(get=get), lambda url, scraper: reader)


def test_every_page_is_returned():
    assert [e["data"] for e in _pages([PNG, PNG])] == [PNG, PNG]


def test_an_empty_page_fails_the_chapter():
    with pytest.raises(RuntimeError, match="empty page 2"):
        _pages([PNG, b"", PNG])
