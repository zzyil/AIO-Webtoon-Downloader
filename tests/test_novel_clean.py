"""The cleaner (novels/clean.py): what it takes out of a chapter, and what it must leave.
All text is made up; the marks are those that were met, kept in their own letters.
"""
from __future__ import annotations

import time

import pytest

from novels import clean
from novels import text as T
from novels.sources import Rules
from novels.sources.atsu import AtsuNovels


def p(text, kind="", marks=()):
    return ["p", kind, text, [list(m) for m in marks]]


STORY = [p(f"Sentence {n} of a story that goes on for a good while and says many things.") for n in range(60)]


def cleaned(blocks, title="Chapter 767: The Birth (1)", **kw):
    out, removed, flags = clean.clean(blocks, title, **kw)
    return [b[2] for b in out], removed, flags


@pytest.mark.parametrize("line", ["Chapter 767: The Birth (1)", "<The Birth (1)>", "The Birth (1)"])
def test_the_title_is_not_repeated_in_the_text(line):
    out, removed, _ = cleaned([p(line), *STORY])
    assert out == [b[2] for b in STORY] and removed == [["title", line]]


@pytest.mark.parametrize("lines", [["TCF 767", "<The Birth (1)>"], ["The Birth (1)", "TCF 767"],
                                   ["Chapter 767: The Birth (1)", "TCF 767", "The Birth (1)"]])
def test_a_title_over_several_lines_goes_with_them(lines):
    assert cleaned([*map(p, lines), *STORY])[0] == [b[2] for b in STORY]


@pytest.mark.parametrize("title,lines", [
    ("Chapter 12: Help Me", ["\u201cHelp me!\u201d"]), ("Chapter 12: Run Away", ["Run away!", "Run away!!", "Run away..."]),
    ("Chapter 5: The Trial", ["DAY 5"]), ("Chapter 100: The Dungeon", ["HP 100"]), ("Chapter 3: Rain", ["Rain", "Rain"])])
def test_a_story_that_opens_with_its_title_keeps_its_lines(title, lines):
    out, _removed, _ = cleaned([*map(p, lines), *STORY], title)
    assert out[-len(STORY) - (1 if lines[0] == lines[-1] and len(lines) > 1 else len(lines))] == lines[0]


@pytest.mark.parametrize("line", [
    "He turned to the advanced chapters on sword intent and began to read.",
    "The captain pinned the new posting schedule to the barracks door.",
    "\u201cThe release schedule was moved up,\u201d the producer said.",
    "He typed the address the stalker had sent him, discord.gg/raven, and waited.",
    "T/N: The pun here is on the moon. A longer explanation is on our discord.gg/abc server.",
    "Translator\u2019s note: thank you Anna (patreon.com/x) for checking our Latin."])
def test_a_story_or_a_note_that_sounds_like_a_promo_stays(line):
    out, removed, _ = cleaned([p(line), *STORY, p(line)])
    assert out.count(line) == 2 and not removed


@pytest.mark.parametrize("line", [
    "Support us at patreon.com/abc to read ahead.", "discord.gg/abc", "Posting schedule: every day at 10 GMT",
    "Advanced chapters are available on our website!", "Read the latest chapters at site.com"])
def test_a_promo_goes(line):
    assert cleaned([*STORY, p(line)])[1] == [["promo", line]]


def test_error_pages_and_chapters_called_like_one():
    assert all(map(clean.is_junk_title, ["Error 404 - Page Not Found.", "404", "Page not found", "404 Not Found"]))
    assert not any(map(clean.is_junk_title, ["Chapter 3: Error 404", "", "Page Not Found in the Book", "Chapter 404"]))


def test_page_footers_by_their_numbers():
    foot = " Somebody | uploads.com"
    texts = ["One. 7" + foot, "8" + foot + " starts the page", "cut in the mid9" + foot, "OceanofPDF.com", "In February 2021" + foot,
             "Last." + foot]
    out = clean.clean([p(t) for t in texts], "Volume 1", rules=AtsuNovels.rules, volume=True)[0]
    assert [b[2] for b in out] == ["One.", "starts the page", "cut in the mid", "In February 2021", "Last."]


def test_headings_in_the_notes_at_the_end_are_no_contents():
    bold = lambda t: p(t, marks=[[0, len(t), "b"]])  # noqa: E731
    out = clean.clean([*STORY, bold("Chapter 1: A"), p("note"), bold("Chapter 2: B")], "Volume 1", volume=True)[0]
    assert not [b for b in out if b[0] == "h"]
    out = clean.clean([bold("Chapter 1: A"), *STORY, bold("Chapter 2: B"), *STORY], "Volume 1", volume=True)[0]
    assert len([b for b in out if b[0] == "h"]) == 2


@pytest.mark.parametrize("line", ["Chapter", "TCF 76", "The Birth of a nation was long.", "767"])
def test_a_first_line_that_is_not_the_title_stays(line):
    assert cleaned([p(line), *STORY])[0][0] == line


def test_promos_go_only_from_the_edges_and_are_kept_on_record():
    line = "Join us at discord.gg/abc for more."
    out, removed, _ = cleaned([*STORY[:30], p(line), *STORY[30:], p(line)])
    assert out.count(line) == 1 and removed == [["promo", line]]


@pytest.mark.parametrize("line", ["T/N: a pun on the word for moon.", "Translator: A  Editor: B", "I hate F**k ups", "* * *"])
def test_notes_credits_and_odd_lines_stay(line):
    assert cleaned([*STORY, p(line)])[0][-1] == line


def test_a_cleaner_that_would_take_too_much_takes_nothing():
    long = "Read the latest chapters at site.com " + "and then we walked home together in the rain " * 8
    out, removed, flags = cleaned([*STORY[:20], p(long)])
    assert out[-1] == long and removed == [] and flags


def test_a_page_footer_glued_to_a_sentence_is_cut_off_with_its_marks():
    text = "She spoke to them. 47 Somebody | uploads.com"
    out, removed, _ = clean.clean([p(text, marks=[[0, 3, "i"], [4, len(text), "b"]])], "Volume 1", rules=AtsuNovels.rules, volume=True)
    assert out[0][2] == "She spoke to them." and out[0][3] == [[0, 3, "i"], [4, 18, "b"]] and removed[0][0] == "site tail"
    assert cleaned([p(text)])[0] == [text]


# -- marks of sites that copied the chapter -------------------------------------------

def small(s):
    """Small capitals, as some marks are written."""
    return s.translate(dict(zip(map(ord, "aebdhiklmnoprtuvwyz"), "\u1d00\u1d07\u0299\u1d05\u029c\u026a\u1d0b\u029f\u1d0d\u0274\u1d0f\u1d18\u0280\u1d1b\u1d1c\u1d20\u1d21\u028f\u1d22")))


def bold(s):
    """Mathematical letters."""
    return "".join(chr(0x1D41A + ord(c) - 97) if "a" <= c <= "z" else c for c in s)


FREE = "f\U0001d45f\U0001d452ewe\U0001d68b\U0001d697\u0ae6\U0001d42fe\U0001d62d.c\U0001d5fc\U0001d4c2"  # plain letters between the others
NL = "N\u043ev\u0435l\u0456g\u04bbt"


def middle(text, **kw):
    """(what becomes of a paragraph in mid-chapter, what was recorded)."""
    out, removed, flags = clean.clean([*STORY[:30], p(text), *STORY[30:]], "Chapter 5", **kw)
    assert not flags and [b[2] for b in out if b[2] != text].count(STORY[0][2]) == 1
    return (out[30][2] if len(out) == len(STORY) + 1 else None), [t for _rule, t in removed]


@pytest.mark.parametrize("before,mark", [
    ("She closed the door.\n", FREE), ("< Chapter 1 > Fin.", FREE), ("\u300cGood night.\u300d\n", bold("freewebnovel.com")),
    ("He sat down.  ", "f(r)eewebnovel"), ("He sat down.", small("this chapter is update by ") + "Nov\u1d07lF\u026are.n\u1d07t"),
    ("He sat down.", "Th\u026as N(o)v\u1d07l(F)ire.n\u1d07t"), ("He sat down.", small("update from ") + "n(o)v\u1d07l Fir(\u1d07).net"),
    ("He sat down.", "N\u1d07w novel chapters are published on nov\u1d07l(\ua730)ire.n\u1d07t"), ("He sat down. ", "chichipeph.com"),
    ("He sat down.", bold("anothersite.net"))])
def test_a_mark_behind_a_sentence_is_cut_off_with_the_words_that_lead_to_it(before, mark):
    assert middle(before + mark) == (before.rstrip(), [mark])


@pytest.mark.parametrize("line", [
    FREE, bold("freewebnovel.com"), "Panda Novel", "chichipeph.com", "This chapter is updat\U0001d4eed by fre\u0113webnovel.com.",
    "The \U0001d62eost uptodat\U0001d452 novels are published on " + bold("freewebnovel.com"), "Thank you for reading on ReadNovelFull.com",
    "[Read this ad-free at the translator\u2019s site at infinitenoveltranslations.net]", "\u0110\u1ecdc t\u1ea1i sangtacviet.tk",
    "\u261e We are moving novelbuddy.com to Libread.org, Please visit libread.org for more chapters! \u261c", "(End of this chapter)",
    "Tip: You can use left, right, A and D keyboard keys to browse between chapters.",
    "Feilu reminds you: three things to read \u2013 favorites, recommendations"])
def test_a_paragraph_that_is_only_a_mark_goes_wherever_it_stands(line):
    assert middle(line) == (None, [line])


@pytest.mark.parametrize("before,mark,after", [
    ("The lamp burned low", "~www.novelbuddy.com~", " She slept."), ("The second half, ", "UUkanshu www.uukanshu.com", " once again a goal."),
    ("It was the ", f"\u2605 {NL} \u2605", " lamp."), ("It was the ", f"\u272a {NL} \u272a (Official version)", " lamp."),
    ("It was the ", "\u29bb N\u043ev\u0435l\u03b9ght \u29bb (Read the full story)", " lamp."), ("It was the ", "\xabN.o.v.e.l.i.g.h.t\xbb", " lamp."),
    ("It was the ", f"\u25c6 {NL} \u25c6 (Only on {NL})", " lamp."), ("It was the ", "\xb0\u2022 N \U0001d45c v \U0001d452 l i g h t \u2022\xb0", " lamp."),
    ("It was the ", f"# {NL} #", " lamp.")])
def test_a_mark_inside_a_sentence_leaves_the_sentence(before, mark, after):
    left, removed = middle(before + mark + after)
    assert left == " ".join((before + after).split()) and removed == [mark]


@pytest.mark.parametrize("line", [
    "He opened novelfire.com and read on.", "He had found it on webnovel.com.", "It was a free web novel, like the others.",
    "She wrote a novel. Fire took it.", " \uff4e\uff05\uff29\uff1d\uff37".strip(), "\uff37\uff37\uff37.\uff33\uff29\uff34\uff25.\uff23\uff2f\uff2d",
    "\u042d\u0442\u043e.\u0442\u043e, \u0447\u0442\u043e \u043e\u043d\u0430 \u0438\u0441\u043a\u0430\u043b\u0430.", "Caf\u00e9.com was his idea.",
    bold("He woke up") + " in a \u2605 strange \u2605 place.", "Visit us at press.example.com", "(see novelfire.com)",
    "\u300cLight novels?\u300d No, a novel: light and short."])
def test_a_story_keeps_its_addresses_and_its_odd_letters(line):
    assert middle(line) == (line, [])


def test_an_address_disguised_in_one_foreign_alphabet_only():
    assert middle("He sat down. n\u043ev\u0435ls.com") == ("He sat down.", ["n\u043ev\u0435ls.com"])
    assert middle("He sat down.\u0455\u0456te.com")[0] == "He sat down."


def test_dots_and_brackets_in_a_row_cost_no_time():
    start = time.perf_counter()
    assert middle("(.)" * 40 + " a(.)b" * 40)[1] == [] and clean._addresses("a" * 20000) == []
    assert time.perf_counter() - start < 2


def test_words_of_the_story_before_a_mark_stay_when_they_do_not_belong_to_it():
    assert middle("The news came from " + bold("freewebnovel.com"))[0] == "The news came from"
    assert middle("There was no update from " + bold("freewebnovel.com"))[0] == "There was no update from"
    assert middle("They walked home" + bold("othersite.com"))[0] == "They walked home"


def test_a_mark_before_the_title_does_not_hide_it():
    mark = "The most uptodate novels are published on " + bold("freewebnovel.com")
    out, removed, _ = cleaned([p(mark), p("The Birth (1)"), *STORY])
    assert out == [b[2] for b in STORY] and sorted(r for r, _t in removed) == ["site line", "title"]


def test_emphasis_and_pictures_stay_in_place_around_a_cut():
    text = "One ~www.novelbuddy.com~ two three"
    blocks = [p(text, marks=[[0, 3, "b"], [4, 28, "i"]]), ["img", "a.jpg", "x", "freewebnovel.com"]]
    out, _removed, _ = clean.clean(blocks, "")
    assert out == [["p", "", "One two three", [[0, 3, "b"], [4, 7, "i"]]], blocks[1]] and T.canon(out) == out
    assert blocks[0][2] == text, "what was given is not changed"


def test_a_place_in_the_folded_text_is_the_same_place_in_the_text():
    assert all(len(clean.fold(chr(n))) == 1 for n in range(0x20000))
    assert clean.fold("\u0130\u00c9\u210c\ufb01 " + FREE) == "iehf freewebnovel.com"


# -- invisible characters -----------------------------------------------------------------

def test_invisible_characters_go_from_latin_text_only():
    persian, joined = "\u0645\u06cc\u200c\u0631\u0648\u0645", "\U0001f468\u200d\U0001f469"
    blocks = [p("\u200cThe\u200c \u200cBirth\u200c (1)\u200c\u200c"), *STORY, p("wo\u200brd, \ufeff\u201cword\u201d\u200c"), p(persian), p(f"a {joined} b"), p("\u200b"), p(f"word\u200c{persian}")]
    out, removed, _ = cleaned(blocks)
    assert out[-4:] == ["word, \u201cword\u201d", persian, f"a {joined} b", f"word{persian}"] and removed == [["title", "The Birth (1)"]]


# -- a site's own rules, and one row of a volume ----------------------------------------------

def test_the_rules_of_a_site():
    import re
    rules = Rules(lines=(re.compile(r"copied by \w+"),), tails=(re.compile(r"\s*\[copied\]$"),), inline=(re.compile(r"<<copy>>"),))
    lines = ["\uff23opied by Anna", "He said: copied by Anna.", "It ended. [copied]", "a <<COPY>> b<<copy>>"]
    out, removed, _ = cleaned([p(x) for x in lines], "", rules=rules)
    assert out == ["He said: copied by Anna.", "It ended.", "a b"]
    assert sorted(map(tuple, removed)) == [("site line", lines[0]), ("site mark", "<<COPY>>"), ("site mark", "<<copy>>"), ("site tail", "[copied]")]
    assert cleaned([p(x) for x in lines], "")[0] == lines


def test_a_row_of_a_volume_is_cleaned_like_a_chapter():
    promo = "Support us at patreon.com/abc to read ahead."
    rows = [clean.clean_part([p(f"Chapter {n}"), *STORY[:20], p(promo)], f"Chapter {n}") for n in (1, 2)]
    assert all(blocks == STORY[:20] and removed == [["title", f"Chapter {n}"], ["promo", promo]] for n, (blocks, removed) in enumerate(rows, 1))
    joined = [b for n in (1, 2) for b in [p(f"Chapter {n}"), *STORY[:20], p(promo)]]
    assert len(clean.clean(joined, "Volume 1", volume=True)[0]) == len(joined) - 1, "in one piece the middle is not seen"
