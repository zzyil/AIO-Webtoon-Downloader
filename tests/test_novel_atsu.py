"""novels/sources/atsu.py held to the contract of every novel source, and what is its own.
The answers are written by hand in the shape the API had on 2026-12-18. Its cleaning
rules are tested in tests/test_novel_clean.py.
"""
from __future__ import annotations

import io
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from PIL import Image

from novels import text as T
from novels.sources import BadBody, Gone, Net, SourceError
from novels.sources.atsu import AtsuNovels, to_blocks
from tests.novel_site_contract import Answer, NovelSiteContract

CHAPTER = {"paragraphs": ["One \U0001f600 two three", "[Level up]", "* * *"], "kinds": ["", "system"],
           "marks": [{"at": 0, "from": 7, "to": 10, "style": "i"}, {"at": 9, "from": 0}, {"at": "x"}],
           "images": [{"at": 1, "key": "/novels/a.avif", "alt": "A"}, {"at": 99, "key": "static/z.avif"}], "wordCount": 9}


def _row(sid, index, title, group="g1"):
    return {"id": sid, "scanlationMangaId": group, "index": index, "title": title, "number": 1.5, "pageCount": 0}


def _text(sid):
    return {"paragraphs": [f"The first line of {sid}.", "", f"The last line of {sid}."], "wordCount": 10}


class TestAtsu(NovelSiteContract):
    site = "atsumaru"
    links = {"https://atsu.moe/manga/aB-1": "aB-1", "http://www.atsu.moe/read/aB-1/b": "aB-1", "https://atsu.moe/manga/aB-1/?x=1": "aB-1"}
    foreign = ("https://atsu.moe/", "https://atsu.moe/search/aB-1")
    labels = ("Chapter 1", "Chapter 2", "Chapter 3")
    texts = {"b": ("The first line of b.", "The last line of b.", 10), "pic": ("One \U0001f600 two three", "* * *", 9)}
    failures = {"gone": Gone, "odd": BadBody, "down": SourceError}
    query = "a tale"
    hits = (("A Tale", 3, False), ("Other", 9, True))
    added = "Chapter 4"

    def is_text(self, url):
        return "novelChapter" in url

    def reply(self, url):
        ask, path = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}, urlsplit(url).path
        if url.startswith("https://cdn.atsu.moe/"):
            buf = io.BytesIO()
            Image.new("RGB", (60, 90), "teal").save(buf, "JPEG")
            return Answer(buf.getvalue(), kind="image/jpeg")
        if path == "/api/manga/page" and ask["id"] == "aB-1":
            return Answer({"mangaPage": {"id": "aB-1", "title": "A Tale", "medium": "Novel", "poster": {"image": "posters/x.jpg"},
                                         "status": "Ongoing", "scanlators": [{"id": "g1", "name": "One"}],
                                         "chapters": [{"pageCount": 0}]}})
        if path == "/api/manga/allChapters":
            rows = [_row("-c", 2, "Chapter 2"), _row("b", 1, ""), _row("pic", 3, " Chapter  3 "), _row("z", 1, "X", "g2")]
            return Answer({"chapters": rows + ([_row("d", 4, "Chapter 4")] if self.grown else [])})
        if path == "/api/read/novelChapter":
            sid = ask["chapterId"]
            return {"gone": Answer("Chapter not found", 404), "odd": Answer({}), "down": Answer("busy", 503),
                    "pic": Answer({"readNovelChapter": CHAPTER})}.get(sid) or Answer({"readNovelChapter": _text(sid)})
        if path.endswith("/documents/search"):
            docs = [{"id": "aB-1", "title": "A Tale", "chapterCount": 3}, {"id": "x", "title": "Empty", "chapterCount": 0},
                    {"id": "y", "title": "MTL - Other", "chapterCount": 9}] if ask["q"] == self.query else []
            return Answer({"hits": [{"document": {"medium": "Novel", **d}} for d in docs]})
        return Answer("not found", 404)


def test_atsu_text_marks_kinds_and_pictures():
    assert to_blocks(CHAPTER) == [
        ["p", "", "One \U0001f600 two three", [[6, 9, "i"]]],  # the site counts an emoji as two
        ["img", "https://cdn.atsu.moe/static/novels/a.avif", "A", ""],
        ["p", "system", "[Level up]", []], ["p", "", "* * *", []],
        ["img", "https://cdn.atsu.moe/static/z.avif", "", ""]]


def test_an_atsu_picture_at_an_odd_place_does_not_cost_the_chapter():
    out = to_blocks({"paragraphs": ["a"], "images": [{"at": "0", "key": "a"}, {"at": {"x": 1}, "key": "b"}, {"at": None, "key": "c"}]})
    assert [b[1][-1:] for b in out if b[0] == "img"] == ["a", "c", "b"]


@pytest.mark.parametrize("text,want", [
    ("*Source: Yen Press, Vol. 1*", "Source: Yen Press, Vol. 1"), ("a [Spanish](https://x.y/z_(b)) b", "a Spanish b"),
    ("What the F**k is *this* and F**k", "What the F**k is this and F**k"), ("**Bold** 2 * 3 * 4", "Bold 2 * 3 * 4")])
def test_a_synopsis_loses_its_markdown_only(text, want):
    from novels.sources.atsu import _plain
    assert _plain(text) == want


def test_atsu_says_how_long_a_chapter_should_be():
    page = AtsuNovels().text(SimpleNamespace(id="m"), {"sid": "c"}, _net({"read/novelChapter": (200, {"readNovelChapter": CHAPTER})}))
    assert page.stated == 9 == T.words(page.blocks)


def _net(answers):
    def request(url):
        path = url.split("/api/")[1].split("?")[0]
        status, payload = answers[path]
        return SimpleNamespace(status_code=status, text=str(payload), content=b"", json=lambda: payload)
    return Net(request)


def test_an_atsu_series_and_its_translations():
    def row(i, group, index, title):
        return {"id": i, "scanlationMangaId": group, "index": index, "title": title, "number": 1.5}
    listed = {"chapters": [row("B", "g1", 2, " Chapter\ufe0f  2 "), row("b", "g1", 1, ""), row("-c", "g2", 1, "X"), {"no": "id"}]}
    page = {"mangaPage": {"title": "A Tale (Volume)", "medium": "Novel", "synopsis": "**Bold** one", "poster": {"image": "posters/x.jpg"},
                          "authors": [{"name": "W", "type": "Author"}, {"name": "D", "type": "Artist"}],
                          "genres": [{"name": "Drama", "weight": "Unweighted"}, {"name": "Cook", "weight": "Incidental"}],
                          "scanlators": [{"id": "g1", "name": "One"}]}}
    net = _net({"manga/page": (200, page), "manga/allChapters": (200, listed)})
    src = AtsuNovels()
    s = src.series("https://atsu.moe/manga/aB-1", net)
    assert (s.id, s.form, s.authors, s.tags, s.description) == ("aB-1", "light_novel", ["W"], ["Drama"], "Bold one")
    assert s.cover == "https://cdn.atsu.moe/static/posters/x.jpg"
    assert [(e.id, e.name, e.count) for e in s.editions] == [("g1", "One", 2), ("g2", "g2", 1)]
    assert [(u["sid"], u["label"], u["volume"]) for u in src.units(s, "g1", net)] == [
        ("b", "Chapter 1", "Chapter 1"), ("B", "Chapter 2", "Chapter 2")]


@pytest.mark.parametrize("answer", [(404, "Chapter not found"), (200, {}), (200, []), (503, "busy")])
def test_an_atsu_answer_that_is_no_chapter_is_an_error_not_a_chapter(answer):
    s = SimpleNamespace(id="m")
    with pytest.raises(SourceError):
        AtsuNovels().text(s, {"sid": "c"}, _net({"read/novelChapter": answer}))
