"""MangaFire native volumes: listing and page fetch, with the reader faked.

Pins the parser against the v2 shapes seen live on 2026-12-03 (header of
sites/mangafire.py): /titles/{hid}/volumes is paginated like the chapter list
and filtered by `language` on the server (we pass it, and keep a defensive
filter); `has_volumes: false` must cost no request; volume pages come from
/volumes/{id}, never /chapters/{id} (separate id spaces), nested under
`data.pages.items`. The browser worker behind sites/mangafire_vrf.py:_call is
faked, so the real api_get_many contract runs. The server itself is only
checked by the live run, not here.
"""
from __future__ import annotations

import pytest

from sites import mangafire_vrf
from sites.base import SiteComicContext
from sites.mangafire import MangaFireSiteHandler

# Page 1 / page 2 of /titles/dkw/volumes?language=en. The "fr" row stands for
# a server that stopped filtering; the defensive filter must drop it.
VOLUME_PAGES = {
    1: [
        {"id": "v901", "number": 2, "name": "Buggy the Clown", "language": "en", "chapter_count": 9},
        {"id": "v900", "number": 1, "name": "Romance Dawn", "language": "en", "chapter_count": 8},
        {"id": "v950", "number": 1, "name": "Romance Dawn (FR)", "language": "fr", "chapter_count": 8},
    ],
    2: [
        {"id": "v902", "number": 3.5, "name": None, "language": "EN", "chapter_count": 1},
        {"id": "v903", "number": None, "name": "broken", "language": "en"},
    ],
}


@pytest.fixture
def mf(monkeypatch):
    h = MangaFireSiteHandler()
    calls = []

    def fake_worker(fn_name, specs, gap_s, _timeout_s=None):
        out = []
        for path, pairs in specs:
            q = dict(pairs)
            calls.append((path, q))
            if path.endswith("/volumes"):
                n = int(q["page"])
                meta = {"page": n, "has_more": n < 2}
                if q.get("with_total") == 1:
                    meta["last_page"] = 2
                out.append({"status": 200, "data": {"data": VOLUME_PAGES[n], "meta": meta}})
            elif path.startswith("/volumes/"):
                out.append({"status": 200, "data": {"data": {"pages": {"items": [
                    {"url": "https://cdn/v/1.jpg"}, {"url": ""}, {"nourl": 1},
                    {"url": "https://cdn/v/2.jpg"},
                ]}}}})
            else:
                raise AssertionError(f"unexpected API path {path}")
        return out

    monkeypatch.setattr(mangafire_vrf, "_call", fake_worker)
    h.calls = calls
    return h


def _ctx(has_volumes=True):
    return SiteComicContext(
        comic={"slug": "one-piece", "_has_volumes": has_volumes}, title="One Piece", identifier="dkw"
    )


def test_volumes_are_paginated_filtered_and_sorted(mf):
    vols = mf.get_volumes(_ctx(), None, "en", None)
    assert [v["chap"] for v in vols] == ["1", "2", "3.5"]
    assert [v["hid"] for v in vols] == ["v900", "v901", "v902"]
    assert vols[0]["title"] == "Romance Dawn"
    assert vols[2]["title"] == "Volume 3.5"
    assert vols[0]["chapter_count"] == 8
    assert vols[0]["url"] == "https://mangafire.to/title/dkw-one-piece/volume/v900"
    assert [(p, q["page"]) for p, q in mf.calls] == [("/titles/dkw/volumes", 1), ("/titles/dkw/volumes", 2)]


def test_language_is_sent_to_the_server(mf):
    mf.get_volumes(_ctx(), None, "EN", None)
    assert all(q["language"] == "en" for _p, q in mf.calls)


def test_has_volumes_false_costs_no_request(mf):
    assert mf.get_volumes(_ctx(has_volumes=False), None, "en", None) == []
    assert mf.calls == []
    assert mf.has_volumes(_ctx(has_volumes=False)) is False


def test_unknown_has_volumes_still_asks(mf):
    assert mf.get_volumes(_ctx(has_volumes=None), None, "en", None)
    assert mf.calls[0][0] == "/titles/dkw/volumes"


def test_volume_pages_come_from_the_volume_endpoint(mf):
    vol = mf.list_volumes(_ctx(), None, "en", None)[0]
    assert mf.get_item_images(vol, None, None) == ["https://cdn/v/1.jpg", "https://cdn/v/2.jpg"]
    assert mf.calls[-1][0] == "/volumes/v900"


def test_mangafire_reports_volume_support():
    assert MangaFireSiteHandler.supports_volumes()


def test_volume_reader_url_resolves_to_the_series_hid():
    h = MangaFireSiteHandler()
    assert h._extract_hid("https://mangafire.to/title/dkw-one-piece/volume/900") == "dkw"
    assert h._extract_hid("https://mangafire.to/title/zx3-psyren/chapter/nxnxx0y") == "zx3"
