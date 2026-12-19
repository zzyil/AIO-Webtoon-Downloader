"""novels/sources/novelbuddy.py held to the contract of every novel source, and what is
its own. tests/fixtures/novels/novelbuddy/ holds answers of the API of 2026-12-19, cut to
a few rows: ids, numbers, tags, white space and the marks of other sites are real, all
words of stories, titles and synopses are filler, and word_count is that of the filler.
"""
from __future__ import annotations

import io
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from PIL import Image

from novels import clean, markup
from novels.sources import LIGHT, UNKNOWN, BadBody, Empty, Gone, SourceError
from novels.sources.novelbuddy import NovelBuddy, _whole_volumes
from tests.novel_site_contract import Answer, NovelSiteContract

FIXTURES = Path(__file__).parent / "fixtures" / "novels" / "novelbuddy"


def answer(name):
    return json.loads((FIXTURES / f"{name}.json").read_text("utf-8"))


CHAPTERS = {a["data"]["chapter"]["id"]: a for a in (answer(f.stem) for f in sorted(FIXTURES.glob("chapter_*.json")))}
LISTED = answer("chapters_same_number_twice")["data"]["chapters"]
ELITE = "98v0NMDd"


def chapter(sid, content=None, count=None, **more):
    content = content or f"<p>The first line of {sid}.</p><p>The last line of {sid}.</p>"
    return {"success": True, "data": {"content_type": "novel", **more, "chapter": {
        "id": sid, "content": content, "word_count": len(re.sub("<.*?>", " ", content).split()) if count is None else count}}}


class TestNovelBuddy(NovelSiteContract):
    site = "novelbuddy"
    links = {
        f"https://novelbuddy.me/titles/{ELITE}-classroom-of-the-elite": ELITE, f"https://novelbuddy.me/titles/{ELITE}": ELITE,
        f"https://www.novelbuddy.com/titles/{ELITE}-classroom-of-the-elite/24wWXBWD-vol-0-chapter-0-prologue?x=1": ELITE,
        "https://novelfull.me/classroom-of-the-elite": ELITE, "http://novelbuddy.com/classroom-of-the-elite/chapter-1": ELITE}
    foreign = ("https://novelbuddy.me/", "https://novelbuddy.me/titles", "https://novelbuddy.me/titles/-x", "https://novelbuddy.me/popular",
               "https://novelbuddy.me/no-such-novel", "https://novelbuddy.me/titles/98v0nmdd-classroom-of-the-elite",
               "https://novelbuddy.me/a/b/c")
    labels = tuple(c["name"] for c in reversed(LISTED))
    texts = {
        "8AXekll2": ("Chapter 1: The", "Fields until morning came with bread tea and small talk the lamp on the.", 71),
        "YlV6eAq2": ("Chapter 10: Burned Low While (3)", "Came with bread tea and small talk the lamp on the table burned low.", 80),
        "YO1p6952": ("Grey Cat Slept Near The Old", "Low while a grey cat slept near the old window and rain fell over.", 120),
        "5DyJL02O": ("Burned Low While I A Grey Cat Slept Near The Old? Window Part",
                     "Slept near the old window and rain fell over quiet fields until.", 167),  # two <hr>, three stars each
        "DM9pmgpD": ('"Grey, I Cat Slept Near a The Old!"', "Lamp on the table burned low while a grey cat slept near the old.", 118),
        "DMABwzJD": ("The lamp on the table burned low while a grey cat slept near the.", "\u201cRain fell over quiet fields.\u201d", 179),
        "YXQkL06D": ("1432 Bonus Chapter: The Table (2)", "Thank you for reading on ReadNovelFull.com", 64),
        "DoQRzRN8": ("Volume 13 Chapter 14 - The", "\u201cOn\u201d \u0192\U0001d45f\U0001d41e\U0001d5f2\U0001d604\U0001d65a\U0001d68b\U0001d45b\uff4f"
                     "\U0001d66b\U0001d486\U0001d48d.\U0001d484\U0001d630\U0001d4c2", 83),
        "81Nneb9Y": ("The \U0001d62eost uptodat\U0001d452 novels are pub\U0001d661ished on \U0001d627\U0001d45f\U0001d452\U0001d452\U0001d638\U0001d452"
                     "\U0001d623\U0001d45b\U0001d45c\U0001d4cb\U0001d452\U0001d459.\U0001d4b8\U0001d45c\U0001d62e",
                     "\u261e We are moving novelbuddy.com to Libread.org, Please visit libread.org for more chapters! \u261c", 85),
        "DV97ZBmY": ("Chapter 1: Chapter 1: Prologue", "< Chapter 1 > Fin.\U0001d65b\U0001d667\U0001d65a\U0001d486\U0001d638\U0001d68e\U0001d657"
                     "\U0001d48fo\u03bd\U0001d65a\U0001d62d.\U0001d41c\U0001d490m", 69)}
    failures = {"gone": Gone, "other": Gone, "odd": BadBody, "comic": BadBody, "hollow": BadBody, "blank": Empty, "unsaid": BadBody, "down": SourceError}
    query = "overlord"
    hits = (("Overlord (Light Novel)", 173, False), ("overlord the summoner of miracles", 108, True), ("Crimson Overlord", 446, False),
            ("Overlord (LN)", 137, False))
    added = "Vol 18 Chapter 1"

    def is_text(self, url):
        return "/chapters/" in url

    def reply(self, url):
        u = urlsplit(url)
        parts = unquote(u.path).split("/")[1:]
        if u.hostname == "rs.novelbuddy.me":
            buf = io.BytesIO()
            Image.new("RGB", (60, 90), "teal").save(buf, "JPEG")
            return Answer(buf.getvalue(), kind="image/jpeg")
        if u.hostname == "novelbuddy.me":  # only old links ask for a page, and it has the answer in its head
            at = {"classroom-of-the-elite": f"titles/{ELITE}-classroom-of-the-elite", "popular": "popular"}.get(parts[0])
            return Answer(f'<html><head><link rel="canonical" href="https://novelbuddy.me/{at}" data-next-head=""/></head></html>') if at else Answer("?", 404)
        assert u.hostname == "api.novelbuddy.me" and parts[0] == "titles"
        if parts[1] == "search":
            return Answer(answer("search_overlord" if parse_qs(u.query)["q"] == [self.query] else "search_none"))
        if parts[1] != ELITE:
            return Answer(answer("error_404_title"), 404)
        rows = [{**LISTED[0], "id": "NEW00001", "name": self.added, "number": 727}] * self.grown + LISTED
        if len(parts) == 2:
            details = answer("title_light_novel")
            details["data"]["title"]["stats"]["chapters_count"] = len(rows)
            return Answer(details)
        if len(parts) == 3:
            return Answer({"success": True, "data": {"chapters": rows}})
        sid = parts[3]
        return {"gone": Answer(answer("error_404_chapter"), 404), "other": Answer(answer("error_404_chapter_of_other_title"), 404),
                "odd": Answer({"success": True, "data": None}), "comic": Answer(chapter(sid, content_type="comic")),
                "hollow": Answer(chapter(sid, "<div></div>", 900)), "blank": Answer(chapter(sid, "<div></div>", 0)),
                "unsaid": Answer(chapter(sid, "<div></div>", "")),
                "down": Answer("busy", 503)}.get(sid) or Answer(CHAPTERS.get(sid) or chapter(sid))

    def test_an_old_link_costs_one_page_and_the_others_none(self):
        asked = []

        def reply(url):
            asked.append(urlsplit(url).hostname)
            return self.reply(url)
        for link in ("https://novelbuddy.me/classroom-of-the-elite/chapter-1", f"https://novelbuddy.me/titles/{ELITE}-x/24wWXBWD-y"):
            asked.clear()
            NovelBuddy().series(link, self.net(reply))
            assert asked == ["novelbuddy.me"] * ("/titles/" not in link) + ["api.novelbuddy.me"] * 2
        asked.clear()
        for link in ("https://novelbuddy.me/", "https://novelbuddy.me/titles", "https://novelbuddy.me/a/b/c"):
            with pytest.raises(SourceError, match="not a link to a novel"):
                NovelBuddy().series(link, self.net(reply))
        assert not asked

    def test_details(self):
        s = self.read()[1]
        assert (s.title, s.form, s.authors, s.status) == ("Classroom of the Elite (LN)", UNKNOWN, ["Kinugasa Shougo"], "Ongoing")
        assert s.description == "Filler synopsis, first paragraph.\n\nSecond & last." and "School Life" in s.tags
        assert s.url == f"https://novelbuddy.me/titles/{ELITE}" and s.cover == "https://rs.novelbuddy.me/covers/classroom-of-the-elite.png"

    def test_a_list_cut_short_is_refused(self):
        def reply(url):
            r = self.reply(url)
            return Answer({"success": True, "data": {"chapters": LISTED[:3]}}) if url.endswith("/chapters") else r
        with pytest.raises(SourceError, match="only 3 of 16"):
            NovelBuddy().series(f"https://novelbuddy.me/titles/{ELITE}", self.net(reply))


def site(title="title_light_novel", names=None, rows="chapters_same_number_twice"):
    """A series of the source, from a details fixture and a list."""
    details, listed = answer(title), answer(rows)["data"]["chapters"]
    if names:
        listed = [{"id": f"r{n}", "number": n, "name": x} for n, x in enumerate(names, 1)][::-1]
    details["data"]["title"]["stats"]["chapters_count"] = len(listed)
    net = NovelSiteContract.net(None, lambda url: Answer({"success": True, "data": {"chapters": listed}} if url.endswith("/chapters") else details))
    src = NovelBuddy()
    s = src.series("https://novelbuddy.me/titles/x1-x", net)
    return s, src.units(s, "", net)


def test_names_lose_entities_and_invisible_letters():
    assert [r["label"] for r in site(rows="chapters_entity_in_name")[1]] == ["Chapter 1: Burned' Low While", "Chapter 1: Low While"]
    assert site(rows="chapters_zero_width_in_name")[1][-1]["label"] == "Chapter 2334 (Lamp) - On The Table Burned Low While A Grey"
    assert [r["label"] for r in site(names=["\u200c", "Two"])[1]] == ["Chapter 1", "Two"]


def test_a_machine_translation_is_known_by_its_name():
    s, _rows = site("title_mtl_no_type")
    assert s.editions[0].ai and not site()[0].editions[0].ai


def test_a_title_whose_rows_are_volumes_gives_one_book_each():
    names = [*(f"Volume {n}" for n in range(1, 24)), "Volume 24 Chapter 260", "Volume 24 epilogue", "Christmas story"]
    s, rows = site(names=names)
    assert s.form == LIGHT and [r["volume"] for r in rows] == names
    s, rows = site(rows="chapters_volumes_restart")
    assert s.form == UNKNOWN and not any(r["volume"] for r in rows)


@pytest.mark.parametrize("labels,want", [
    (["Vol. 1", "Vol. 2: The Lamp", "Volume 3.5"], True), (["Volume 1 Prologue"], False), (["Volume 1 Prologue", "Volume 1 Chapter 1"], False),
    (["Volume 1", "Volume 2", "Afterword", "Notes"], False), ([], False)])
def test_rows_that_are_volumes(labels, want):
    assert _whole_volumes(labels) is want


@pytest.mark.parametrize("sid,marks", [
    ("YlV6eAq2", 1), ("DoQRzRN8", 2), ("DV97ZBmY", 1), ("81Nneb9Y", 3), ("YXQkL06D", 1), ("DM9pmgpD", 1), ("DVL61r58", 1), ("YO1p6952", 0)])
def test_the_marks_of_other_sites_go(sid, marks):
    c = CHAPTERS[sid]["data"]["chapter"]
    kept, removed, flags = clean.clean(markup.html_blocks(c["content"]), c["name"], rules=NovelBuddy.rules)
    assert sum(rule.startswith("site") for rule, _t in removed) == marks and not flags
    left = clean.fold(" ".join(b[2] for b in kept))
    assert "webnovel" not in left and "novelbuddy" not in left and "novelfull" not in left
    assert sid != "YO1p6952" or "\uff4e\uff05\uff29\uff1d\uff37" in [b[2] for b in kept]


def test_the_sites_count_is_met_exactly_its_own_way():
    net = NovelSiteContract.net(None, lambda url: Answer(chapter("x", "<p>I don&apos;t &amp; won&#39;t</p><br/>go", 6)))
    page = NovelBuddy().text(type("S", (), {"id": "t"}), {"sid": "x"}, net)
    assert (page.stated, page.counted, page.ident) == (6, 6, "x") and [b[2] for b in page.blocks] == ["I don't & won't", "go"]


def test_a_picture_is_kept_with_its_address_on_another_host():
    net = NovelSiteContract.net(None, lambda url: Answer(chapter("x", '<p><img src="https://pics.example.com/a.jpg" alt="A"></p>', 0)))
    assert NovelBuddy().text(type("S", (), {"id": "t"}), {"sid": "x"}, net).blocks == [["img", "https://pics.example.com/a.jpg", "A", ""]]


def test_a_found_title_without_chapters_is_no_hit_and_a_changed_answer_no_empty_result():
    items = [{"id": "a1", "name": "A", "stats": {"chapters_count": 0}}, {"id": "b1", "name": "MTL - B", "stats": {"chapters_count": 2}}]
    net = NovelSiteContract.net(None, lambda url: Answer({"success": True, "data": {"items": items}}))
    assert [(h.title, h.count, h.ai) for h in NovelBuddy().search("b", net)] == [("B", 2, True)]
    with pytest.raises(SourceError, match="did not answer the search"):
        NovelBuddy().search("b", NovelSiteContract.net(None, lambda url: Answer({"success": True, "data": {"titles": []}})))
