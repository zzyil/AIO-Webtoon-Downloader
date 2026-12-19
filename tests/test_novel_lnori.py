"""novels/sources/lnori.py held to the contract of every novel source, and what is its own.
tests/fixtures/novels/lnori/ has pages with the site's markup of 2026-12-19, cut to a few
elements; ids, addresses and class names are real, all sentences are filler.
"""
from __future__ import annotations

import io
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from PIL import Image

from novels import text as T
from novels.sources import LIGHT, BadBody, Gone, SourceError
from novels.sources.lnori import Lnori, _labels, _soup, _volume
from tests.novel_site_contract import Answer, NovelSiteContract

FIXTURES = Path(__file__).parent / "fixtures" / "novels" / "lnori"
SERIES = "https://lnori.com/series/4557/classroom-of-the-elite"


def page(name):
    return (FIXTURES / name).read_text("utf-8")


def volume(sid, body=None, toc=""):
    """A volume's page; `body`: what stands in its article."""
    body = body or (f'<section class="chapter" id="page01"><p>The first line of {sid}.</p></section><hr class="chapter-separator">'
                    f'<section class="chapter" id="page02"><p>The last line of {sid}.</p></section>')
    return (f'<html><head><script type="application/ld+json">{{"@type":"Book","id":"{sid}"}}</script></head><body>'
            f'<ul id="toc-list">{toc}</ul><article class="content-body">{body}</article></body></html>')


class TestLnori(NovelSiteContract):
    site = "lnori"
    links = {SERIES: "4557", "https://www.lnori.com/series/4557/classroom-of-the-elite/": "4557",
             "https://lnori.com/series/4557": "4557", "https://lnori.com/series/4557/its-old-name?x=1": "4557",
             "https://lnori.com/book/14966/classroom-of-the-elite-vol-1#page04": "4557"}
    foreign = ("https://lnori.com/", "https://lnori.com/library", "https://lnori.com/genre/drama", "https://lnori.com/series/x/y",
               "https://lnori.com/series/55/another-series", "https://lnori.com/book/14966", "https://lnori.com/book/7/no-series")
    labels = ("Volume 1", "Volume 4.5", "Year 2 Volume 1")
    texts = {"14966": ("Character Gallery", "Bread, tea and small talk.", 36),
             "18466": ("Prologue: The Waste Heat", "Thank you for the tea.", 73),
             "28406": ("The first line of 28406.", "The last line of 28406.", 10)}
    failures = {"gone": Gone, "hollow": BadBody, "cut": BadBody, "nameless": BadBody, "down": SourceError}
    query = "overlord"
    hits = (("Overlord", 16, False), ("The Unimplemented Overlords Have Joined the Party!", 5, False))
    added = "Year 2 Volume 2"

    def is_text(self, url):
        return "/book/" in url

    def reply(self, url):
        u = urlsplit(url)
        if u.hostname in ("img.lnori.com", "cdn.lnori.com"):
            buf = io.BytesIO()
            Image.new("RGB", (60, 90), "teal").save(buf, "JPEG")
            return Answer(buf.getvalue(), kind="image/jpeg")
        assert u.hostname == "lnori.com"
        if u.path == "/library":
            return Answer(page("library.html"))
        if u.path == "/sitemap/sitemap-series.xml":
            return Answer(page("sitemap-series.xml"), kind="application/xml")
        if u.path == "/series/4557/classroom-of-the-elite":
            html = page("series.html")
            if self.grown:
                html = html.replace("}]}</script>", '},{"@type":"Book","name":"Volume 2","url":"https://lnori.com/book/29488/classroom-of-the-elite-year-2-vol-2"}]}</script>')
                html = html.replace("</section></main>", '<article class="card" data-id="29488"></article></section></main>')
            return Answer(html)
        sid = u.path.split("/")[2] if u.path.startswith("/book/") else ""
        if sid in ("14966", "18466", "28406", "29488") and not "".join(u.path.split("/")[3:]):
            return Answer("404 - Lnori", 404)  # no slug
        return {"14966": Answer(page("volume_styles.html")), "18466": Answer(page("volume_classes.html")),
                "28406": Answer(volume("28406")), "29488": Answer(volume("29488")), "7": Answer(volume("7")),
                "hollow": Answer(volume("hollow", "<p>No section.</p>")),
                "cut": Answer(volume("cut", toc='<li><a href="#page01">One</a></li><li><a href="#page09">Nine</a></li>')),
                "nameless": Answer("<article class='content-body'><section class='chapter' id='page01'><p>Text.</p></section></article>"),
                "down": Answer("busy", 503)}.get(sid, Answer("404 - Lnori", 404))

    def test_details(self):
        s = self.read()[1]
        assert (s.title, s.form, s.authors, s.url, s.status) == ("Classroom of the Elite", LIGHT, ["Kinugasa Syougo"], SERIES, None)
        assert (s.description, s.tags) == ("Filler synopsis & its end.", ["drama", "anime tie-in", "school"])
        assert s.cover == "https://cdn.lnori.com/cover/14966.webp", "not the wide preview picture"

    def test_only_a_link_that_does_not_work_costs_more_than_its_page(self):
        asked = []

        def reply(url):
            asked.append(urlsplit(url).path)
            return self.reply(url)
        for link, want in ((SERIES, 1), (f"{SERIES}-x", 3), ("https://lnori.com/series/4557", 2)):
            asked.clear()
            assert Lnori().series(link, self.net(reply)).url == SERIES
            assert len(asked) == want
        asked.clear()
        with pytest.raises(SourceError, match="not a link to a series"):
            Lnori().series("https://lnori.com/library", self.net(reply))
        assert not asked

    def test_a_list_that_is_not_whole_is_refused(self):
        html = page("series.html").replace('<article class="card" data-id="28406">', "<article>")
        with pytest.raises(SourceError, match="incomplete list"):
            Lnori().series(SERIES, self.net(lambda url: Answer(html)))

    @pytest.mark.parametrize("query,first", [
        ("rezero", "Re:ZERO -Starting Life in Another World-"), ("Overlord, Vol. 4", "Overlord"), ("Overlord (Light Novel)", "Overlord"),
        ("classrom of the elite", "Classroom of the Elite"), ("perfect insider", "S&M \u30b7\u30ea\u30fc\u30ba"), ("Maruyama", "Overlord"),
        ("unknown", None), ("elite overlord", None)])
    def test_what_a_query_finds(self, query, first):
        found = Lnori().search(query, self.net())
        assert (found[0].title if found else None) == first

    def test_a_hit(self):
        h = Lnori().search("classroom", self.net())[0]
        assert (h.form, h.count, h.authors, h.year, h.description) == (LIGHT, 30, ["Kinugasa Syougo"], 2015, "Filler synopsis & more...")
        assert (h.url, h.cover) == (SERIES, "https://cdn.lnori.com/cover/14966.webp")
        assert Lnori().search("perfect insider", self.net())[0].alt_titles == ["The Perfect Insider"]
        cat = Lnori().search("i am a cat", self.net())[0]
        assert cat.year is None and cat.authors == [], "9999 and Unknown are how the site says that it does not know"


def blocks(html):
    return T.canon(_volume(_soup(html)))


def lines(html):
    return [(b[0], b[1] if b[0] == "p" else "", b[2]) for b in blocks(html) if b[0] != "img"]


def test_headings_are_those_of_the_contents_and_each_is_said_once():
    heads = [x for k, _kind, x in lines(page("volume_styles.html")) if k == "h"]
    assert heads == ["Character Gallery", "Chapter 1: The Students of D Class", "Postscript"]
    said = lines(page("volume_classes.html"))
    assert [x for k, _kind, x in said if k == "h"] == ["Prologue: The Waste Heat", "Ch. 1 Trial", "Chapter 2: Rest", "AFTERWORD"]
    assert not {"PROLOGUE", "CHAPTER 1", "TRIAL", "CHAPTER 2: REST"} & {x for k, _kind, x in said if k == "p"}
    assert ["p", "", "2", [[0, 1, "b"]]] in blocks(page("volume_classes.html")), "a number is no chapter"


def test_a_scene_breaks_where_the_book_says_so_and_not_where_a_file_ends():
    said = [x for _k, _kind, x in lines(page("volume_classes.html"))]
    assert [said[n - 1:n + 2] for n, x in enumerate(said) if x == "* * *"] == [
        ["The last words of a scene.", "* * *", "The first words of another."]]
    assert "* * *" not in [x for _k, _kind, x in lines(page("volume_styles.html"))]


def test_italics_are_found_in_every_way_they_are_written():
    for name, want in (("volume_styles.html", {"grey cat"}), ("volume_classes.html", {"rattled", "knew", "so", "he"})):
        assert {b[2][m[0]:m[1]] for b in blocks(page(name)) if b[0] == "p" for m in b[3] if m[2] == "i"} == want
    first = next(b for b in blocks(page("volume_styles.html")) if b[0] == "p")
    assert first[2].startswith("The lamp") and not [m for m in first[3] if m[2] == "b"], "a large first letter is not bold"


def test_pictures_and_hidden_addresses():
    got = blocks(page("volume_classes.html"))
    assert [b[1:3] for b in got if b[0] == "img"] == [
        ["https://img.lnori.com/18466-01.jpg", "Cover"], ["https://img.lnori.com/18466-04.jpg", "Ch. 1 Trial"],
        ["https://img.lnori.com/18466-09.jpg", ""]]
    assert "Write to cat@example.com today." in [b[2] for b in got]


def test_two_chapters_with_one_name_stay_two():
    html = volume("1", '<section class="chapter" id="page01"><h2 class="chapter-title">Interlude</h2><p>One.</p></section>'
                       '<section class="chapter" id="page02"><h2 class="chapter-title">Interlude</h2><p>Two.</p></section>',
                  '<li><a href="#page01">Interlude</a></li><li><a href="#page02">Interlude</a></li>')
    assert [x for _k, _kind, x in lines(html)] == ["Interlude", "One.", "Interlude", "Two."]


@pytest.mark.parametrize("title,slug,volumes,want", [
    ("Durarara!!", "durarara", [("Volume 1", "durarara-vol-1-novel"), ("Volume 1", "durarara-sh-vol-1"), ("Side Stories?!", "durarara-side-stories")],
     ["Volume 1", "SH Volume 1", "Side Stories?!"]),
    ("Infinite Dendrogram", "infinite-dendrogram", [("Volume 1", "infinite-dendrogram-volume-1"), ("Volume 1", "infinite-dendrogram-sp-volume-1")],
     ["Volume 1", "SP Volume 1"]),
    ("86--EIGHTY-SIX", "86-eighty-six", [("Volume 2: Run Through the Battlefront (Start)", "86eighty-six-vol-2"),
                                         ("86--EIGHTY-SIX Alter.1: The Reaper", "86eighty-six-alter-vol-1")],
     ["Volume 2: Run Through the Battlefront (Start)", "Alter.1: The Reaper"]),
    ("Ascendance of a Bookworm", "ascendance-of-a-bookworm", [("Ascendance of a Bookworm Part 1: Daughter of a Soldier Volume 1", "x")],
     ["Part 1: Daughter of a Soldier Volume 1"]),
    ("I Am a Cat", "i-am-a-cat", [("I Am a Cat", "i-am-a-cat")], ["I Am a Cat"]),
    ("Goth", "goth", [("Gothic Tales", "gothic-tales")], ["Gothic Tales"])])
def test_the_names_of_volumes(title, slug, volumes, want):
    assert _labels(title, slug, [n for n, _s in volumes], [s for _n, s in volumes]) == want


def test_no_letter_is_lost_but_those_of_repeated_headings():
    for name, again in (("volume_styles.html", "Chapter1:TheStudentsofClassDPostscript"),
                        ("volume_classes.html", "PROLOGUETHEWASTEHEATCHAPTER1TRIALCHAPTER2:REST")):
        html = re.sub(r'<a class="__cf_email__".*?</a>', "cat@example.com", page(name))
        there = re.sub(r"\s", "", _soup(html).select_one("article").get_text())
        ours = re.sub(r"\s", "", "".join(x for _k, _kind, x in lines(html) if x != "* * *"))
        assert sorted(there) == sorted(ours + again), name
