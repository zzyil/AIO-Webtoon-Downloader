"""novels/sources/novelarchive.py held to the contract of every novel source, and what is its own.
tests/fixtures/novels/novelarchive/ has answers of 2026-12-19, cut to a few rows: keys, ids,
titles, chapter names, junk lines and tags are real, all story text is filler. What the cases
need beyond them is made by `Archive`, which answers as the site was seen to: in the same
shapes, with its word search, its two meanings of total_chapters and its 404s.
"""
from __future__ import annotations

import copy
import io
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from PIL import Image

from novels import text as T
from novels.sources import LIGHT, UNKNOWN, BadBody, Empty, Gone, Net, SourceError
from novels.sources import novelarchive as N
from novels.sources.novelarchive import NovelArchive
from novels.sources.registry import canonical
from tests.novel_site_contract import Answer, NovelSiteContract

FIXTURES = Path(__file__).parent / "fixtures" / "novels" / "novelarchive"
SITE = "https://novelarchive.st"
LOTM = "69faadd3a5f4c7d1b734d49f"
MIRROR = "fucknovelpia"  # the site's name for the copy that most volumes were made from


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text("utf-8"))


ERRORS = fixture("errors")


def error(name):
    return Answer(ERRORS[name]["body"], ERRORS[name]["status"])


def jpeg():
    buf = io.BytesIO()
    Image.new("RGB", (60, 90), "teal").save(buf, "JPEG")
    return Answer(buf.getvalue(), kind="image/jpeg")


def words_of(s):
    """As the site's search splits them: "I'm" is two words, so "im" does not find it."""
    return set(re.findall(r"\w+", s.lower()))


class Archive:
    """The site with the entries that a case gives it."""

    def __init__(self):
        self.novels, self.rows, self.copies, self.asked, self.per_page = {}, {}, {}, [], 100
        self.down = {}  # end of an address -> how often it still fails

    def add(self, n, title, rows=(None, "One line.", "Another line."), names=None, author="Kugane Maruyama and so-bin",
            published=True, copies=None, **more):
        """`n` gives the entry's id; `rows`: each one's text, None for a 404."""
        i = f"{n:024x}"
        novel = copy.deepcopy(fixture("novel_volume")["novel"])
        for key in ("cover_url", "image_url", "novel_image"):
            novel[key] = novel[key].replace(novel["id"], i)
        novel.update({"id": i, "title": title, "author": author, "preferred_source": MIRROR if published else "",
                      "total_chapters": str(len(rows)), "associated_names": [],
                      "chapter_names": names or [f"Chapter {x}" for x in range(1, len(rows) + 1)], **more})
        self.novels[i], self.rows[i], self.copies[i] = novel, list(rows), copies or {}
        return i

    def overlord(self, *numbers):
        return [self.add(n, f"Overlord, Vol. {n}: Part {n} of Many", [None, f"The first line of {n}.", f"The last line of {n}."]) for n in numbers]

    def net(self):
        def request(url, headers=None):
            r = self(url)
            if r.status_code >= 500:
                r.raise_for_status()
            return r
        return Net(request)

    def __call__(self, url):
        u = urlsplit(url)
        assert u.hostname == "novelarchive.st" and u.path.startswith("/api/novels")
        self.asked.append(url.partition("/api/novels")[2])
        for end, left in self.down.items():
            if url.endswith(end) and left:
                self.down[end] -= 1
                return Answer("busy", 503)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        path = u.path.split("/")[3:]
        if not path:
            assert q["ai_generated"] == "exclude" and q["per_page"] == "100"
            return self.search(q["search"], int(q["page"]))
        i, *path = path
        if not re.fullmatch("[0-9a-f]{24}", i):
            return error("malformed id")
        if i not in self.novels:
            return error("unknown novel")
        if not path:
            return Answer({"novel": self.novels[i]})
        if path == ["cover"]:
            return jpeg()
        if path[0] == "chapters":
            assert q == {"prefetch": "1"}, "the names are asked for once"
            n = int(path[1])
            text = self.rows[i][n - 1] if n <= len(self.rows[i]) else None
            return error("unknown chapter") if text is None else Answer({
                "novel": {"id": i}, "chapter": {"number": n, "name": self.novels[i]["chapter_names"][n - 1], "content": text}})
        assert path[0] == "sources"
        if len(path) == 1:
            return Answer({"sources": [{"id": s, "label": s} for s in self.copies[i]]})
        source, kind, *n = path[1:]
        if source not in self.copies[i]:
            return error("unknown source")
        if kind == "img":
            return jpeg()
        rows = self.copies[i][source]
        if not n:
            return Answer({"source": source, "total": len(rows), "chapters": [{"number": x, "title": f"Chapter {x}"} for x in rows]})
        html = rows.get(int(n[0]))
        return Answer({"source": source, "number": int(n[0]), "content_html": html}) if html is not None else error("unknown chapter")

    def search(self, query, page):
        found = []
        for i, novel in self.novels.items():
            if words_of(query) <= words_of(novel["title"]):
                found.append({**novel, "chapter_names": [], "total_chapters": str(sum(r is not None for r in self.rows[i]))})
        out, size = fixture("search_nothing"), self.per_page
        out["novels"] = found[(page - 1) * size:page * size]
        out["pagination"].update(page=page, total=len(found), total_pages=max(1, -(-len(found) // size)))
        return Answer(out)


def link(i):
    return f"{SITE}/novel?id={i}"


def opened(site, i, source=None):
    """(source, series, rows) of an entry or a link."""
    src = source or NovelArchive()
    s = src.series(canonical(i if "/" in i else link(i)), site.net())
    return src, s, src.units(s, "", site.net())


def read(site, i):
    """The text of the first volume that the entry leads to."""
    src, s, rows = opened(site, i)
    return src.text(s, rows[0], site.net())


def lines(page):
    return [b[2] for b in T.canon(page.blocks) if b[0] != "img"]


def searches(site):
    return [parse_qs(a[1:])["search"][0] for a in site.asked if a.startswith("?")]


@pytest.fixture
def site():
    return Archive()


# -- the contract, for both kinds of series ---------------------------------------------------

class TestSerial(NovelSiteContract):
    site = "novelarchive"
    links = {f"{SITE}/novel?id={LOTM}": LOTM, f"https://novelarchive.cc/novel?id={LOTM.upper()}": LOTM,
             f"https://www.novelarchive.st/novel/?id={LOTM}&tab=chapters#top": LOTM, f"{SITE}/reader?novel={LOTM}&chapter=7": LOTM,
             f"{SITE}/reader?novel={LOTM}&chapter=7&source=novelfire": LOTM}
    foreign = (f"{SITE}/", f"{SITE}/novel", f"{SITE}/novel?id=1", f"{SITE}/novel?novel={LOTM}", f"{SITE}/library?id={LOTM}",
               f"{SITE}/novel?id=" + "0" * 24)
    labels = ("Chapter 1 - Crimson", "Chapter 2 - Situation", "Chapter 3 - Melissa", "CH 1432", "Epilogue")
    texts = {f"{LOTM}:1": ("Chapter 1: Crimson", "The grey boat crossed a!", 15),
             f"{LOTM}:2": ("Translator: miraclerifle", "\u201cThe grey boat crossed.\u201d", 35)}
    failures = {f"{LOTM}:99": Empty, f"{LOTM}:90": BadBody, f"{LOTM}:91": SourceError}
    query = "lord of the mysteries"
    hits = (("Lord of the Mysteries", 1435, False), ("Omnipotent Overlord", 1545, True))
    added = "Chapter 6"

    def is_text(self, url):
        return "/chapters/" in url

    def reply(self, url):
        u = urlsplit(url)
        if u.path == "/api/novels":
            out = fixture("search_nothing")
            if parse_qs(u.query)["search"][0] == self.query:
                first, second = fixture("novel_serial")["novel"], fixture("novel_serial")["novel"]
                first.update(chapter_names=[], total_chapters="1435")
                second.update(id="6ab5e0f82fe18aff373e4e0a", title="MTL-Omnipotent Overlord", chapter_names=[], total_chapters="1545")
                out["novels"] = [first, second]
            return Answer(out)
        if u.path.endswith("/cover"):
            return jpeg()
        if u.path == f"/api/novels/{LOTM}":
            out = fixture("novel_serial")
            names = [*out["novel"]["chapter_names"][:5], *(["Chapter 6"] if self.grown else [])]
            out["novel"].update(chapter_names=names, total_chapters=str(len(names)))
            return Answer(out)
        if not u.path.startswith(f"/api/novels/{LOTM}/chapters/"):
            return error("unknown novel")
        n, out = int(u.path.rsplit("/", 1)[1]), fixture("chapter_plain_serial")
        if n == 90:
            return Answer({"novel": out["novel"]})
        if n == 91:
            return Answer("busy", 503)
        if n > 6:
            return error("unknown chapter")
        out["chapter"]["number"] = n
        if n > 1:
            out["chapter"]["content"] = fixture("chapter_watermark_line")["chapter"]["content"] + (f"\n\nThe last line of {n}." if n > 2 else "")
        return Answer(out)

    def test_details(self):
        s = self.read()[1]
        assert (s.title, s.form, s.authors, s.status, s.url) == (
            "Lord of the Mysteries", UNKNOWN, ["Cuttlefish That Loves Diving"], "Completed", link(LOTM))
        assert s.tags[:2] == ["Drama", "Horror"] and s.cover == f"{SITE}/api/novels/{LOTM}/cover" and not s.editions[0].ai
        assert "plain text" in s.remarks[0]

    def test_a_foreign_link_costs_no_request(self):
        for bad in self.foreign[:-1]:
            with pytest.raises(SourceError, match="not a link to a novel"):
                NovelArchive().series(bad, self.net(lambda url: pytest.fail(url)))


class TestVolumes(NovelSiteContract):
    site = "novelarchive"
    labels = ("Volume 1: Part 1 of Many", "Volume 2: Part 2 of Many", "Volume 4: Part 4 of Many")
    links = {f"{SITE}/novel?id={4:024x}": "vols-overlord", f"{SITE}/novel?id={1:024x}": "vols-overlord",
             f"{SITE}/reader?novel={2:024x}&chapter=2": "vols-overlord", f"{SITE}/novel?id={4:024x}#volumes=overlord": "vols-overlord"}
    texts = {"p1v1": ("The first line of 1.", "The last line of 1.", 13), "p1v4": ("The first line of 4.", "The last line of 4.", 13)}
    failures = {"p1v3": Gone, f"{4:024x}:2": Gone}
    query = "overlord"
    hits = (("Overlord", 3, False),)
    added = "Volume 5: Part 5 of Many"

    def is_text(self, url):
        return url.endswith("/chapters/2?prefetch=1")

    def reply(self, url):
        archive = Archive()
        archive.overlord(1, 2, 4, *([5] if self.grown else []))
        return archive(url)


# -- which entries are one series ---------------------------------------------------------------

def test_the_volumes_of_a_story_are_one_series(site):
    four = site.add(0xd0, "Overlord, Vol. 4: The Lizardman Heroes", author="Kugane Maruyama and so-bin, so-bin")
    site.add(0xd1, "Overlord, Volume 13: The Paladin of the Sacred Kingdom Part II")
    site.add(0xa0, "Overlord Vol. 2", genres="Horror,Drama", description="A synopsis.\n\nIts end.")
    site.add(0xa1, "Overlord of the Wilds, Vol. 3")
    _src, s, rows = opened(site, four)
    assert [(r["sid"], r["label"], r["volume"]) for r in rows] == [
        ("p1v2", "Volume 2", "Volume 2"), ("p1v4", "Volume 4: The Lizardman Heroes", "Volume 4"),
        ("p1v13", "Volume 13: The Paladin of the Sacred Kingdom Part II", "Volume 13")]
    assert (s.id, s.title, s.form, s.authors, s.status) == ("vols-overlord", "Overlord", LIGHT, ["Kugane Maruyama", "so-bin"], None)
    assert (s.tags, s.description) == (["Horror", "Drama"], "A synopsis.\n\nIts end."), "the first volume's"
    assert s.url == link(f"{0xa0:024x}") + "#volumes=overlord" and s.cover == f"{SITE}/api/novels/{0xa0:024x}/cover"
    assert s.remarks[0] == "Not on this site: Volume 1, 3, 5-12."
    assert (s.editions[0].count, s.editions[0].first, s.editions[0].last) == (3, "Volume 2", "Volume 13")


def test_parts_and_years_keep_their_own_numbers(site):
    i = site.add(1, "Ascendance of a Bookworm: Part 5 Avatar of a Goddess Volume 6", author="Miya Kazuki")
    site.add(2, "Ascendance of a Bookworm: Part 2 Apprentice Shrine Maiden Volume 2", author="Miya Kazuki")
    site.add(3, "Ascendance of a Bookworm: Part 5 Avatar of a Goddess Volume 4", author="Miya Kazuki")
    site.add(4, "Ascendance of a Bookworm: Fanbook 4", author="Miya Kazuki")
    _src, s, rows = opened(site, i)
    assert [(r["sid"], r["label"]) for r in rows] == [("p2v2", "Part 2 Volume 2"), ("p5v4", "Part 5 Volume 4"), ("p5v6", "Part 5 Volume 6")]
    assert s.remarks[0] == "Not on this site: Part 1; Part 2 Volume 1; Part 3; Part 4; Part 5 Volume 1-3, 5."


def test_both_spellings_of_volume_are_searched(site):
    site.add(1, "The Rising of the Shield Hero Vol. 1", author="Aneko Yusagi")
    i = site.add(2, "The Rising of the Shield Hero Volume 2", author="Aneko Yusagi")
    assert len(opened(site, i)[2]) == 2
    found = NovelArchive().search("The Rising of the Shield Hero, Vol. 1", site.net())
    assert [(h.title, h.count) for h in found] == [("The Rising of the Shield Hero", 2)]


@pytest.mark.parametrize("title,author,more", [
    ("Overlord (Light Novel Vol 1-17)", "Kugane Maruyama", {}), ("Overlord BOOKWALKER Exclusive Short Stories Vol. 3", "Kugane Maruyama", {}),
    ("Overlord Vol. 3 BOOKWALKER Exclusive", "Kugane Maruyama", {}), ("MTL-Overlord Vol. 3", "Kugane Maruyama", {}),
    ("Overlord Vol. 3", "Kugane Maruyama", {"genres": "Action,MTL"}), ("Overlord (Fan Fiction) Vol. 3", "Kugane Maruyama", {}),
    ("Overlord Vol. 3", "Kugane Maruyama", {"genres": "Fantasy,Fan-Fiction", "published": False}),
    ("Overlord Vol. 3", "A. Nother", {"published": False}), ("Overlord Vol. 3", "Unknown", {"published": False}),
    ("Overlord Vol. 3", "Kugane Maruyama", {"rows": [None, None]})])
def test_what_is_no_volume_of_the_book(site, title, author, more):
    i = site.overlord(1, 2)[0]
    site.add(0, title, author=author, **more)
    _src, s, rows = opened(site, i)
    assert [r["sid"] for r in rows] == ["p1v1", "p1v2"]
    assert any(title in r for r in s.remarks) == (more.get("published") is False), "a doubtful one is named"
    (hit,) = [h for h in NovelArchive().search("overlord", site.net()) if h.title == "Overlord"]
    assert (hit.form, hit.count) == (LIGHT, 2)


@pytest.mark.parametrize("author", ["Fan Guy", "Unknown", ""])
def test_a_fan_with_two_volumes_is_still_a_fan(site, author):
    i = site.overlord(1, 2)[0]
    for n in (17, 18):
        site.add(n, f"Overlord, Vol. {n}: Mine", author=author, published=False)
    _src, s, rows = opened(site, i)
    assert [r["sid"] for r in rows] == ["p1v1", "p1v2"] and sum("somebody else" in r for r in s.remarks) == 2


@pytest.mark.parametrize("title,more", [("[MTL] Overlord, Vol. 3", {}), ("mtl-Overlord, Vol. 3", {}), ("Overlord, Vol. 3", {"genres": "Action, mtl"})])
def test_every_mark_of_a_machine_translation_counts(site, title, more):
    i = site.overlord(1, 2)[0]
    mtl = site.add(3, title, **more)
    assert [r["sid"] for r in opened(site, i)[2]] == ["p1v1", "p1v2"] and opened(site, mtl)[1].editions[0].ai


@pytest.mark.parametrize("number", ["99999999999", "9" * 400])
def test_a_number_that_is_none(site, number):
    """The gap before it was listed number by number, for ever."""
    i = site.overlord(1, 3)[0]
    odd = site.add(9, f"Overlord, Vol. {number}")
    _src, s, rows = opened(site, i)
    assert len(rows) == 2 and s.remarks[0] == "Not on this site: Volume 2."
    assert opened(site, odd)[1].id == odd


def test_years_of_the_calendar_do_not_begin_at_one(site):
    i = site.add(1, "Best Stories: Year 2021 Volume 2")
    site.add(2, "Best Stories: Year 2023 Volume 1")
    assert opened(site, i)[1].remarks[0] == "Not on this site: Year 2021 Volume 1."


def test_the_published_upload_goes_before_an_earlier_one_that_is_not(site):
    site.add(1, "Overlord, Vol. 4", ["A sample."], author="Kugane Maruyama", published=False)
    i = site.add(5, "Overlord, Vol. 4", ["One.", "Two."], author="Kugane Maruyama")
    assert lines(read(site, i)) == ["One.", "* * *", "Two."]


def test_the_people_of_a_series_are_those_of_most_volumes(site):
    i = site.overlord(1, 2, 3)[0]
    site.novels[i]["author"] = "Kugane Maruyama and so-bin and Emily Balistrieri"
    assert opened(site, i)[1].authors == ["Kugane Maruyama", "so-bin"]


def test_a_volume_that_the_search_does_not_know_yet(site):
    one, two = site.overlord(1, 2)
    site.rows[two] = [None]
    assert [r["sid"] for r in opened(site, two)[2]] == ["p1v1", "p1v2"] and len(opened(site, one)[2]) == 1


def test_a_volume_that_the_site_does_not_mark_is_taken_by_its_author(site):
    i = site.overlord(1, 2)[0]
    site.add(12, "Overlord, Vol. 12: The Paladin of the Sacred Kingdom Part I", author="so-bin", published=False)
    assert [r["sid"] for r in opened(site, i)[2]] == ["p1v1", "p1v2", "p1v12"]


def test_somebodys_own_volume_is_a_novel_of_its_own(site):
    site.overlord(1, 2)
    other = site.add(9, "Overlord, Vol. 1: My Version", author="A. Nother", published=False, names=["Dawn", "Chapter 2", "Dusk"])
    alone = site.add(10, "My First Book, Vol. 1", author="A. Nother", published=False)
    for i in (other, alone):
        _src, s, rows = opened(site, i)
        assert (s.id, s.url, s.form, len(rows)) == (i, link(i) + "#single", UNKNOWN, 3)
    site.add(11, "My First Book, Vol. 2", author="A. Nother", published=False)
    assert opened(site, alone)[1].id == "vols-my-first-book"
    assert opened(site, link(alone) + "#single")[1].id == alone, "what was once stored stays what it is"


def test_the_first_upload_of_a_volume_stays(site):
    one, four = site.overlord(1, 4)
    site.add(0xff, "Overlord, Vol. 4", ["A new upload."])
    _src, s, rows = opened(site, f"{0xff:024x}")
    assert [r["label"] for r in rows] == ["Volume 1: Part 1 of Many", "Volume 4: Part 4 of Many"]
    assert "On this site twice, one upload is taken: Volume 4." in s.remarks
    del site.novels[four]
    assert [r["sid"] for r in opened(site, one)[2]] == ["p1v1", "p1v4"], "another upload is the same volume"


def test_a_machine_translation_is_marked_and_stays_alone(site):
    site.overlord(1, 2)
    i = site.add(9, "MTL-Overlord Vol. 1", author="Unknown")
    genre = site.add(10, "Overlord: The Undead King", genres="Action,MTL", names=["A", "B", "C"])
    unmarked = site.add(11, "King of the Undead", names=["Chapter 1", "MTL-King - Chapter 2", "MTL-King - Chapter 3"])
    for x in (i, genre, unmarked):
        _src, s, _rows = opened(site, x)
        assert s.id == x and s.editions[0].ai, x
    hits = {(h.title, h.ai, h.form) for h in NovelArchive().search("overlord", site.net())}
    assert hits == {("Overlord", False, LIGHT), ("Overlord Vol. 1", True, UNKNOWN), ("Overlord: The Undead King", True, UNKNOWN)}


# -- the stored link ------------------------------------------------------------------------------

@pytest.mark.parametrize("title", [
    "Overlord, Vol. 3", "86\u2014EIGHTY-SIX, Vol. 6", "So I\u2019m a Spider, So What?, Vol. 1", "Overlord (Fan Fiction) Vol. 2",
    "\u30aa\u30fc\u30d0\u30fc\u30ed\u30fc\u30c9 Vol. 2", "Ma\u00dfnahme & S&M Vol. 2", "A " + "Very Long Story " * 9 + "Vol. 2"])
def test_the_link_of_a_series_leads_back_to_it(site, title):
    i = site.add(1, title)
    _src, s, rows = opened(site, i)
    assert s.form == LIGHT and len(rows) == 1
    assert canonical(s.url) == s.url and " " not in s.url and s.url.isascii()
    assert re.fullmatch(r"vols-[\w-]{1,70}", s.id, re.ASCII)
    _src, again, rows = opened(site, s.url)
    assert (again.id, again.url, len(rows)) == (s.id, s.url, 1)


def test_two_stories_never_share_an_id():
    assert len({N._series_id(k) for k in ("overlord", "overlord (fan)", "\u00fcberlord", "\u30aa", "\u30d0", "over lord")}) == 6


def test_the_series_outlives_the_entry_in_its_link(site):
    i = site.add(1, "So I\u2019m a Spider, So What?, Vol. 1")
    site.add(2, "So I\u2019m a Spider, So What?, Vol. 2")
    url = opened(site, i)[1].url
    del site.novels[i]
    _src, s, rows = opened(site, url)
    assert (s.id, s.title, [r["sid"] for r in rows]) == ("vols-so-im-a-spider-so-what", "So I\u2019m a Spider, So What?", ["p1v2"])
    site.add(1, "Something Else Entirely")
    assert opened(site, url)[1].id == s.id, "or is given another title"
    with pytest.raises(Gone):
        opened(site, "f" * 24)
    site.novels.clear()
    with pytest.raises(Gone):
        opened(site, url)


def test_a_series_that_was_renamed_keeps_its_identity(site):
    one, _two = site.overlord(1, 2)
    s = opened(site, one)[1]
    for n, novel in enumerate(site.novels.values(), 1):
        novel["title"] = f"The Dark Lord's Saga, Vol. {n}"
    _src, again, rows = opened(site, s.url)
    assert (again.id, again.url, again.title) == (s.id, s.url, "The Dark Lord's Saga") and len(rows) == 2


def test_the_volume_in_a_stored_link_is_never_doubted(site):
    """It was taken once: alone under its name, or marked as published then."""
    i = site.add(1, "My Book, Vol. 1", author="A. Nother")
    url = opened(site, i)[1].url
    site.novels[i]["preferred_source"] = ""
    site.add(2, "My Book, Vol. 2", author="Somebody Else", published=False)
    assert [r["sid"] for r in opened(site, url)[2]] == ["p1v1"]
    site.add(3, "My Book, Vol. 3", author="A Third", published=False)
    del site.novels[i]
    with pytest.raises(Gone):
        opened(site, url)


def test_a_list_of_volumes_is_whole_or_none(site):
    i = site.overlord(*range(1, 9))[0]
    site.per_page = 2
    assert len(opened(site, i)[2]) == 8, "four pages"
    site.per_page = 1
    with pytest.raises(SourceError, match="too many"):
        opened(site, i)
    site.per_page = 100
    site.down = {"search=Overlord%2C+Volume&per_page=100&page=1&ai_generated=exclude": 1}
    with pytest.raises(SourceError, match="503"):
        opened(site, i)


# -- a volume's text --------------------------------------------------------------------------------

WATERMARK = fixture("chapter_watermark_line")["chapter"]["content"].split("\n\n")[-2]


def test_a_volume_is_made_of_its_rows(site):
    i = site.add(1, "Overlord, Vol. 4", [None, "Chapter 2\n\nOne,", None, None, "it went on,", f"and on.\n{WATERMARK}", "Two."])
    src, s, rows = opened(site, i)
    assert src.facts(s, "") == {"parts": {"p1v4": 4}}
    page = src.text(s, rows[0], site.net())
    assert lines(page) == ["Chapter 2", "One,", "* * *", "it went on,", "and on.", "* * *", "Two."]
    assert page.parts == 4 and [t for _rule, t in page.removed] == [WATERMARK]
    assert page.remarks == ["only its plain text is to be had: pictures, italics and scene breaks are missing"]


def test_the_names_of_rows_are_headings_where_they_are_titles(site):
    i = site.add(1, "Overlord, Vol. 4", ["One.", "Dusk\nTwo.", "Three."], names=["Chapter 1: Dawn", "Dusk", "Chapter 3"], published=False)
    site.add(2, "Overlord, Vol. 5", published=False)
    page = read(site, i)
    assert lines(page) == ["Chapter 1: Dawn", "One.", "Dusk", "Two.", "Chapter 3", "Three."]
    assert [b[2] for b in page.blocks if b[0] == "h"] == ["Chapter 1: Dawn", "Dusk", "Chapter 3"]


def test_a_failure_fails_the_volume_and_is_all_that_is_asked_again(site):
    i = site.add(1, "Overlord, Vol. 4", [None, "One.", "Two.", "Three."])
    src, s, (row,) = opened(site, i)
    site.down = {"/chapters/3?prefetch=1": 1}
    with pytest.raises(SourceError, match="503"):
        src.text(s, row, site.net())
    site.asked.clear()
    assert [x for x in lines(src.text(s, row, site.net())) if x != "* * *"] == ["One.", "Two.", "Three."]
    assert [a.rpartition("/")[2] for a in site.asked] == ["3?prefetch=1", "4?prefetch=1"]
    site.asked.clear()
    src.text(s, row, site.net())
    assert len(site.asked) == 6, "a finished volume is not kept"


def test_two_volumes_are_not_mixed_up(site):
    one, _two = site.overlord(1, 2)
    src, s, rows = opened(site, one)
    site.down = {f"{one}/chapters/3?prefetch=1": 1}
    with pytest.raises(SourceError):
        src.text(s, rows[0], site.net())
    assert lines(src.text(s, rows[1], site.net()))[0] == "The first line of 2."
    assert lines(src.text(s, rows[0], site.net()))[0] == "The first line of 1."


def test_a_part_that_is_nothing_but_a_mark_is_on_record(site):
    i = site.add(1, "Overlord, Vol. 4", ["One.", WATERMARK, "Two."])
    page = read(site, i)
    assert lines(page) == ["One.", "* * *", "Two."] and [t for _rule, t in page.removed] == [WATERMARK] and page.parts == 2


def asked_again(src, s, row, site):
    """As novels/run.py _page does: once more at once after a BadBody."""
    with pytest.raises(BadBody, match="the site counts"):
        src.text(s, row, site.net())
    return src.text(s, row, site.net())


def test_a_volume_without_a_text_is_no_volume(site):
    i = site.add(1, "Overlord, Vol. 4", [None, ""])
    src, s, (row,) = opened(site, i)
    with pytest.raises(BadBody, match="none of its parts"):
        asked_again(src, s, row, site)


@pytest.mark.parametrize("lost", [None, ""])
def test_a_volume_with_fewer_texts_than_the_site_counts_says_so(site, lost):
    i = site.add(1, "Overlord, Vol. 4", ["One.", "Two.", "Three."])
    src, s, (row,) = opened(site, i)
    site.rows[i][1] = lost
    page = asked_again(src, s, row, site)
    assert "the site counts 3 parts with a text, and only 2 were to be had" in page.remarks and page.parts == 2


def test_parts_missing_for_a_moment_are_asked_for_again(site):
    i = site.add(1, "Overlord, Vol. 4", ["One.", "Two.", "Three."])
    src, s, (row,) = opened(site, i)
    site.rows[i][1] = None
    with pytest.raises(BadBody):
        src.text(s, row, site.net())
    site.rows[i][1] = "Two."
    site.asked.clear()
    page = src.text(s, row, site.net())
    assert lines(page) == ["One.", "* * *", "Two.", "* * *", "Three."] and len(page.remarks) == 1 and len(site.asked) == 1


@pytest.mark.parametrize("names", [None, ["Chapter 1", "Chapter 2", "Other", "Chapter 4"]])
def test_a_volume_taken_away_while_it_is_read_is_not_saved_in_part(site, names):
    i = site.add(1, "Overlord, Vol. 4", ["One.", "Two.", "Three.", "Four."], names)
    src, s, (row,) = opened(site, i)

    def request(url, headers=None):
        if url.endswith("/chapters/2?prefetch=1"):
            site.novels.pop(i, None)
        return site(url)
    with pytest.raises(Gone):
        src.text(s, row, Net(request))


def test_parts_of_something_else_stay_out(site):
    names = ["Chapter 1", "Chapter 2", "A Walk in the Rain", "Chapter 4", "Chapter 12"]
    i = site.add(1, "Overlord, Vol. 4", ["One.", "Two.", "Other.", None, "Other."], names)
    page = read(site, i)
    assert lines(page) == ["One.", "* * *", "Two."] and page.parts == 2
    assert page.remarks[1:] == ['the site has mixed parts of something else into it. 2 were left out: "A Walk in the Rain", "Chapter 12"']


@pytest.mark.parametrize("names", [
    ["Chapter 1 ", *[f"Overlord - Chapter {n} - 1.{n}" for n in range(2, 63)]], ["Chapter 1", "MTL-Anime: Overlord - #1", "MTL-Anime: Overlord - #2"]],
    ids=["very many", "machine translations"])
def test_few_rows_among_those_of_something_else(site, names):
    i = site.add(1, "Overlord, Vol. 4", ["One.", *["Other."] * (len(names) - 1)], names)
    assert lines(read(site, i)) == ["One."]


def test_a_volume_whose_parts_have_names_keeps_them_all(site):
    """One row with the site's own name for a nameless one does not make the others foreign."""
    i = site.add(1, "Overlord, Vol. 4", ["One.", "Two.", "Three.", "Four."], ["Prologue", "Chapter 2", "Dusk", "Epilogue"])
    page = read(site, i)
    assert [x for x in lines(page) if x.endswith(".")] == ["One.", "Two.", "Three.", "Four."] and page.parts == 4
    assert "names of their own" in page.remarks[1]


def test_a_volume_with_very_many_parts_says_so(site):
    i = site.add(1, "Overlord, Vol. 4", ["One."] * 61)
    assert "61 parts" in read(site, i).remarks[1]


# -- the copy with pictures ----------------------------------------------------------------------------

HTML = {1: fixture("source_chapter_picture")["content_html"], 2: fixture("source_chapter_heading")["content_html"],
        3: fixture("source_chapter_em_divider")["content_html"]}
PLAIN = fixture("chapter_plain_volume")["chapter"]["content"]


def test_the_copy_keeps_pictures_italics_and_headings(site):
    i = site.add(1, "Overlord, Vol. 4", [None, PLAIN, PLAIN], copies={"novelfire": {}, MIRROR: HTML})
    page = read(site, i)
    kinds = [b[0] for b in page.blocks]
    assert kinds[:2] == ["img", "h"] and kinds.count("img") == 2 and page.parts == 2 and not page.remarks
    assert all(b[1].startswith(f"{SITE}/api/novels/") for b in page.blocks if b[0] == "img")
    assert any(span[2] == "i" for b in page.blocks if b[0] == "p" for span in b[3])
    assert "* * *" not in lines(page), "the copy has the breaks that there are"
    assert not [a for a in site.asked if "prefetch" in a]


@pytest.mark.parametrize("copies,published", [
    ({}, True), ({"tapas": HTML}, True), ({"tapas": HTML}, False), ({MIRROR: {}}, True), ({MIRROR: {**HTML, 4: "<p>X.</p>"}}, True),
    ({MIRROR: {1: HTML[1]}}, True), ({MIRROR: {0: "<p>X.</p>", **HTML}}, True)], ids=["none", "another", "another, unmarked", "empty", "more rows than the volume", "fewer texts than the volume", "a row that no volume has"])
def test_a_copy_that_may_be_another_book_is_not_used(site, copies, published):
    i = site.add(1, "Overlord, Vol. 4", [None, "One.", "Two."], copies=copies, published=published)
    site.add(2, "Overlord, Vol. 5")
    page = read(site, i)
    assert lines(page) == ["One.", "* * *", "Two."] and all(b[0] == "p" for b in page.blocks)
    assert "plain text" in page.remarks[0]


def test_a_part_that_the_copy_has_without_its_text(site):
    i = site.add(1, "Overlord, Vol. 4", ["One.", "Two.", "Three.", None],
                 copies={MIRROR: {1: "<p>One, copied.</p>", 2: "<div> </div>", 3: HTML[1], 4: HTML[1]}})
    src, s, (row,) = opened(site, i)
    page = asked_again(src, s, row, site)
    assert lines(page) == ["One, copied.", "* * *", "Two.", "Three."] and page.parts == 3
    assert [b[0] for b in page.blocks] == ["p", "p", "p", "img", "p", "img"]
    assert page.remarks == ["of 2 of its 3 parts only the plain text is to be had: pictures, italics and scene breaks are missing"]


def test_an_empty_part_of_the_copy_is_replaced_at_once(site):
    i = site.add(1, "Overlord, Vol. 4", ["One.", "Two."], copies={MIRROR: {1: "<p>One, copied.</p>", 2: "<div> </div>"}})
    assert lines(read(site, i)) == ["One, copied.", "* * *", "Two."]


def test_a_row_that_the_copy_lacks_comes_as_plain_text(site):
    i = site.add(1, "Overlord, Vol. 4", ["One.", "Two.", "Three.", None],
                 copies={MIRROR: {1: "<p>One, <i>indeed</i>.</p>", 3: "<p>Three, copied.</p>", 4: HTML[1]}})
    page = read(site, i)
    assert lines(page) == ["One, indeed.", "* * *", "Two.", "Three, copied."]
    assert page.remarks == ["of 1 of its 3 parts only the plain text is to be had: pictures, italics and scene breaks are missing"]


def test_the_copy_knows_which_rows_of_a_mixed_volume_are_its_own(site):
    rows = [f"Plain {n}." for n in range(1, 7)]
    i = site.add(1, "Overlord, Vol. 4", rows, ["Chapter 1", "Chapter 2", "Other", "Chapter 12", "Other", "Chapter 6"],
                 copies={MIRROR: {1: "<p>One.</p>", 2: "<p>Two.</p>", 3: "<p>Three.</p>"}})
    page = read(site, i)
    assert lines(page) == ["One.", "Two.", "Three."] and page.parts == 3
    assert page.remarks == ['the site has mixed parts of something else into it. 3 were left out: "Chapter 12", "Other", "Chapter 6"']


def test_an_answer_for_something_else_is_refused(site):
    i = site.add(1, "Overlord, Vol. 4", [None, PLAIN, PLAIN], copies={MIRROR: HTML})
    other = site.add(2, "A Serial")

    def swapped(old, new):
        return Net(lambda url, headers=None: site(url.replace(old, new)))
    src, s, (row,) = opened(site, i)
    with pytest.raises(BadBody, match="another part"):
        src.text(s, row, swapped("chapters/3", "chapters/2"))
    src, s, rows = opened(site, other)
    with pytest.raises(BadBody):
        src.text(s, rows[1], swapped(other, i))
    with pytest.raises(BadBody):
        NovelArchive().series(link(other), swapped(other, i))
    site.novels[other]["total_chapters"] = "4"
    with pytest.raises(BadBody, match="incomplete"):
        opened(site, other)


def test_the_copy_is_not_given_up_for_a_passing_failure(site):
    i = site.add(1, "Overlord, Vol. 4", [None, PLAIN, PLAIN], copies={MIRROR: HTML})
    for end in ("/sources", f"{MIRROR}/chapters", "chapters/2"):
        src, s, (row,) = opened(site, i)
        site.down = {end: 1}
        with pytest.raises(SourceError, match="503"):
            src.text(s, row, site.net())
        assert not src.text(s, row, site.net()).remarks, "complete at the second ask"


def test_a_row_of_the_copy_that_is_gone_by_now(site):
    i = site.add(1, "Overlord, Vol. 4", [None, "One.", "Two."], copies={MIRROR: {1: HTML[1], 2: "<p>One, copied.</p>", 3: None}})
    assert lines(read(site, i)) == ["One, copied.", "* * *", "Two."]


def test_an_answer_that_is_no_list_of_copies(site):
    i = site.add(1, "Overlord, Vol. 4")
    src, s, (row,) = opened(site, i)

    def request(url, headers=None):
        return Answer({"error": "odd"}) if url.endswith("/sources") else site(url)
    with pytest.raises(BadBody):
        src.text(s, row, Net(request))


# -- a row without a text against a novel that is gone ------------------------------------------------------

def test_a_novel_taken_away_is_not_taken_for_empty_rows(site, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(N, "_now", lambda: now[0])
    i = site.add(1, "A Serial", ["One.", None, None], published=False)
    src, s, rows = opened(site, i)
    site.asked.clear()
    with pytest.raises(Empty):
        src.text(s, rows[1], site.net())
    assert len(site.asked) == 1, "it answered just now"
    now[0] += 3600
    with pytest.raises(Empty):
        src.text(s, rows[1], site.net())
    assert len(site.asked) == 3
    del site.novels[i]
    now[0] += 3600
    with pytest.raises(Gone):
        src.text(s, rows[2], site.net())


# -- search ------------------------------------------------------------------------------------------------------

def test_the_recorded_search_answer():
    answer = Answer(fixture("search_volumes"))
    found = NovelArchive().search("Overlord", Net(lambda url, headers=None: answer))
    assert [(h.title, h.form, h.count, h.ai) for h in found] == [("Overlord", LIGHT, 3, False), ("Overlord: The Undead King", UNKNOWN, 181, True)]


def test_a_hit_of_volumes(site):
    site.add(0x50, "Overlord Wizard", author="Unknown", published=False, names=["A", "B", "C"], associated_names=["\u9738\u4f53"])
    site.overlord(2, 1)
    site.add(0x60, "Crimson Overlord", published=False, release_status="ongoing")
    wizard, o, crimson = NovelArchive().search("overlord", site.net())
    assert (o.title, o.form, o.count, o.authors, o.status) == ("Overlord", LIGHT, 2, ["Kugane Maruyama", "so-bin"], None)
    assert o.url == link(f"{1:024x}") + "#volumes=overlord" and o.cover.startswith(f"{SITE}/api/novels/{1:024x}/cover?w=640")
    assert (wizard.title, wizard.count, wizard.authors, wizard.alt_titles) == ("Overlord Wizard", 2, [], ["\u9738\u4f53"])
    assert (crimson.form, crimson.status.lower(), crimson.url) == (UNKNOWN, "ongoing", link(f"{0x60:024x}"))
    assert len(site.asked) == 1


def test_a_hit_for_a_volume_that_may_be_anybodys_is_the_entry(site):
    site.add(1, "My First Book, Vol. 1", author="A. Nother", published=False)
    (h,) = NovelArchive().search("my first book", site.net())
    assert (h.title, h.form, h.count, h.url) == ("My First Book, Vol. 1", UNKNOWN, 2, link(f"{1:024x}"))


def test_a_series_found_in_part_is_completed(site):
    site.overlord(1, 2, 4)
    (h,) = NovelArchive().search("Overlord, Vol. 4", site.net())
    assert (h.title, h.count) == ("Overlord", 3)
    assert searches(site) == ["Overlord, Vol. 4", "Overlord, Vol.", "Overlord, Volume"]


def test_no_search_is_made_twice(site):
    site.overlord(1, 2)
    assert NovelArchive().search("overlord vol", site.net())[0].count == 2
    assert searches(site) == ["overlord vol", "Overlord, Volume"]


def test_a_search_that_was_cut_asks_for_the_volumes(site):
    for n in range(20, 23):
        site.add(n, f"Overlord Number {n}", published=False)
    site.overlord(1, 2, 4)
    site.per_page = 3
    found = NovelArchive().search("overlord", site.net())
    assert [h.count for h in found if h.form == LIGHT] == [3] and len(site.asked) == 3


def test_what_was_found_survives_a_second_search_that_fails(site, monkeypatch):
    site.overlord(1, 2, 4)
    site.down = {"search=Overlord%2C+Vol.&per_page=100&page=1&ai_generated=exclude": 9}
    assert [h.count for h in NovelArchive().search("Overlord, Vol. 4", site.net())] == [1]
    now = iter(range(0, 1000, 10))
    monkeypatch.setattr(N, "_now", lambda: next(now))
    site.down = {}
    site.asked.clear()
    assert [h.count for h in NovelArchive().search("Overlord, Vol. 4", site.net())] == [1]
    assert len(site.asked) == 1, "no time left for another"


def test_a_query_without_its_apostrophes(site):
    site.add(1, "So I\u2019m a Spider, So What?, Vol. 1")
    site.add(2, "So I\u2019m a Spider, So What?, Vol. 2")
    site.add(3, "So a Spider So Sad", published=False)
    assert [(h.title, h.count) for h in NovelArchive().search("so im a spider so what", site.net())] == [("So I\u2019m a Spider, So What?", 2)]
    assert NovelArchive().search("so its a spider so what", site.net()) == [], "every word of the query has to be there"
    site.asked.clear()
    assert NovelArchive().search("im", site.net()) == [] and len(site.asked) == 1, "nothing is left to search for"


@pytest.mark.parametrize("query", ["konosuba light novel", "KonoSuba LN", "konosuba (Light Novel)", "konosuba light novel vol 2", "konosuba vol 2 ln"])
def test_a_query_that_names_the_version(site, query):
    """The titles do not say it, or only some of them."""
    site.add(1, "KonoSuba (Light Novel) Vol. 1")
    site.overlord(9)
    for n in (2, 3):
        site.add(n, f"KonoSuba, Vol. {n}")
    assert [(h.title, h.count) for h in NovelArchive().search(query, site.net())] == [("KonoSuba", 3)]
