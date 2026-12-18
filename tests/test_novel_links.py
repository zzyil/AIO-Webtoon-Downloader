"""Novels on sites the app supports for comics: kept out of comic search, and a
link to one ends the run with a plain reason instead of a failed chapter each.

atsu.moe lists both in one index under the same titles (`medium`); asurascans.com
keeps novels under /novels/. Cross-file: sites/base.py NovelNotSupportedError,
aio-dl.py main() (grep novel_unsupported), aio_core/progress.py FAILURE_TEXT.
"""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from aio_core.progress import FAILURE_TEXT, Reducer
from sites.asura import AsuraSiteHandler
from sites.atsumaru import AtsumaruSiteHandler
from sites.base import NovelNotSupportedError
from tests.test_volume_pipeline import _run, _VolSite, aio, env  # noqa: F401 - fixtures


def _json(payload):
    return SimpleNamespace(json=lambda: payload, raise_for_status=lambda: None, text="")


def _doc(slug, medium, title="Shadow Slave"):
    # `type` says Manga for novels too, so it must not be what decides.
    return {"document": {"id": slug, "medium": medium, "type": "Manga", "title": title, "englishTitle": title}}


def test_atsu_search_asks_for_comics_and_drops_a_novel_that_slips_through():
    asked = []

    def make_request(url, _scraper):
        asked.append(parse_qs(urlparse(url).query))
        return _json({"hits": [_doc("8kL3", "Novel"), _doc("ZYOP", "Comic"), _doc("old", None)]})
    hits = AtsumaruSiteHandler().search("shadow slave", None, make_request)
    assert [h.url.rsplit("/", 1)[1] for h in hits] == ["ZYOP", "old"]
    assert asked[0]["filter_by"] == ["medium:!=Novel"]


def test_an_atsu_novel_link_is_refused_and_a_comic_is_not():
    def scraper(medium):
        return SimpleNamespace(get=lambda *a, **k: _json({"mangaPage": {"title": "Shadow Slave", "medium": medium}}))
    with pytest.raises(NovelNotSupportedError, match="Shadow Slave is a novel"):
        AtsumaruSiteHandler().fetch_comic_context("https://atsu.moe/manga/8kL3", scraper("Novel"), None)
    assert AtsumaruSiteHandler().fetch_comic_context(
        "https://atsu.moe/manga/ZYOP", scraper("Comic"), None).title == "Shadow Slave"


@pytest.mark.parametrize("path", ["/novels/shadow-slave", "/novels/shadow-slave/chapter/1-abc"])
def test_an_asura_novel_link_is_refused_without_a_request(path):
    with pytest.raises(NovelNotSupportedError, match="Shadow Slave is a novel"):
        AsuraSiteHandler().fetch_comic_context("https://asurascans.com" + path, None, None)


def test_a_comic_whose_slug_is_novels_is_still_a_comic():
    with pytest.raises(RuntimeError, match="no series-detail data"):  # it went on to read the page
        AsuraSiteHandler().fetch_comic_context("https://asurascans.com/comics/novels", None,
                                               lambda *_a: SimpleNamespace(text="", encoding="utf-8"))


def test_a_novel_run_ends_with_its_reason(aio, env, monkeypatch):  # noqa: F811
    class Novel(_VolSite):
        def fetch_comic_context(self, url, scraper, make_request):
            raise NovelNotSupportedError("Shadow Slave")
    env["site"] = Novel()
    events = []
    monkeypatch.setattr(aio, "_emit", lambda kind, **f: events.append({"kind": kind, **f}))
    with pytest.raises(SystemExit) as exc:
        _run(aio, monkeypatch, env)
    assert "Shadow Slave is a novel" in str(exc.value.code)
    assert not env["root"].exists()
    (event,) = [e for e in events if e["kind"] == "error"]
    assert event["code"] == "novel_unsupported"
    assert Reducer().apply(event)["failureReason"] == FAILURE_TEXT["novel_unsupported"]
