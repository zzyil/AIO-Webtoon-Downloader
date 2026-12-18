"""Takes site furniture out of a chapter, once, when it is first saved.

There is no second copy of the text (novels/store.py), so a rule that is wrong
loses a reader's sentence. Hence: every rule removes a whole paragraph, or the
exact tail a site glues onto one; every removed line is returned and kept in the
book; notes by the translator or author, scene breaks and status windows are never candidates;
and a chapter that would lose more than MAX_SHARE of its words keeps everything
and is flagged instead.

Text is taken as it is: `F**k` is a censored word, not markdown.
Used by novels/run.py. Rules of one site go in SITE_TAILS / its source module.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from novels.text import words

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

# site -> endings glued to real paragraphs.
# An uploader's page footer on volumes made from a PDF, glued to the end of a page's
# last paragraph or to the start of the next: "... spoke. 7 Name | site.com". The
# number is the page's only when it fits the page before (see _footer).
SITE_TAILS: Dict[str, Tuple["re.Pattern[str]", "re.Pattern[str]"]] = {
    "atsumaru": (re.compile(r"\s*(?P<page>\d{1,4})? ?(?P<name>\b[^\W\d]\w* \| [\w-]+\.com)$"),
                 re.compile(r"^(?P<page>\d{1,4})? ?(?P<name>\b[^\W\d]\w* \| [\w-]+\.com)(?:\s+|$)")),
}
# site -> paragraphs that are never the book's, wherever they stand.
SITE_LINES: Dict[str, "re.Pattern[str]"] = {"atsumaru": re.compile(r"\W*OceanofPDF\.com\W*", re.I)}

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


def _cut(b: list, start: int, end: int) -> None:
    """Takes text[start:end] out of a block, marks included."""
    size = end - start
    b[2] = b[2][:start] + b[2][end:]
    b[3] = [[a, z, s] for a, z, s in ([min(x, start) if x < end else x - size for x in m[:2]] + [m[2]] for m in b[3]) if z > a]


def _footer(b: list, site: str, page: Optional[int], removed: list) -> Optional[int]:
    """Cuts a page footer off either end; `page` is the last page number seen. A
    number that does not fit ("in February 2021 Name | site.com") is the book's."""
    for pattern in SITE_TAILS.get(site, ()):
        m = pattern.search(b[2])
        if not m:
            continue
        start, n = m.start(), m["page"] and int(m["page"])
        if n and (n <= 100 if page is None else page < n <= page + 30):
            page = n
        elif n:
            start = m.start("name")
        while start and b[2][start - 1] == " ":
            start -= 1
        removed.append(["site tail", b[2][start:m.end()].strip()])
        _cut(b, start, m.end())
    return page


def clean(blocks: list, title: str, *, site: str = "", volume: bool = False) -> Tuple[list, list, List[str]]:
    """(blocks, removed [[rule, text]], flags). `blocks` must be canonical
    (text.canon), so marks and pictures travel with their paragraph."""
    out = [list(b) for b in blocks]
    removed: list = []
    line = SITE_LINES.get(site)
    drop = {i: "site line" for i, b in enumerate(out) if line and b[0] != "img" and line.fullmatch(b[2])}
    prose = [i for i, b in enumerate(out) if b[0] != "img" and i not in drop]
    if not volume:
        first = []
        for i in prose[:3]:
            if out[i][1]:
                break
            first.append(out[i][2])
        drop.update((i, "title") for i in prose[:_title_lines(first, title)])
    for i in [*prose[:EDGE], *prose[-EDGE:]]:
        text = out[i][2]
        if i in drop or out[i][1] or _NOTE.match(text):
            continue
        if _BROKEN_LINK.search(text) and (_NAV.search(text) or _is_promo(text) or "chapter" in text.lower()):
            drop[i] = "broken link"
        elif len(text) <= 500 and _is_promo(text):
            drop[i] = "promo"
    kept, page = [], None
    for i, b in enumerate(out):
        if i in drop:
            removed.append([drop[i], b[2]])
            continue
        if b[0] != "img":
            page = _footer(b, site, page, removed)
        if b[0] == "img" or b[2]:
            kept.append(b)
    flags = []
    # A repeated title is no loss at any length; the limit guards the guesses.
    guessed = sum(len(t.split()) for rule, t in removed if rule in ("promo", "broken link"))
    if guessed > 20 and guessed > MAX_SHARE * max(1, words(out)):
        back = {t for rule, t in removed if rule in ("promo", "broken link")}
        kept = [b for i, b in enumerate(out) if drop.get(i) not in ("title", "site line") and (b[0] == "img" or b[2])]
        removed = [r for r in removed if r[1] not in back]
        flags.append("the cleaner would have removed too much of it, so nothing was removed")
    if volume:
        heads = [i for i, b in enumerate(kept) if b[0] == "p" and not b[1] and len(b[2]) <= 120 and _HEADING.match(b[2])
                 and any(m[0] == 0 and m[1] >= len(b[2]) and m[2] == "b" for m in b[3])]
        # Headings only in the second half are those of the notes at the end, and a
        # list of contents made of them would lead nowhere else.
        if heads and words(kept[:heads[0]]) < words(kept) / 2:
            for i in heads:
                kept[i][0], kept[i][3] = "h", [m for m in kept[i][3] if m[2] != "b"]
    return kept, removed, flags
