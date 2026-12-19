"""novels/sources/asura.py held to the contract of every novel source, and what is its own.
tests/fixtures/novels/asura/ has pages of 2026-12-19, cut to the parts that hold data: ids,
slugs, numbers, locks, asterisks and the lines around a chapter are real, all sentences and
synopses are filler, and so are the chapters' titles, except where they are the novel's name.
"""
from __future__ import annotations

import io
import json
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from PIL import Image

from novels import clean
from novels import search as S
from novels.sources import UNKNOWN, BadBody, Gone, Locked, SourceError
from novels.sources.asura import AsuraNovels, _other_titles
from tests.novel_site_contract import Answer, NovelSiteContract

FIXTURES = Path(__file__).parent / "fixtures" / "novels" / "asura"
SITE = "https://asurascans.com"
DEMON = "the-heavenly-demon-wrecks-the-tower"
NAME = "The Heavenly Demon Wrecks the Tower"


def page(name):
    return (FIXTURES / f"{name}.html").read_text("utf-8")


def astro(value):
    if isinstance(value, list):
        return [1, [astro(v) for v in value]]
    return [0, {k: astro(v) for k, v in value.items()} if isinstance(value, dict) else value]


def island(name, data):
    props = escape(json.dumps({k: astro(v) for k, v in data.items()}, ensure_ascii=False))
    return f'<astro-island uid="x" component-url="/_astro/{name}.D3darQbf.js" props="{props}" ssr await-children></astro-island>'


def chapter(sid, html=None, **more):
    html = html or f"<p>{'=' * 47}</p>\n<p>The first line of {sid}.</p>\n<p>The last line of {sid}.</p>"
    return island("SiteMenu", {"paragraphs": ["menu"]}) + island("NovelReader", {
        "chapterId": sid, "paragraphs": [html], "isLocked": False, "shardCost": 0, **more})


def series(*rows, slug="x", name="A Tale", **more):
    """A series page; rows: (id, number, title, free)."""
    rows = [dict(zip(("id", "number", "title", "free"), r)) for r in rows]
    return (f'<meta name="asura-url-token" content="0badf00d"><h1>{name}</h1>'
            + island("NovelChapterList", {"chapters": rows, "novelSlug": slug, "totalChapters": len(rows), **more}))


def net(reply):
    return NovelSiteContract.net(None, lambda url: r if isinstance(r := reply(url), Answer) else Answer(r))


READERS = {"39458": "chapter_episode_line_first", "1103": "chapter_emphasis_inside", "5362": "chapter_no_start_line",
           "18284": "chapter_next_episode_line_last", "18344": "chapter_locked"}


class TestAsura(NovelSiteContract):
    site = "asura"
    links = {
        f"{SITE}/novels/{DEMON}-a2cee785": DEMON, f"{SITE}/novels/{DEMON}": DEMON, f"{SITE}/novels/{DEMON}-0badf00d/": DEMON,
        "http://www.asurascans.com/novels/The-Heavenly-Demon-Wrecks-the-Tower-A2CEE785?x=1#top": DEMON,
        f"https://asuracomic.net/novels/{DEMON}-a2cee785/chapter/106": DEMON, f"{SITE}/novels/{DEMON}/chapter/05": DEMON}
    foreign = (f"{SITE}/novels/no-such-novel-a2cee785", f"{SITE}/novels/-a2cee785", f"{SITE}/novels/%C3%A9t%C3%A9", f"{SITE}/novels")
    labels = ("Chapter 0", "Chapter 1", "Chapter 2", "Chapter 106", "Chapter 107", "Chapter 158")
    locked = ("Chapter 107", "Chapter 158")
    texts = {
        "39458": ("stood near a wooden door, while.", "on the long road, the quiet lamp stood, near a wooden door.", 64),
        "1103": ("\u201clamp.\u201d", "on the long road the quiet. lamp stood near a wooden door, while rain fell on the long. road the quiet lamp stood near a "
                 "wooden door while rain fell, on the long road the quiet lamp. stood near a wooden door while rain fell on the long. road the quiet "
                 "lamp stood. near a wooden door while rain fell on the long, road the quiet lamp stood near a wooden door. while rain fell on the long.", 258),
        "5362": ("quiet lamp-stood near a wooden door while rain fell on the long road the quiet lamp stood near a wooden door while rain fell. on the "
                 "long road the quiet lamp stood near a \u2014 wooden door while rain fell on the long road the quiet lamp, stood near a wooden. door "
                 "while rain fell-on the, long road the quiet lamp stood near, a wooden door while rain fell.",
                 "[wooden! door while rain fell on. the long road the quiet\u2026]", 135),
        "18284": ("lamp stood near a. wooden door, while rain fell on the long road.", "Absolute Regression, Episode 455", 77)}  # of another novel
    failures = {"gone": Gone, "novel": BadBody, "18344": Locked, "other": BadBody, "theirs": BadBody, "hollow": BadBody, "unsaid": BadBody,
                "shape": BadBody, "broken": BadBody, "down": SourceError}
    query = "murim login"
    hits = (("Murim Login", 602, False),)
    added = "Chapter 107"

    def is_text(self, url):
        return "/chapter/" in url

    def reply(self, url):
        u = urlsplit(url)
        if u.hostname == "cdn.asurascans.com":
            buf = io.BytesIO()
            Image.new("RGB", (60, 90), "teal").save(buf, "WEBP")
            return Answer(buf.getvalue(), kind="image/webp")
        assert u.hostname == "asurascans.com" and u.path.startswith("/novels")
        if u.path == "/novels":
            return Answer(page("novels"), kind="text/html")
        # Any token leads on to today's address, but capital letters lead to no novel.
        slug, _, sid = u.path.removeprefix("/novels/").partition("/chapter/")
        if slug not in (DEMON, f"{DEMON}-a2cee785"):
            return Answer('<link rel="canonical" href="https://asurascans.com/ebooks">' + island("NovelStore", {}))
        own = page("series_titled_like_the_novel")
        if self.grown:
            one = "39459],&quot;number&quot;:[0,107],&quot;title&quot;:[0,&quot;" + NAME + "&quot;],&quot;date&quot;:[0,&quot;2w ago&quot;],&quot;free&quot;:[0,"
            assert one + "false" in own
            own = own.replace(one + "false", one + "true")
        if not sid:
            return Answer(own)
        sid = {"0": "39352", "1": "39353", "2": "39354", "106": "39458", "107": "39459"}.get(sid, sid)
        return {"gone": Answer(own), "novel": Answer(island("NovelStore", {})), "other": Answer(chapter("1")),
                "theirs": Answer(chapter("1", paragraphs=[], isLocked=True, shardCost=100)), "hollow": Answer(chapter(sid, paragraphs=[])),
                "unsaid": Answer(chapter(sid, isLocked=None)), "shape": Answer(chapter(sid, paragraphs="<p>Text.</p>")),
                "broken": Answer(chapter(sid).replace("&quot;", "'")), "down": Answer("busy", 503),
                }.get(sid) or Answer(page(READERS[sid]) if sid in READERS else chapter(sid))

    def test_details(self):
        s = self.read()[1]
        assert (s.title, s.form, s.authors, s.status, s.url) == (NAME, UNKNOWN, ["Yeombi"], "Ongoing", f"{SITE}/novels/{DEMON}")
        assert s.description == ("The quiet lamp stood near a wooden door while rain fell on the long road the.\n\n"
                                 "Near a wooden door while rain fell on.")
        assert s.tags == ["Action", "Adventure", "Fantasy", "Martial Arts", "Mystery", "Tower"], "said twice on the page"
        assert s.cover == f"https://cdn.asurascans.com/asura-images/covers/{DEMON}.e68abd.webp"

    def test_what_is_asked_for(self):
        asked = []

        def reply(url):
            asked.append(url.removeprefix(SITE))
            return self.reply(url)
        src, n = AsuraNovels(), self.net(reply)
        s = src.series(f"{SITE}/novels/{DEMON}-0badf00d/chapter/5", n)
        rows = src.units(s, "", n)
        for r in rows[:2]:
            src.text(s, r, n)
        # The number is the address, and today's token saves a redirect for each chapter.
        assert asked == [f"/novels/{DEMON}", *(f"/novels/{DEMON}-a2cee785/chapter/{x}" for x in (0, 1))]

    def test_a_link_that_cannot_be_a_novel_costs_no_request(self):
        for link in (f"{SITE}/novels", f"{SITE}/novels/-a2cee785", f"{SITE}/comics/novels/x"):
            with pytest.raises(SourceError, match="not a link to a novel"):
                AsuraNovels().series(link, self.net(lambda url: pytest.fail(url)))


# -- the list ------------------------------------------------------------------------------

def listed(html, slug="x"):
    src = AsuraNovels()
    s = src.series(f"{SITE}/novels/{slug}", net(lambda url: html))
    return s, src.units(s, "", None)


def test_replaced_rows_have_their_new_ids_and_old_numbers():
    s, rows = listed(page("series_replaced_ids"), "shadow-slave")
    assert [(r["sid"], r["label"]) for r in rows][1:4] == [
        ("5363", "Chapter 2: Filler Title (3)"), ("9451", "Chapter 3: Filler Title (1)"), ("5365", "Chapter 4: Filler Title (2)")]
    assert s.extra["numbers"]["9451"] == "3" and s.editions[0].locked == 0


def test_rows_without_titles_are_called_by_their_number_also_from_0():
    s, rows = listed(page("series_untitled_from_zero"), "murim-login")
    assert [r["label"] for r in rows] == [f"Chapter {n}" for n in (0, 1, 2, 530, 531, 532, 600, 601)]
    assert [r["state"] for r in rows] == ["open"] * 5 + ["locked"] * 3 and s.editions[0].locked == 3


def test_labels():
    rows = [(1, 1, "A  Tale\n", True), (2, 2, " Rest &  Tea", True), (3, 3.5, None, True), (4, 4.0, "A Tale of Tea", True), (5, 5, "a tale!", True)]
    assert [r["label"] for r in listed(series(*rows))[1]] == ["Chapter 1", "Chapter 2: Rest & Tea", "Chapter 3.5", "Chapter 4: A Tale of Tea", "Chapter 5"]


def test_a_renamed_novel_keeps_the_names_of_its_chapters():
    """Its slug stays, and so do the old name in the rows and in the lines around a text."""
    rows = [(1, 1, "The Reader\u2019s Tale", True), (2, 2, "The Tale of a Reader", True), (3, 3, "Reader", True)]
    html = series(*rows, slug="the-reader-s-tale", name="The Tale of a Reader")
    s, got = listed(html, "the-reader-s-tale")
    assert [r["label"] for r in got] == ["Chapter 1", "Chapter 2", "Chapter 3: Reader"]
    for line, gone in (("The Reader's Tale, Episode 2", True), ("The Tale of a Reader, Episode 2", True), ("Reader, Episode 2", False)):
        p = AsuraNovels().text(s, got[0], net(lambda url: chapter("1", f"<p>One.</p><p>{line}</p>")))
        assert [b[2] for b in p.blocks] == (["One."] if gone else ["One.", line])


def test_only_a_row_that_says_it_is_free_is_open():
    rows = [(1, 1, "", True), (2, 2, "", False), (3, 3, "", None), (4, 4, "")]
    assert [r["state"] for r in listed(series(*rows))[1]] == ["open", "locked", "locked", "locked"]


@pytest.mark.parametrize("html,kind,match", [
    (series((1, 1, "", True), totalChapters=2), SourceError, "not whole"),
    (series((1, 1, "", True), (1, 2, "", True)), SourceError, "not whole"),
    (series((1, None, "", True)), BadBody, "as expected"), (series((1,)), BadBody, "as expected"),
    (series((1, 1, "", True), slug="y"), SourceError, r"another novel \(y\)"),
    (series((1, 1, "", True), name=""), BadBody, "as expected"),
    ('<link rel="canonical" href="https://asurascans.com/novels/x-a2cee785">', BadBody, "as expected"),
    ("", BadBody, "as expected"), ("<html><title>Back in a moment</title></html>", BadBody, "as expected"),
    ('<link rel="canonical" href="https://asurascans.com/ebooks">', Gone, "does not have this novel")])
def test_a_list_that_cannot_be_trusted_is_refused(html, kind, match):
    with pytest.raises(kind, match=match):
        listed(html)


def test_the_engine_may_write_into_the_rows():
    s, rows = listed(series((1, 1, "", True)))
    rows[0]["label"] = "Mine"
    assert AsuraNovels().units(s, "", None)[0]["label"] == "Chapter 1"


def test_a_novel_without_chapters_yet():
    s, rows = listed(series())
    assert rows == [] and s.editions == []


# -- a text --------------------------------------------------------------------------------

def read(html, label="Chapter 5", name="A Tale", **more):
    """(page, its lines after cleaning) of chapter 5."""
    rows = [(7, 5, "", True), (8, 6, "", True), (9, 7, "", True)]
    src, n = AsuraNovels(), net(lambda url: chapter("7", html, **more) if url.endswith("/chapter/5") else series(*rows, name=name))
    s = src.series(f"{SITE}/novels/x", n)
    got = src.text(s, src.units(s, "", n)[0], n)
    return got, [b[2] for b in clean.clean(got.blocks, label, rules=src.rules)[0]]


@pytest.mark.parametrize("line,text,italic", [
    ("*CRASH!*", "CRASH!", ["CRASH!"]), ("*&#39;Why?&#39;* He ran. *Why*...", "'Why?' He ran. Why...", ["'Why?'", "Why"]),
    ("(*sigh*) \u201c*No*,\u201d", "(sigh) \u201cNo,\u201d", ["sigh", "No"]), ("*a b* or *c*", "a b or c", ["a b", "c"]),
    ("*&#39;Haa... &#39; *", "'Haa... '", ["'Haa... '"]), ("*What the f*ck!*", "What the f*ck!", ["What the f*ck!"]),
    ("Ah, f*ck. Oh, sh*t.", "Ah, f*ck. Oh, sh*t.", []), ("*&#39;Hmm, but...&#39;", "*'Hmm, but...'", []), ("f*ck that b*", "f*ck that b*", []), ("*Oh sh*t", "*Oh sh*t", []), ("Oh sh** *now*", "Oh sh** now", ["now"]),
    ("*&#39;Hmm, he said, *really*", "*'Hmm, he said, really", ["really"]), ("2 * 3 * 4", "2 * 3 * 4", []), ("**Bold**", "**Bold**", []),
    ("**** you, b****", "**** you, b****", []), ("&lt;*Name*&gt; &amp;lt;", "<Name> &lt;", ["Name"])])
def test_asterisks_are_italics_only_in_pairs(line, text, italic):
    (block,) = read(f"<p>{line}</p>")[0].blocks
    assert block[2] == text and [text[a:b] for a, b, style in block[3] if style == "i"] == italic


def test_a_pair_does_not_reach_over_paragraphs():
    got = read("<p>*&#39;One.</p><p>Two.&#39;*</p>")[0]
    assert [b[2:] for b in got.blocks] == [["*'One.", []], ["Two.'*", []]]


@pytest.mark.parametrize("line", ["*~*~*", "*-*-*", "*\u2014*", "*\u2022*\u2022*"])
def test_a_line_of_ornaments_keeps_its_asterisks(line):
    assert read(f"<p>{line}</p>")[0].blocks == [["p", "break", line, []]]


def test_scenes_break_and_silence_is_speech():
    html = "".join(f"<p>{x}</p>\n" for x in ("One.", "* * *", "***", "\uff0a\uff0a\uff0a", "\u25cf \u25cf \u25cf", "\u2015" * 10, "...", '"..."', "?", "* * *"))
    assert [b[1] for b in read(html)[0].blocks] == ["", *["break"] * 5, "", "", "", "break"]


RULER = f"<p>{'=' * 47}</p>\n"


@pytest.mark.parametrize("html,want,gone", [
    (f"{RULER}<p>Episode 5</p><p>One.</p>", ["One."], [["title", "Episode 5"]]),
    (f"{RULER}<p>Episode 6</p><p>One.</p>", ["Episode 6", "One."], []), ("<p>Episode 5</p><p>One.</p>", ["Episode 5", "One."], []),
    (f"{RULER}<p>4</p><p>Episode 5</p>", ["4", "Episode 5"], []),
    (f"{RULER}<p>One.</p><p>A Tale, Episode 6</p>", ["One."], [["site line", "A Tale, Episode 6"]]),
    ("<p>A Tale, Episode 6</p><p>One.</p>", ["A Tale, Episode 6", "One."], []),
    ("<p>One.</p><p>I read A Tale, Episode 6</p>", ["One.", "I read A Tale, Episode 6"], []),
    (f"<p>One.</p>{RULER}<p>Two.</p>", ["One.", "=" * 47, "Two."], [])])
def test_only_what_stands_around_a_chapter_goes(html, want, gone):
    got, lines = read(html)
    assert lines == want and got.removed == gone


def test_a_title_behind_the_ruler_is_found_by_the_cleaner():
    html = f"{RULER}<p>Battle King (5)</p><p>One.</p>"
    got, lines = read(html, "Chapter 5: Battle King (5)")
    assert [b[2] for b in got.blocks] == ["Battle King (5)", "One."] and lines == ["One."]


def test_the_name_of_a_novel_is_no_pattern():
    assert read("<p>One.</p><p>A (T)ale?, Episode 6</p>", name="A (T)ale?")[1] == ["One."]


@pytest.mark.parametrize("more,kind", [
    ({"isLocked": True, "shardCost": 100, "paragraphs": []}, Locked), ({"isLocked": True}, Locked), ({"shardCost": 100}, Locked),
    ({"isLocked": None}, BadBody), ({"paragraphs": []}, BadBody), ({"paragraphs": ["<p></p>"]}, None), ({"paragraphs": None}, BadBody),
    ({"paragraphs": ["no tag"]}, BadBody)])
def test_what_is_no_chapter(more, kind):
    if kind is None:
        assert read(None, **more)[0].blocks == [], "novels/run.py _whole refuses it"
        return
    with pytest.raises(kind):
        read(None, **more)


# -- the word count ------------------------------------------------------------------------

def counted(sids, catalogue):
    """([(stated, received)], how often /novels was asked for) of a novel with five chapters, the last one locked."""
    asked = []

    def reply(url):
        if url == f"{SITE}/novels":
            asked.append(url)
            return catalogue
        n = url.rpartition("/chapter/")[2]
        return chapter(f"c{n}", f"{RULER}<p>*One* &lt;two&gt;</p><p>three.</p>") if "/chapter/" in url else series(
            *((f"c{n}", n, "", n < 5) for n in range(1, 6)))
    src, n = AsuraNovels(), net(reply)
    s = src.series(f"{SITE}/novels/x", n)
    got = [src.text(s, r, n) for r in src.units(s, "", n) if r["sid"] in sids]
    return [(p.stated, p.received) for p in got], len(asked)


HERO = island("NovelHomeHero", {"initialItems": [{"slug": "y"}, {"slug": "x", "recent_chapters": [
    {"id": "c5", "word_count": 9}, {"id": "c4", "word_count": 4}, {"id": "c3", "word_count": 5}, {"id": "c2", "word_count": None}]}]})


def test_the_newest_open_chapters_are_held_against_the_count_of_the_site():
    assert counted(("c1", "c2"), HERO) == ([(None, 4)] * 2, 0), "it has none for them, so nothing is asked"
    assert counted(("c3", "c4"), HERO) == ([(5, 4), (4, 4)], 1), "the line of = is a word for it"


@pytest.mark.parametrize("catalogue", [Answer("busy", 503), Answer("<html>"), island("NovelHomeHero", {"initialItems": []}),
                                       island("NovelHomeHero", {"initialItems": [{"recent_chapters": ["c4"]}]}),
                                       island("NovelHomeHero", {"initialItems": [{"recent_chapters": 4}]})])
def test_a_count_that_is_not_to_be_had_costs_no_chapter(catalogue):
    assert counted(("c3", "c4"), catalogue) == ([(None, 4)] * 2, 1), "and it is asked for once"


# -- the search ----------------------------------------------------------------------------

def found(query, *novels, reply=None):
    html = island("NovelHomeHero", {"initialItems": [{"chapter_count": 9, **n} for n in novels]}) if novels else page("novels")
    return AsuraNovels().search(query, net(reply or (lambda url: html)))


def test_a_hit_and_its_locked_chapters():
    h = found("murim login")[0]
    assert (h.url, h.status, h.authors, h.form, h.ai) == (f"{SITE}/novels/murim-login", "Ongoing", ["Zerobic"], UNKNOWN, False)
    assert (h.count, h.locked) == (602, 70) and h.cover == "https://cdn.asurascans.com/asura-images/covers/murim-login.caf919.webp"
    assert h.description.startswith("Quiet lamp stood near a wooden door while rain fell on the long road.\n\nQuiet lamp")
    assert [(x.count, x.locked) for x in (found("imperialist") + found("shadow slave"))] == [(194, 55), (3241, 0)]


@pytest.mark.parametrize("newest,locked", [
    ([], 0), (None, 0), ([(9, False), (8, False)], 0), ([(9, True), (8, True), (4, False), (3, False)], 5),
    ([(9, True), (8, True)], 9), ([(0, False)], 0), ([(1, True), (0, False)], 1), ([(8, True), (9, False)], 1)])
def test_locked_chapters_are_counted_from_the_newest_ones(newest, locked):
    recent = newest and [{"number": n, "is_locked": shut} for n, shut in newest]
    assert found("a tale", {"slug": "x", "title": "A Tale", "recent_chapters": recent})[0].locked == locked


@pytest.mark.parametrize("query,want", [
    ("Shadow Slave", ["Shadow Slave"]), ("shadow slave, vol. 3", ["Shadow Slave"]), ("shado slave", ["Shadow Slave"]),
    ("SS", ["Shadow Slave"]), ("murim", ["Murim Login"]), ("login murim", ["Murim Login"]), ("murimlogin", ["Murim Login"]),
    ("\ub85c\uadf8\uc778", ["Murim Login"]), ("\u767b\u5f55", ["Murim Login"]), ("Murime giris", ["Murim Login"]), ("gin", []),
    ("reluctant imperialist", ["Forced to Become an Imperialist"]), ("a", []), ("!", []), ("overlord", [])])
def test_what_a_query_finds(query, want):
    assert [h.title for h in found(query)] == want


def test_titles_come_before_other_titles_and_the_closer_ones_first():
    novels = [{"slug": "a", "title": "One", "alternative_titles": "Youngest Son"}, {"slug": "b", "title": "The Swordmaster\u2019s Youngest Son"},
              {"slug": "c", "title": "Youngest Son"}, {"slug": "d", "title": "Gone Youngest Son", "chapter_count": 0},
              {"slug": "e", "title": "E", "alternative_titles": "T1 \u2022 T2, or 2 \u2022 T3 \u2022 T4 \u2022 T5 \u2022 T6 \u2022 My Youngest Son"}]
    hits = found("youngest son", *novels)
    assert [h.url[-1] for h in hits] == ["c", "b", "a", "e"]
    assert hits[-1].alt_titles == ["My Youngest Son", "T1", "T2, or 2", "T3", "T4", "T5"], "the one that was meant is among them"
    assert [h.url[-1] for h in found("swordmasters youngest", *novels)] == ["b"]


@pytest.mark.parametrize("value,want", [
    ("A \u2022 B, C \u2022 D/E", ["A", "B, C", "D/E"]), ("A One/ B, C /\uac00", ["A One", "B, C", "\uac00"]), ("A, B", ["A", "B"]),
    ("A B C", ["A B C"]), ("", []), (None, [])])
def test_other_titles(value, want):
    assert _other_titles(value) == want


def test_a_search_is_one_request_and_claims_no_check_of_the_words():
    asked = []

    def reply(url):
        asked.append(url)
        return page("novels")
    (hit,), errors = S.search("murim login", [(AsuraNovels(), net(reply))], 5)
    assert asked == [f"{SITE}/novels"] and not errors
    assert hit["probe"] == {"sampled": 0, "missing": None, "checkable": False} and "70 locked" in hit["lacks"] and "keeps italics" in hit["why"]


def test_a_page_without_the_list_is_no_empty_result():
    for html in (island("TrendingSection", {"items": [{"slug": "x"}]}), island("NovelHomeHero", {"initialItems": []}),
                 island("NovelHomeHero", {"initialItems": ["x"]}), island("NovelHomeHero", {})):
        with pytest.raises(SourceError):
            found("x", reply=lambda url: html)
