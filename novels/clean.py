"""Takes site furniture out of a chapter, once, when it is first saved.

There is no second copy of the text (novels/store.py), so a rule that is wrong
loses a reader's sentence. Hence: a rule removes a whole paragraph, the exact tail a
site glues onto one, or the exact address a site puts into a sentence; every removed
line is returned and kept in the book; notes by the translator or author, scene breaks
and status windows are never candidates for a guess; and a chapter that would lose more
than MAX_SHARE of its words to guesses keeps them all and is flagged instead.

Sites copy chapters from each other, address marks included, so what is known about
those marks is here and goes for every site (_marks). What one site adds to its own
texts is in its Source.rules.

Text is taken as it is: `F**k` is a censored word, not markdown.
Used by novels/run.py, and by sources that join a volume from rows (clean_part).
"""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from typing import List, Optional, Tuple

from novels.sources import Rules
from novels.text import canon, words

MAX_SHARE = 0.02
EDGE = 6  # promos sit in the first or last few paragraphs

# Whole paragraphs, near the end (or start) of a chapter only. A story can have a
# posting schedule, advanced chapters of a manual and a typed-out address, so a
# paragraph needs two signs of a promo, or one that is nothing else.
_PLACE = re.compile(r"\b(?:discord|patreon|ko-fi|paypal)\b", re.I)
_LINK = re.compile(r"discord\.(?:gg|com)/|patreon\.com/|ko-fi\.com/|paypal\.me/", re.I)
_ASKS = re.compile(
    r"\b(?:join|support|donat\w+|subscri\w+|follow|visit|check(?: us)? out|read ahead|early access|updates?|our|us)\b"
    r"|\b(?:posting|release) schedule\b|\badvanced? chapters?\b", re.I)
_WORDING = re.compile(
    r"\b(?:posting|release) schedule\b|\bcurrently posted (?:on )?(?:mon|tues|wednes|thurs|fri|satur|sun)days?\b"
    r"|\badvanced? chapters (?:on|at|are available)\b", re.I)
_SITE = re.compile(r"\b(?:website|subscri\w+|GMT|UTC|EST|PST|chapters? (?:is|are) (?:posted|released))\b|https?://|\w\.(?:com|net|org|gg)\b", re.I)
_ONLY_PROMO = re.compile(
    r"\bsubscribe to (?:our )?advanced? chapters\b|\bsubscribe \(immediate access\)"
    r"|\b(?:read|find) (?:the )?(?:latest|most up-to-date|more) (?:novels?|chapters?) (?:at|on|from) \S+\.\w{2,}", re.I)
_NOTE = re.compile(
    r"\W*(?:T/?N|TL/?N|TL|A/?N|E/?N|PR/?N)\s*(?:notes?)?\s*[:\-\u2013\u2014]"
    r"|\W*(?:translator|author|editor|proofreader|TL)(?:['\u2019]?s)?['\u2019]?\s+(?:notes?|comments?|corner|thoughts?)\b", re.I)
_QUOTE = "\"'\u201c\u2018\u00ab\u300c\u300e"
# Links whose markup came through as text.
_BROKEN_LINK = re.compile(r"(?:<a\s+/?|href=|</a>)", re.I)
_NAV = re.compile(r"(?:previous|next|table of contents|chapter list)", re.I)

# -- addresses of other sites -------------------------------------------------------

# Letters that look Latin and that NFKD does not turn into Latin ones.
_ALIKE = dict(zip("\u1d00\u0299\u1d04\u1d05\u1d07\ua730\u0262\u029c\u026a\u1d0a\u1d0b\u029f\u1d0d\u0274\u1d0f\u1d18\u0280\ua731\u1d1b\u1d1c\u1d20\u1d21\u028f\u1d22"
                  "\u0192\u03bd\u0475\u0ae6\u03bf\u043e\u0435\u0461\u03c9\u0430\u0456\u0455\u0441\u0440\u0445\u0443\u04bb\u0501\u0442\u03b9\u0433",
                  "abcdefghijklmnoprstuvwyz" "fvvoooewwaiscpxyhdtir"))


@lru_cache(maxsize=None)
def _letter(ch: str) -> str:
    plain = _ALIKE.get(ch) or unicodedata.normalize("NFKD", ch)[0]
    return _ALIKE.get(plain, plain).lower()[0]


def fold(s: str) -> str:
    """Small plain letters for whatever only looks like them (bold mathematical, small
    capitals, Cyrillic, accents). One character for one, so places in it are places in `s`."""
    return s.lower() if s.isascii() else "".join(map(_letter, s))


# Sites whose address was met in chapters copied from them, as patterns of small letters.
# Only copying sites: a story may well name the site it was written on.
_NAMES = ("free?webnove?l", "readnovelfull", "novelfull", "novelfire", "novelbuddy", "nove[li]i[gr]ht", "libread", "panda ?novel", "wuxiaspot",
          "uukanshu", "sangtacviet", "infinitenoveltranslations", "chichipeph")
_ENDS = ("com", "net", "org", "io", "me", "cc", "st", "to", "tk")


def _spaced(pattern: str) -> str:
    """The letters with up to two signs before each: "n(o)vel fire"."""
    return re.sub(r"(?<!^)(?:\[\w+\]|[a-z])", r"(?:[\\W_]{0,2}\g<0>)", pattern.replace(" ?", ""))


_NAME = f"(?:{'|'.join(_NAMES)})"
_END = rf"\.(?:{'|'.join(_ENDS)})(?!\w)"
_PLAIN = re.compile(rf"{_NAME}(?:{_END})?(?!\w)")
# A plain address that no sentence holds like this, so it goes from inside one.
_WWW = re.compile(rf"~?(?:{_NAME} )?(?<![\w.])www\.{_NAME}{_END}~?")
_CODED = f"(?:{'|'.join(map(_spaced, _NAMES))})"
_SIGN = "[^\\w\\s\"'\u201c\u201d\u2018\u2019.,:;!?\u2026()\u3008-\u3011-]{1,2}"
# Some stand between two ornaments, with a remark behind: "* Name * (Official version)".
_KNOWN = re.compile(rf"(?P<sign>{_SIGN} ?)?(?:\((?=\w\)))?(?P<name>{_CODED}(?:(?<=\(\w)\))?"
                    rf"(?:[^\w\s]? ?\.[^\w\s]?(?:{'|'.join(r'[^\w\s]?'.join(e) for e in _ENDS)}))?)(?![a-z0-9])"
                    rf"(?(sign)(?: ?{_SIGN}(?: ?\((?:official version|(?:only|exclusive) on {_CODED}|continue reading|original source"
                    r"|read more on our source|read the full story|don.t copy, read here)\))?)|)")
_APART = re.compile(r"(?:[^\W_][\W_]){5}")  # "n.o.v.e.l": a letter at a time
_ANY = re.compile(rf"(?<![a-z0-9()\[\]-])[a-z0-9()\[\]-]+(?:\.[a-z0-9()\[\]-]+)*\.\)?(?:{'|'.join(_ENDS)})(?!\w)")
# What stands before such an address, word for word: cutting back to the end of the last
# sentence took words of the story with it.
_LEADS = re.compile(
    r"(?<!\w)(?:updated? from|this|this (?:chapter|content) is (?:updated? by|taken from)|the source of this content is"
    r"|if you want to read more chapters, please visit|(?:new novel chapters|the most up-?to-?date novels) are published on"
    r"|the link to the origin of this information rests in|follow current novels on|read (?:the )?latest chapters at"
    r"|thank you for reading on|support the translation by reading this at|read this ad-free at the translator.s site at"
    r"|\u0111oc tai)[\s:]*$")
_DONE = re.compile("[.!?\u2026\"\u201d'\u2019*)\\]\u300d\u300f~]\\s*$")  # the end of a sentence
_REST = re.compile(r"[\s\[\](){}<>~\u261e\u261c\u27a4]*\.?[\s\[\](){}<>~\u261e\u261c\u27a4]*")  # no text: what held the mark
_LINES = tuple(re.compile(p) for p in (
    rf"\W*we are moving {_NAME}(?:{_END})? to {_NAME}(?:{_END})?\W+please visit {_NAME}(?:{_END})? for more chapters\W*",
    r"\W*end of this chapter\W*", r"tip: you can use left, right, a and d keyboard keys to browse between chapters\W*",
    r"feilu reminds you: three things to read\W+favorites, recommendations\W*"))


def _dressed(ch: str) -> bool:
    """A letter that only looks Latin. Full width and accents are no disguise by
    themselves: both are letters of real text."""
    return not ch.isascii() and "a" <= _letter(ch) <= "z" and (
        ch in _ALIKE or not ("\uff01" <= ch <= "\uff5e" or unicodedata.name(ch, "").startswith("LATIN")))


def _disguise(s: str) -> Tuple[int, int]:
    """(letters dressed up as others, letters of any kind that are not plain)."""
    if all("\u0370" <= ch <= "\u052f" for ch in s if ch.isalpha()):
        return 0, 0  # Greek or Cyrillic throughout: words, not a disguise
    odd = sum(not ch.isascii() and "a" <= _letter(ch) <= "z" for ch in s)
    brackets = len(re.findall(r"\(\w\)|\[\w\]", s))
    return sum(map(_dressed, s)) + brackets, odd + brackets


def _addresses(text: str) -> List[Tuple[int, int]]:
    """Where the marks of copying sites stand in a paragraph, with the words that lead to
    them. A plain name counts only where a mark stands: alone, or at the very end behind a
    finished sentence. Two letters in disguise prove any address to be one."""
    low = fold(text)
    spans = [m.span() for m in _WWW.finditer(low)]

    def first_there(start: int) -> bool:
        return not re.search(r"\w", low[:start])

    def add(start: int, end: int, hidden: bool, named: bool) -> None:
        lead = _LEADS.search(low, 0, start)
        if lead and (first_there(lead.start()) or _DONE.search(low, 0, lead.start()) or _disguise(lead[0])[0]):
            start, named = lead.start(), True
        if hidden or not re.search(r"\w", low[end:]) and (first_there(start) or named and _DONE.search(low, 0, start)):
            spans.append((start, end))
    for pattern in (_KNOWN, _ANY):
        for m in pattern.finditer(low):
            start, end = m.span()
            if any(start < z and a < end for a, z in spans):
                continue
            dressed, odd = _disguise(text[start:end])
            if pattern is _KNOWN:
                name = m["name"]
                hidden = dressed >= 2 or bool(odd and not re.search(r"\s", name) or _APART.search(name))
                if hidden or (_PLAIN.fullmatch(name) and not (start and low[start - 1].isalnum())):
                    add(start, end, hidden, "." in name)
            elif dressed >= 2:
                # A word of the story can be glued on in front; one or two plain letters
                # with nothing before them are part of the disguise.
                first = next(i for i in range(start, end) if _dressed(text[i]) or text[i] in "([")
                word = first
                while word > start and low[word - 1].isalnum():
                    word -= 1
                add(word if first - word <= 2 else first, end, True, True)
    return sorted(spans)


_HEADING = re.compile(
    r"(?:chapter|prologue|epilogue|interlude|intermission|afterword|side story|short story|bonus|extra|part|act)\b", re.I)
_JUNK_TITLE = re.compile(r"(?:error\s*)?40\d|(?:(?:error\s*)?40\d[\s:.\u2013\u2014-]*)?(?:page )?not found", re.I)


def is_junk_title(title: str) -> bool:
    """The site saved its own error page as a chapter. The whole title must be one:
    "Chapter 3: Error 404" is a chapter of a game novel."""
    return bool(_JUNK_TITLE.fullmatch((title or "").strip(" .")))


def _key(s: str) -> str:
    return re.sub(r"[\W_]+", "", s).casefold()


def _title_lines(lines: List[str], title: str) -> int:
    """How many of the first lines repeat the title: `Chapter 767: The Birth (1)`
    again as itself, as `The Birth (1)`, as `<The Birth (1)>` or as `TCF 767`.
    Chapters are often named after their opening line, so each form counts once, and
    a line that is spoken or called out (by its quotes or its end) is the story's."""
    whole, end = _key(title), re.compile(r"(?:[!?\u2026]|\.\.\.)\W*$")
    forms = {whole: 0}
    forms.update((_key(p), 0) for p in re.split(r"\s*[:\u2013\u2014-]\s+", title)
                 if len(_key(p)) >= 4 and not re.fullmatch(r"(?:chapter|volume|book|part)\d*", _key(p)))
    named = 0  # lines up to the last one that has the title's own words
    for n, text in enumerate(lines, 1):
        k, text = _key(text), text.strip()
        short = re.fullmatch(r"[A-Z]{2,6} (\d+)", text)
        if k and forms.get(k) == 0 and text[0] not in _QUOTE and (not end.search(text) or end.search(title)):
            forms[k], named = 1, n
        elif not (short and re.search(rf"(?<!\d){short[1]}(?!\d)", title)) or forms.get("short"):
            break
        else:  # "TCF 767" is ours only beside a title line: "HP 100" is the story's
            forms["short"] = 1
            if named:
                named = n
    return named


def _is_promo(text: str) -> bool:
    if _ONLY_PROMO.search(text):
        return True
    if any(q in text for q in "\u201c\u300c\""):
        return False
    if _LINK.search(text):
        return bool(_ASKS.search(text)) or len(text.split()) <= 6
    return bool(_WORDING.search(text) and (_PLACE.search(text) or _SITE.search(text)))


def _cut(b: list, spans: List[Tuple[int, int]]) -> None:
    """Takes these places out of a block's text, its marks following."""
    gone = {i for a, z in spans for i in range(a, z)}
    at, kept = [0], []
    for i, ch in enumerate(b[2]):
        if i not in gone:
            kept.append(ch)
        at.append(len(kept))
    b[2:] = canon([["p", "", "".join(kept), [[at[a], at[z], style] for a, z, style in b[3]]]])[0][2:] if "".join(kept).strip() else ["", []]


def _tails(b: list, tails: tuple, page: Optional[int], removed: list) -> Optional[int]:
    """Cuts Rules.tails off either end. A pattern with the groups `page` and `name` is the
    footer of a printed page; `page` is the last number seen, and a number that does not
    follow it ("in February 2021 Name | site.com") is the book's."""
    for pattern in tails:
        m = pattern.search(b[2])
        if not m:
            continue
        start, n = m.start(), m.groupdict().get("page") and int(m["page"])
        if n and (n <= 100 if page is None else page < n <= page + 30):
            page = n
        elif n:
            start = m.start("name")
        removed.append(["site tail", b[2][start:m.end()].strip()])
        _cut(b, [(start, m.end())])
    return page


# ZWSP, ZWNJ, ZWJ, BOM. Persian, Hindi and joined emoji need them between their own
# signs; beside Latin letters, spaces and punctuation they are only a mark.
_HERE = "[^\x00-\u024f\u1e00-\u1eff\u2010-\u205e]"
_INVISIBLE = re.compile(f"(?<!{_HERE})[\u200b-\u200d\ufeff]+|[\u200b-\u200d\ufeff]+(?!{_HERE})")


def clean(blocks: list, title: str, *, rules: Rules = Rules(), volume: bool = False) -> Tuple[list, list, List[str]]:
    """(blocks, removed [[rule, text]], flags). `blocks` must be canonical
    (text.canon), so marks and pictures travel with their paragraph. `volume`: the unit is
    a whole book, whose first lines and edges are not those of a chapter."""
    out = [list(b) for b in blocks]
    removed: list = []
    drop = {}
    for i, b in enumerate(out):
        if b[0] == "img":
            continue
        unseen = [m.span() for m in _INVISIBLE.finditer(b[2])]
        if unseen:
            _cut(b, unseen)
        low = fold(b[2])
        if not low:
            continue
        if any(p.fullmatch(low) for p in (*_LINES, *rules.lines)):
            drop[i] = "site line"
            continue
        spans = _addresses(b[2])
        spans += [m.span() for p in rules.inline for m in p.finditer(low) if not any(m.start() < z and a < m.end() for a, z in spans)]
        if spans and _REST.fullmatch("".join(ch for n, ch in enumerate(b[2]) if not any(a <= n < z for a, z in spans))):
            drop[i] = "site line"
        elif spans:
            removed += [["site mark", b[2][a:z].strip()] for a, z in sorted(spans)]
            _cut(b, spans)
    prose = [i for i, b in enumerate(out) if b[0] != "img" and i not in drop]
    if not volume:
        first = []
        for i in prose[:3]:
            if out[i][1]:
                break
            first.append(out[i][2])
        drop.update((i, "title") for i in prose[:_title_lines(first, title)])
    guesses = {}
    for i in [*prose[:EDGE], *prose[-EDGE:]]:
        text = out[i][2]
        if i in drop or out[i][1] or _NOTE.match(text):
            continue
        if _BROKEN_LINK.search(text) and (_NAV.search(text) or _is_promo(text) or "chapter" in text.lower()):
            guesses[i] = "broken link"
        elif len(text) <= 500 and _is_promo(text):
            guesses[i] = "promo"
    flags = []
    guessed = sum(len(out[i][2].split()) for i in guesses)
    if guessed > 20 and guessed > MAX_SHARE * max(1, words(out)):
        flags.append("the cleaner would have removed too much of it as advertising, so that was left in")
    else:
        drop.update(guesses)
    kept, page = [], None
    for i, b in enumerate(out):
        if i in drop:
            removed.append([drop[i], b[2]])
            continue
        if b[0] != "img":
            page = _tails(b, rules.tails, page, removed)
        if b[0] == "img" or b[2]:
            kept.append(b)
    if volume:
        heads = [i for i, b in enumerate(kept) if b[0] == "p" and not b[1] and len(b[2]) <= 120 and _HEADING.match(b[2])
                 and any(m[0] == 0 and m[1] >= len(b[2]) and m[2] == "b" for m in b[3])]
        # Headings only in the second half are those of the notes at the end, and a
        # list of contents made of them would lead nowhere else.
        if heads and words(kept[:heads[0]]) < words(kept) / 2:
            for i in heads:
                kept[i][0], kept[i][3] = "h", [m for m in kept[i][3] if m[2] != "b"]
    return kept, removed, flags


def clean_part(blocks: list, title: str, *, rules: Rules = Rules()) -> Tuple[list, list]:
    """(blocks, removed) of one row of a volume, before the rows are joined: in the whole
    book nobody looks at the first and last lines of its parts any more."""
    return clean(blocks, title, rules=rules)[:2]
