"""sites/weebcentral.py: a removed series is an error, not an empty chapter list.

WeebCentral redirects an unknown series to /404 (a malformed id to /400) with
HTTP 200. Parsed as a series it gives zero chapters, which the library update
check shows as "up to date". The heads below are trimmed from the live pages.
"""

from __future__ import annotations

import pytest

from sites.weebcentral import WeebCentralSiteHandler

URL = "https://weebcentral.com/series/01J76XY7E9FNDZ1DBBM6PBJPFK/One-Piece"


class _Response:
    status_code = 200

    def __init__(self, text):
        self.text = text


def _context(canonical, title, body=""):
    link = f'<link rel="canonical" href="{canonical}">' if canonical else ""
    html = f"<html><head><title>{title}</title>{link}</head><body>{body}</body></html>"
    return WeebCentralSiteHandler().fetch_comic_context(URL, None, lambda u, s: _Response(html))


@pytest.mark.parametrize("canonical", ["https://weebcentral.com/404", None])
def test_a_removed_series_raises(canonical):
    with pytest.raises(RuntimeError, match="removed"):
        _context(canonical, "404 | Weeb Central")


def test_a_malformed_id_raises():
    with pytest.raises(RuntimeError, match="400 error page"):
        _context("https://weebcentral.com/400", "400 | Weeb Central")


def test_a_series_whose_name_is_a_number_is_not_an_error():
    body = "<section x-data><section></section><section><h1>404</h1></section></section>"
    assert _context(URL, "404 | Weeb Central", body).title == "404"
