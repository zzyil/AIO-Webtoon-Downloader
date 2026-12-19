"""Novels on asurascans.com, from its ordinary pages (robots.txt closes /api/). The
comic side is sites/asura.py; nothing here is shared with it.

Links: /novels/{slug}-{token}, and /chapter/{number} behind it. The token is one for the
whole site (each page names it) and may change, while the slug without it redirects to the
right address. So a series' id and address are the bare slug. Anything but small letters
leads to no novel.

Pages. The data are the props of their <astro-island> elements (_island), not the drawn text:
- /novels               NovelHomeHero: every novel there is, with its newest chapters.
- /novels/{slug}        NovelChapterList: the whole list, oldest first. The details are
                        only drawn (_details).
- …/chapter/{number}    NovelReader: the text as one string of HTML.

Facts that cost something to get wrong:
- A row is named by its id. The number is only its address: one chapter put in before
  others would move it. Some old rows were replaced by the site and have new ids.
- The newest chapters are paid, always one block at the end of the list. Their page is a
  200 without any text. Pages may be an hour old, so the list and the page can disagree.
- There is no 404. An unknown chapter redirects to the series, an unknown novel to /ebooks/.
- The text has no tags but <p>. Italics are literal asterisks (*CRASH!*), beside asterisks
  that are the story's: f*ck, or one that nobody closed.
- Only /novels states a word count, and only for the few newest chapters of each novel.
  That is too little to check an entry in a search, so `keeps` is without "count"; a
  download checks the chapters that have one (_stated).
- Nothing tells a web novel from a light novel.
"""
from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from html import unescape
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote, unquote, urlsplit

from novels import markup
from novels.search import Hit
from novels.sources import BadBody, Edition, Gone, Locked, Net, Page, Series, Source, SourceError
from novels.titles import split_title, volume_of

_SITE = "https://asurascans.com"
_TOKEN = re.compile(r"-[0-9a-f]{8}$")
# An asterisk opens behind no letter and before no space, and closes the other way round; at
# the end of a paragraph a space may stand before it. One inside a word is the word's, also
# in italics: *What the f*ck!* Two or more together are a censored word or a scene break.
_EMPHASIS = re.compile(r"(?<![\w*])\*(?![\s*])((?:[^*<]|(?<=\w)\*(?=\w))+)(?:(?<!\s)|(?=\*\s*</p>))\*(?![\w*])")

_CHANGED = "asurascans.com did not answer as expected"


def _italics(m: Any) -> str:
    """"*~*~*" is a scene break."""
    return m[0] if markup.is_break(m[0]) else f"<i>{m[1]}</i>"


def _line(value: Any) -> str:
    return " ".join(str(value or "").split())


def _key(title: str) -> str:
    """Letters only, so that a slug ("the-academy-s-tower") equals the title it was made from."""
    return re.sub(r"[\W_]+", "", split_title(title)[0])


def _plain(value: Any) -> Any:
    """Astro writes every value as [kind, value]; kind 1 is a list."""
    if isinstance(value, list) and len(value) == 2 and isinstance(value[0], int):
        kind, value = value
        if kind == 1:
            return [_plain(v) for v in value]
        return {k: _plain(v) for k, v in value.items()} if isinstance(value, dict) else value
    return value


def _island(html: str, name: str) -> Optional[dict]:
    """The data of the page's component of this name; None when it has none."""
    for tag in re.findall(r'<astro-island((?:\s+[\w:-]+(?:="[^"]*")?)+)', html):
        attributes = dict(re.findall(r'([\w:-]+)="([^"]*)"', tag))
        if f"/{name}." in attributes.get("component-url", ""):  # a hash follows, new with each version of the site
            try:
                return {k: _plain(v) for k, v in json.loads(unescape(attributes.get("props", ""))).items()}
            except (ValueError, AttributeError) as e:
                raise BadBody(_CHANGED) from e
    return None


def _catalogue(net: Net) -> List[dict]:
    """Every novel of the site."""
    items = (_island(net.page(f"{_SITE}/novels"), "NovelHomeHero") or {}).get("initialItems")
    if not items or not all(isinstance(x, dict) for x in items):
        raise BadBody(_CHANGED)
    return items


def _details(html: str) -> dict:
    """What a series page says about its novel, as fields of Series. Each stands there
    twice, for phones and for desktops."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(re.sub(r' props="[^"]*"', "", html), "lxml")  # the data are half of the page

    def links(what: str) -> List[str]:
        found = (_line(a.get_text()) for a in soup.select(f'a[href^="/browse/novels?{what}="]'))
        return list(dict.fromkeys(filter(None, found)))
    about, status = soup.select_one("#description-text"), soup.find("span", string="Status")
    status, cover = status and status.find_next("span"), soup.select_one('meta[property="og:image"]')
    return {"title": _line(soup.h1.get_text()) if soup.h1 else "", "authors": links("author"), "tags": links("genres"),
            "description": markup.html_text(about.decode_contents()) if about else "",
            "status": status.get_text() if status else None, "cover": cover.get("content") or None if cover else None}


def _rows(listed: dict, names: Set[str]) -> Tuple[List[dict], Dict[str, str]]:
    """(unit rows, sid -> the number in its address). `names`: the novel's, as _key."""
    rows, numbers = [], {}
    try:
        for c in listed["chapters"]:
            sid, number, title = str(c["id"]), c["number"], _line(c.get("title"))
            numbers[sid] = number = str(int(number) if number == int(number) else number)
            named = title and _key(title) not in names
            # With the number, because titles repeat; and lists may begin at 0, so a place in the list is no number.
            rows.append({"sid": sid, "label": f"Chapter {number}: {title}" if named else f"Chapter {number}", "volume": "",
                         "state": "open" if c.get("free") is True else "locked"})
    except (KeyError, TypeError, ValueError) as e:
        raise BadBody(_CHANGED) from e
    if len(numbers) < len(rows) or len(rows) < (listed.get("totalChapters") or 0):
        raise SourceError("asurascans.com returned a chapter list that is not whole")
    return rows, numbers


def _without_frame(blocks: list, names: Set[str], number: str) -> Tuple[list, list]:
    """(the chapter, [rule, text] lines taken off): what the site, or whoever translated,
    has put around some chapters. Only exactly there: "Episode 5" can be a line of a story."""
    blocks, gone = list(blocks), []
    if blocks and re.fullmatch("={10,}", blocks[0][2]):  # its readers see "Start of chapter"
        del blocks[0]
        if blocks and blocks[0][2] == f"Episode {number}":
            gone.append(["title", blocks.pop(0)[2]])
    last = blocks and re.fullmatch(r"(.+), Episode \d+", blocks[-1][2])
    if last and _key(last[1]) in names:  # it names the next one
        gone.append(["site line", blocks.pop()[2]])
    return blocks, gone


# -- the search ----------------------------------------------------------------------------

def _other_titles(value: Any) -> List[str]:
    """One string, its titles apart by one of these signs, or by nothing at all."""
    value = str(value or "")
    sign = next((s for s in ("\u2022", "/", ", ") if s in value), None)
    return [t for t in map(_line, value.split(sign) if sign else [value]) if t]


def _closeness(query: str, name: str) -> int:
    """0: not what was asked for. `query` as split_title's words."""
    words = split_title(name)[0]
    if query == words:
        return 4
    if f" {query} " in f" {words} ":
        return 3
    tight = query.replace(" ", "")
    # Short queries match whole words only, but Korean and Chinese words are short.
    if set(query.split()) <= set(words.split()) or ((len(tight) >= 5 or not tight.isascii()) and tight in words.replace(" ", "")):
        return 2
    return int(len(query) >= 6 and SequenceMatcher(None, query, words).ratio() >= 0.85)


def _locked(newest: List[dict], count: Any) -> int:
    """How many of `count` chapters are locked, from the newest rows: the locked ones are the
    end of the list, and its numbers have no gaps. The two newest open chapters were among
    the rows of every novel seen, so without one nothing is open."""
    shut, free = ([c["number"] for c in newest if bool(c.get("is_locked")) is locked] for locked in (True, False))
    if shut and not free and isinstance(count, int):
        return count
    return max(len(shut), int(max(shut) - max(free))) if shut and free else len(shut)


class AsuraNovels(Source):
    site = "asura"
    keeps = frozenset({"italics"})

    def series(self, url: str, net: Net) -> Series:
        parts = [p for p in urlsplit(url).path.split("/") if p]
        slug = _TOKEN.sub("", unquote(parts[1]).lower()) if len(parts) > 1 and parts[0] == "novels" else ""
        if not re.fullmatch(r"[a-z0-9][\w-]*", slug, re.ASCII):
            raise SourceError("this is not a link to a novel on asurascans.com")
        html = net.page(f"{_SITE}/novels/{slug}")
        listed = _island(html, "NovelChapterList")
        if listed is None:
            # /ebooks/ names itself; a page that does not (maintenance, an empty answer) says nothing about the novel.
            where = re.search(r'<link rel="canonical" href="([^"]*)"', html)
            if where is None or re.fullmatch(rf"{_SITE}/novels/{slug}(?:-[0-9a-f]{{8}})?", where[1]):
                raise BadBody(_CHANGED)
            raise Gone("asurascans.com does not have this novel")
        if listed.get("novelSlug") != slug:
            raise SourceError(f"asurascans.com answered with another novel ({listed.get('novelSlug')})")
        about = _details(html)
        if not about["title"]:
            raise BadBody(_CHANGED)
        # The slug too: a novel that the site renames keeps it, and its rows and texts keep the old name.
        names = {_key(about["title"]), _key(slug)}
        rows, numbers = _rows(listed, names)
        token = re.search(r'<meta name="asura-url-token" content="(\w+)"', html)  # saves a redirect per chapter
        return Series(
            id=slug, url=f"{_SITE}/novels/{slug}", **about,
            editions=[Edition("", "Asura Scans", len(rows), first=rows[0]["label"], last=rows[-1]["label"],
                              locked=sum(r["state"] == "locked" for r in rows))] if rows else [],
            extra={"rows": rows, "numbers": numbers, "names": names, "address": f"{_SITE}/novels/{slug}{f'-{token[1]}' if token else ''}/chapter/"})

    def units(self, series: Series, edition: str, net: Net) -> List[dict]:
        return [dict(r) for r in series.extra["rows"]]

    def text(self, series: Series, row: dict, net: Net) -> Page:
        number = series.extra["numbers"].get(row["sid"], row["sid"])
        html = net.page(series.extra["address"] + quote(number, safe=""))
        c = _island(html, "NovelReader")
        if c is None:
            if _island(html, "NovelChapterList") is not None:
                raise Gone("asurascans.com does not have this chapter")
            raise BadBody(_CHANGED)
        if str(c.get("chapterId")) != row["sid"]:  # before the lock: that would be the other chapter's
            raise BadBody("asurascans.com answered with another chapter")
        if c.get("isLocked") or c.get("shardCost"):
            raise Locked("this chapter has to be paid for")
        paragraphs = c.get("paragraphs")
        if c.get("isLocked") is not False or not isinstance(paragraphs, list):
            raise BadBody(_CHANGED)
        content = "\n".join(map(str, paragraphs))
        if "<p" not in content:
            raise BadBody("asurascans.com returned no text")
        blocks, gone = _without_frame(markup.html_blocks(_EMPHASIS.sub(_italics, content)), series.extra["names"], number)
        return Page(blocks, stated=self._stated(series, row["sid"], net), ident=row["sid"], removed=gone,
                    counted=len(unescape(re.sub(r"<[^>]+>", " ", content)).split()))

    def _stated(self, series: Series, sid: str, net: Net) -> Optional[int]:
        """The site's word count, at one request more for a series. Only an update or the end
        of a download pays it: just the last two open chapters can have one."""
        x = series.extra
        if sid not in [r["sid"] for r in x["rows"] if r["state"] == "open"][-2:]:
            return None
        if "stated" not in x:
            x["stated"] = {}
            try:
                x["stated"] = {str(c.get("id")): c.get("word_count") for novel in _catalogue(net) for c in novel.get("recent_chapters") or []}
            except (SourceError, AttributeError, TypeError):  # whatever it is: a check less, not a chapter less
                pass
        said = x["stated"].get(sid)
        return said if isinstance(said, int) else None

    def search(self, query: str, net: Net) -> List[Hit]:
        """The site's own search is not on its ordinary pages, and needless."""
        volume = volume_of(query)
        wanted = split_title(volume.story if volume else query)[0]
        found = []
        for novel in _catalogue(net):
            title, count = _line(novel.get("title")), novel.get("chapter_count")
            if not wanted or not title or not novel.get("slug") or count == 0:
                continue
            others = sorted(_other_titles(novel.get("alternative_titles")), key=lambda t: -_closeness(wanted, t))
            own, other = _closeness(wanted, title), max((_closeness(wanted, t) for t in others), default=0)
            if own or other:
                found.append(((not own, -(own or other)), Hit(
                    site=self.site, url=f"{_SITE}/novels/{novel['slug']}", title=title, count=count if isinstance(count, int) else None,
                    locked=_locked(novel.get("recent_chapters") or [], count), alt_titles=others[:6], authors=list(filter(None, [_line(novel.get("author"))])),
                    cover=novel.get("cover_url") or None, status=novel.get("status"),
                    description=markup.html_text(str(novel.get("description") or ""))[:600])))
        return [hit for _order, hit in sorted(found, key=lambda x: x[0])]
