"""Light novels on lnori.com, from its ordinary pages: published English volumes, one page
each. A unit is a volume, so every series is LIGHT.

Links: /series/{id}/{slug} and /book/{id}/{slug}. A link without its exact slug is a 404,
so an address cannot be built from the id alone: _address looks it up in the sitemap.
robots.txt closes /me/ and /v0/ only.

Pages:
- /series/…    JSON-LD `hasPart` has the volumes in reading order; the same ones stand as
  cards in .vol-grid, and the two are held against each other.
- /book/…      a whole volume: article.content-body > section.chapter#pageNN. #toc-list
  names some of the sections. JSON-LD has the volume's `id` and its series' id.
- /library     every series as a card. There is no search on the server: the address that
  the site's own search box asks (/library/search) is a 404. Only English titles.

Facts that cost something to get wrong:
- A section is a file of the publisher's EPUB, not a chapter: a scene may run on into the
  next one, so the <hr> between two sections is no scene break.
- The first heading of a named section is the site's own and hidden from its readers; the
  printed one follows, in up to three pieces ("CHAPTER 1", "THE END OF THE BEGINNING").
- The publisher's style sheets are gone. Italics are <em>, <i>, an inline style or only a
  class name (_ITALIC), and a scene break of Yen Press is only the class "space-break".
  Other blank lines are left out: they stand for a break in some books, a pause in others.
- Volumes of a second arc are called "Volume 1" again; only the slug says "year-2".
- Half volumes are called "Volume 4: .5".
- JSON-LD's `image` is no cover but a wide picture for link previews (1200 x 630).
"""
from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from html import unescape
from typing import Any, List, Optional
from urllib.parse import urlsplit

from novels import markup
from novels.search import Hit
from novels.sources import LIGHT, BadBody, Edition, Gone, Net, Page, Series, Source, SourceError
from novels.titles import split_title, volume_of

_SITE = "https://lnori.com"
_LINK = re.compile(r"/(series|book)/(\d+)(?:/([^/]*))?/?")
_ITALIC = re.compile(r"(?:^|[_-])italic$|^b?i$", re.I)
_BOLD = re.compile(r"^(?:bold|bi?)$", re.I)
_CARD = re.compile(r'<article class="card"([^>]*)>(.*?)</article>', re.S)
_NO_SYNOPSIS = re.compile(r"Read the .* light novel series by .* on Lnori\.", re.S)


def _line(value: Any) -> str:
    return " ".join(str(value or "").split())


def _key(s: str) -> List[str]:
    """Words to compare two spellings of one heading: the printed one may turn them around
    ("The Students of D Class", "The Students of Class D") or write them out ("Ch. 1")."""
    return sorted("chapter" if w == "ch" else w for w in split_title(s)[0].split())


def _soup(html: str) -> Any:
    from bs4 import BeautifulSoup

    return BeautifulSoup(html, "lxml")


def _about(soup: Any) -> dict:
    """The page's JSON-LD about its series or volume."""
    for tag in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(tag.string or "")
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "Book":
            return data
    raise BadBody("lnori.com did not answer as expected")


def _path(url: Any) -> Any:
    """The match of _LINK in an address of the site."""
    return _LINK.fullmatch(urlsplit(str(url or "")).path)


# -- the names of volumes ------------------------------------------------------------------

def _labels(title: str, slug: str, names: List[str], slugs: List[str]) -> List[str]:
    """What the volumes are called. `slug`, `slugs`: of the series and of its volumes."""
    out = []
    for name in names:
        name = re.sub(r"(\d): (\.\d+)(?!\w)", r"\1\2", _line(name))
        # "<the series' title> Part 1: … Volume 1": these become file names.
        if name.lower().startswith(title.lower()):
            rest = re.sub(r"^[\s:,\u2013\u2014-]+", "", name[len(title):])
            name = rest if rest and rest != name[len(title):] else name
        out.append(name)
    if len(set(out)) == len(out):
        return out
    for n, (name, own) in enumerate(zip(out, slugs)):
        arc = re.match(rf"{re.escape(slug)}-(.+?)-vol(?:ume)?-\d", own)
        if arc and name.lower().startswith("volume"):
            words = arc[1].split("-")
            out[n] = " ".join([*(w.upper() if len(w) < 3 else w.capitalize() for w in words), name])
    return out


# -- a volume's text -----------------------------------------------------------------------

def _email(code: str) -> str:
    """What Cloudflare hid behind "[email protected]"."""
    raw = bytes.fromhex(code)
    return bytes(b ^ raw[0] for b in raw[1:]).decode("utf-8")


def _plain_tags(soup: Any, section: Any) -> None:
    """Writes what only classes and styles say as tags that markup.html_blocks knows."""
    for a in section.select("[data-cfemail]"):
        try:
            a.replace_with(_email(a["data-cfemail"]))
        except ValueError:
            pass
    for tag in section.find_all(["span", "p", "div"]):
        style, classes = re.sub(r"\s+", "", tag.get("style") or "").lower(), tag.get("class") or []
        marks = []
        if "font-style:italic" in style or any(map(_ITALIC.search, classes)):
            marks.append("i")
        # Three times the size is the large first letter of a chapter.
        if ("font-weight:bold" in style and "font-size:3.00em" not in style) or any(map(_BOLD.match, classes)):
            marks.append("b")
        for name in marks:
            inner = soup.new_tag(name)
            for child in list(tag.contents):
                inner.append(child.extract())
            tag.append(inner)
    for p in section.select("p.space-break"):
        # Only behind plain text: the same class also sets off what follows a picture, a
        # line with date and place, or the lines of a letter.
        before = p.find_previous_sibling()
        if before is not None and before.name == "p" and not before.get("class") and before.get_text(strip=True) and not before.find("img"):
            p.insert_before(soup.new_tag("hr"))  # dropped beside an ornament (novels/markup.py _breaks)


def _headed(blocks: list, names: List[str]) -> list:
    """A section's blocks with no other headings than those that the list of contents has
    for it (`names`). Every other one becomes a bold line, or the book's own contents would
    be full of "1", "2", "3"."""
    keys = [_key(n) for n in names]
    for b in blocks:
        if b[0] == "img":  # "Cover - 01", "Image - 04"
            b[2] = re.sub(r"^Image$", "", re.sub(r"\s*-\s*\d+$", "", b[2]))
        elif b[0] == "h":
            b[2], b[3] = _line(b[2]), []
            if _key(b[2]) not in keys:
                b[0], b[3] = "p", [[0, len(b[2]), "b"]]
    there = [_key(b[2]) for b in blocks if b[0] == "h"]
    for key in keys:  # a second chapter inside the section has only its printed heading
        b = next((b for b in blocks if b[0] == "p" and _key(b[2]) == key), None) if key not in there else None
        if b:
            b[0], b[2], b[3] = "h", _line(b[2]), []
    return blocks


def _printed(blocks: list, at: int) -> set:
    """Where the heading at `at` is said again right behind it, in one to four pieces. The
    chapter's title picture may stand between, and so may the end of the section."""
    key, words, places = _key(blocks[at][2]), [], set()
    for n in range(at + 1, min(at + 8, len(blocks))):
        if blocks[n][0] != "img":
            words += _key(blocks[n][2])
            places.add(n)
            if sorted(words) == key:
                return places | (_printed(blocks, n) if blocks[n][0] == "h" else set())
            if len(words) >= len(key) or len(places) == 4:
                break
    return set()


def _volume(soup: Any) -> list:
    body = soup.select_one("article.content-body")
    sections = body.select("section.chapter") if body else []
    contents: dict = {}
    for a in soup.select("#toc-list a[href^='#']"):
        contents.setdefault(a["href"][1:], []).append(_line(a.get_text()))
    if not sections or set(contents) - {s.get("id") for s in sections}:
        raise BadBody("lnori.com sent only a part of the volume" if sections else "lnori.com returned no text")
    blocks: list = []
    for s in sections:
        _plain_tags(soup, s)
        blocks += _headed(markup.html_blocks(str(s)), contents.get(s.get("id"), []))
    again = {n for at, b in enumerate(blocks) if b[0] == "h" for n in _printed(blocks, at)}
    return [b for n, b in enumerate(blocks) if n not in again]


# -- the search ----------------------------------------------------------------------------

def _closeness(query: str, title: str) -> int:
    """0: not what was asked for. Both as split_title's words."""
    if query == title:
        return 4
    if f" {query} " in f" {title} ":
        return 3
    tight = query.replace(" ", "")
    if set(query.split()) <= set(title.split()) or (len(tight) >= 5 and tight in title.replace(" ", "")):  # "rezero"
        return 2
    return int(len(query) >= 6 and SequenceMatcher(None, query, title).ratio() >= 0.85)


class Lnori(Source):
    site = "lnori"
    keeps = frozenset({"italics", "pictures"})

    def _address(self, sid: str, net: Net) -> Optional[str]:
        """The path of a series today."""
        found = re.search(rf"<loc>[^<]*(/series/{sid}/[^<]+)</loc>", net.page(f"{_SITE}/sitemap/sitemap-series.xml"))
        return unescape(found[1]) if found else None

    def series(self, url: str, net: Net) -> Series:
        link = _path(url)
        if not link:
            raise SourceError("this is not a link to a series or volume on lnori.com")
        kind, sid, slug = link.groups()
        html = None
        if kind == "book":
            about = _about(_soup(net.page(f"{_SITE}/book/{sid}/{slug or ''}")))
            sid = next((str(p.get("value")) for p in about.get("additionalProperty") or [] if p.get("name") == "series_id"), "")
            if not sid.isdecimal():
                raise SourceError("lnori.com does not say which series this volume belongs to")
        elif slug:
            try:
                html = net.page(f"{_SITE}/series/{sid}/{slug}")
            except Gone:
                pass  # spelled differently today
        if html is None:
            path = self._address(sid, net)
            if not path:
                raise Gone("lnori.com does not have this series")
            html = net.page(_SITE + path)
        return self._read(sid, _soup(html))

    def _read(self, sid: str, soup: Any) -> Series:
        about = _about(soup)
        title, own = _line(about.get("name")), _path(about.get("url"))
        if not title or not own or own[2] != sid:
            raise SourceError("lnori.com did not return this series")
        listed = [(p.get("name"), _path(p.get("url"))) for p in about.get("hasPart") or [] if isinstance(p, dict)]
        cards = [c.get("data-id") for c in soup.select(".vol-grid article.card")]
        if [m and m[2] for _n, m in listed] != cards:
            raise SourceError("lnori.com returned an incomplete list of volumes")
        labels = _labels(title, own[3] or "", [n for n, _m in listed], [m[3] or "" for _n, m in listed])
        author = _line((about.get("author") or {}).get("name"))
        description = markup.html_text(str(about.get("description") or ""))
        cover = soup.select_one('img[src*="/cover/"]')
        rows = [(m[2], label or f"Volume {n}") for n, ((_name, m), label) in enumerate(zip(listed, labels), 1)]
        return Series(
            id=sid, title=title, url=_SITE + own[0], form=LIGHT,
            authors=[author] if author and author != "Unknown" else [],
            description="" if _NO_SYNOPSIS.fullmatch(description) else description,
            tags=[t for t in map(_line, str(about.get("genre") or "").split(",")) if t], cover=cover["src"] if cover else None,
            editions=[Edition("", "Lnori", len(rows), first=rows[0][1], last=rows[-1][1])] if rows else [],
            extra={"rows": rows, "paths": {m[2]: m[0] for _n, m in listed}})

    def units(self, series: Series, edition: str, net: Net) -> List[dict]:
        return [{"sid": i, "label": label, "volume": label, "state": "open"} for i, label in series.extra["rows"]]

    def text(self, series: Series, row: dict, net: Net) -> Page:
        path = series.extra["paths"].get(row["sid"]) or f"/book/{row['sid']}/"
        soup = _soup(net.page(_SITE + path))
        return Page(_volume(soup), ident=str(_about(soup).get("id") or ""))

    def search(self, query: str, net: Net) -> List[Hit]:
        cards = _CARD.findall(net.page(f"{_SITE}/library"))
        if not cards:
            raise SourceError("lnori.com did not answer with its library")
        volume = volume_of(query)
        wanted = split_title(volume.story if volume else query)[0]
        by_title, by_author = [], []
        for attributes, inside in cards:
            a = {k: _line(unescape(v)) for k, v in re.findall(r'data-([\w-]+)="([^"]*)"', attributes)}
            link = re.search(r'href="(/series/\d+/([^"/]+))"', inside)
            if not link or not a.get("t") or not wanted or a.get("v") == "0":
                continue
            # A few series have only their Japanese title, and the English one as their slug.
            names = [a["t"]] + ([link[2].replace("-", " ").title()] if re.search("[\u3040-\u30ff\u4e00-\u9fff]", a["t"]) else [])
            fit = max(_closeness(wanted, split_title(n)[0]) for n in names)
            author = a.get("a", "") if a.get("a") != "Unknown" else ""
            if not fit and not (author and set(wanted.split()) <= set(split_title(author)[0].split())):
                continue
            cover = re.search(r'<img src="([^"]+)"', inside)
            about = re.search(r'<p class="popup-description">(.*?)</p>', inside, re.S)
            year = a.get("d", "")
            (by_title if fit else by_author).append((-fit, Hit(
                site=self.site, url=_SITE + link[1], title=a["t"], form=LIGHT, count=int(a["v"]) if a.get("v", "").isdecimal() else None,
                alt_titles=names[1:], authors=[author] if author else [], cover=unescape(cover[1]) if cover else None,
                year=int(year) if re.fullmatch(r"(?:19|20)\d\d", year) else None,
                description=markup.html_text(about[1]) if about else "")))
        return [hit for _fit, hit in sorted(by_title or by_author, key=lambda x: x[0])]
