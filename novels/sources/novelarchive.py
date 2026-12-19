"""Novels on novelarchive.st, through its JSON API.

Two kinds of entry, one of them put together here:
- A web novel is an entry with chapters. Series id = the entry's id, a chapter's sid =
  "{entry}:{row number}"; there is no other name for a row. Numbers are stored ones, not
  places in the list: a deleted row leaves a hole.
- Every volume of a light novel is an entry of its own ("Overlord, Vol. 4: The Lizardman
  Heroes"), and nothing but the title ties them together (novels/titles.py volume_of). They
  become ONE series of form LIGHT whose units are the volumes. A sid is arc and number
  ("p1v4"), so a volume uploaded again under another id or name is still the same one; the
  entry's id stands in Series.extra only.

Links: /novel?id={entry}, /reader?novel={entry}&chapter={n}. An id is 24 hex digits, small
letters only. The site ignores a fragment, and ours says what a stored link means, so that
a later run cannot decide otherwise (_link): "#volumes={key}" the series that this volume
belongs to, "#single" this entry alone although its title names a volume. The series id
comes from the key in the link, never from today's titles: whoever changes fold_title or
volume_of must keep old keys findable (_collect).

The API (/api/novels):
- ?search=&per_page=100&page=&ai_generated=exclude   `total_chapters` is the number of rows
  that have a text. "exclude" leaves machine translations in (_is_ai).
- /{id}   here `total_chapters` is the highest row number, and chapter_names[n - 1] names
  row n. Which rows are without a text is not said; a row that is missing altogether has
  the name "Chapter {n}".
- /{id}/chapters/{n}?prefetch=1   plain text, a paragraph a line; prefetch leaves the list
  of names out. "<Name>" in it is the story's, never markup.
- /{id}/sources, /{id}/sources/{s}/chapters[/{n}]   copies of other sites, as HTML with
  pictures and italics.

Facts that cost something to get wrong:
- A search that matches much is cut without a word: "overlord" gives 189 entries on two
  pages, with 7 of its 16 volumes. "Overlord, Vol." gives all 16. "vol" does not find
  "Volume", and one series can have both spellings, so both are asked for (_SPELLINGS).
- The search wants every word of the query as the title spells it, commas and quotes aside:
  "so im a spider" finds nothing. A straight apostrophe finds a curly one.
- Plain text has lost pictures, italics, headings and scene breaks without a trace. A row
  that was only a picture or a title page answers 404 "Chapter does not exist".
- The copy with pictures is gone for most volumes, and another copy can be another book
  (Spice and Wolf 4 was offered with volume 1), see _copy.
- Rows of something else can stand between a volume's own: one has 300 of a fan work. Its
  own are named "Chapter {n}", see _Held.
- A novel that was taken away and a row without a text both answer 404, so a volume that
  comes out with fewer texts than the search counted is checked and asked for again (_volume).
- `preferred_source` is set on most published volumes, also where that copy is gone, and on
  hardly anything else. A volume without it can be a published one or somebody's own, and
  fans give their own volumes a famous series' name and its next numbers (_sort).
- No field says web or light novel, nothing is locked, and no length is stated.
"""
from __future__ import annotations

import contextlib
import re
import time
import zlib
from collections import Counter
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit

from novels import clean, markup
from novels.search import Hit
from novels.sources import LIGHT, UNKNOWN, BadBody, Edition, Empty, Gone, Net, Page, Series, Source, SourceError
from novels.text import words
from novels.titles import Vol, split_title, volume_of

_SITE = "https://novelarchive.st"
_API = f"{_SITE}/api/novels"
_ID = re.compile(r"[0-9a-f]{24}")
_MTL = re.compile(r"\W*MTL\b[\s\]):\u2013-]*(?=.)", re.I)
_SPELLINGS = ("Vol.", "Volume")
_PAGES = 5        # of one search; a series that needs more cannot be told from the rest
_FRESH = 300.0    # seconds that an entry is believed to be there since it last answered
_MANY = 60        # parts; the largest clean volume seen has fewer
_NO_NUMBER = 10000  # a volume "number" from here on is a date or nonsense
_YEARS = 50       # arcs from here on are years of the calendar, which do not begin at 1
# The search has a few seconds for the whole site (sites/search_orchestrator.py
# DEFAULT_PER_SITE_TIMEOUT_S), and one answer too late loses them all.
_MORE, _MORE_SECONDS = 2, 4.0
# What people add to a title to say which version they want. The site would look for it in the titles.
_VERSION = re.compile(r"\s*(?:[(\[]\s*(?:ln|wn|(?:light|web)\s*novel)\s*[)\]]|\s(?:ln|wn|(?:light|web)\s*novel)(?=\s+vol|$))", re.I)
# Words that may have lost an apostrophe on their way into a query: "im", "whats", "gods".
_CLIPPED = re.compile(r"\w+(?:[smtd]|re|ve|ll)", re.I)

_now = time.monotonic  # the tests' clock


class _Entry(NamedTuple):
    id: str
    title: str
    count: int          # rows with a text; 0: not known
    vol: Optional[Vol]  # None also for a machine translation, which is never collected
    ai: bool
    raw: dict


def _line(value: Any) -> str:
    return " ".join(str(value or "").split())


def _list(value: Any) -> List[str]:
    return [x for x in map(_line, str(value or "").split(",")) if x]


def _is_ai(title: str, genres: Any) -> bool:
    return bool(_MTL.match(title)) or "MTL" in map(str.upper, _list(genres))


def _entry(raw: dict, counted: bool = True) -> _Entry:
    """`counted`: `raw` is of a search, whose total_chapters counts texts."""
    title = _line(raw.get("title"))
    ai = _is_ai(title, raw.get("genres"))
    vol = None if ai else volume_of(title)
    return _Entry(str(raw["id"]), title, int(raw.get("total_chapters") or 0) if counted else 0,
                  vol if vol and vol.number < _NO_NUMBER else None, ai, raw)


def _published(e: _Entry) -> bool:
    return bool(e.raw.get("preferred_source"))


def _names(e: _Entry) -> List[str]:
    """The people of a volume: "Kugane Maruyama and so-bin, so-bin"."""
    return [n for n in dict.fromkeys(map(_line, re.split(r",|\band\b|&", str(e.raw.get("author") or "")))) if n and n != "Unknown"]


def _about(raw: dict) -> str:
    return "\n\n".join(filter(None, map(_line, str(raw.get("description") or "").splitlines())))


# -- the volumes of one series -------------------------------------------------------------

def _series_id(key: str) -> str:
    """For folder names, so plain letters and short. What this loses comes back as a checksum."""
    slug = "-".join(re.findall(r"[a-z0-9]+", key))[:48].strip("-")
    parts = ["vols", slug] if slug.replace("-", " ") == key else ["vols", slug, f"{zlib.crc32(key.encode()):08x}"]
    return "-".join(filter(None, parts))


def _address(entry: str, key: str) -> str:
    return f"{_SITE}/novel?id={entry}#volumes={quote(key.replace(' ', '-'))}"


def _place(v: Vol) -> str:
    return f"p{v.arc[0]}v{v.number:g}"


def _volume_name(v: Vol) -> str:
    """"Volume 4", "Part 5 Volume 6"."""
    return (f"{v.arc[1].split()[0]} {v.arc[0]} " if v.arc[1] else "") + f"Volume {v.number:g}"


class _Sorted(NamedTuple):
    """The entries of one series."""
    volumes: Dict[str, _Entry]  # by sid, in reading order
    twice: List[_Entry]         # further uploads of these
    others: List[_Entry]        # somebody else's work under the series' name


def _sort(found: Iterable[_Entry], trusted: str = "") -> _Sorted:
    """Of two entries for one volume the published one stays, then the first upload, or every
    re-upload would change the book. Somebody else's work is what nothing calls published and
    whose author is none of the published volumes' people; where none is published, whose
    author has only this one. So a fan's two volumes do not vouch for each other. The author
    alone proves nothing, because some volumes name only the illustrator. `trusted`: the entry
    in a stored link, which is never left out."""
    entries = sorted(found, key=lambda e: (not _published(e), e.id))
    marked = [e for e in entries if _published(e)]
    people = Counter(n for e in marked or entries for n in _names(e) or ([] if marked else [""]))
    enough = 1 if marked else 2
    out = _Sorted({}, [], [])
    for e in entries:
        if len(entries) > 1 and not _published(e) and e.id != trusted and (
                "Fan-Fiction" in _list(e.raw.get("genres")) or all(people[n] < enough for n in _names(e) or [""])):
            out.others.append(e)
        elif _place(e.vol) in out.volumes:
            out.twice.append(e)
        else:
            out.volumes[_place(e.vol)] = e
    return out._replace(volumes=dict(sorted(out.volumes.items(), key=lambda x: (x[1].vol.arc[0], x[1].vol.number))))


def _runs(numbers: List[int]) -> str:
    """"3, 6, 9-11"."""
    out: List[List[int]] = []
    for n in numbers:
        if out and out[-1][1] == n - 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return ", ".join(str(a) if a == z else f"{a}-{z}" for a, z in out)


def _missing(volumes: Iterable[Vol]) -> List[str]:
    arcs: Dict[int, Tuple[str, set]] = {}
    for v in volumes:
        arcs.setdefault(v.arc[0], (v.arc[1].split()[0] if v.arc[1] else "", set()))[1].add(v.number)
    out = []
    for n in range(1, max(arcs) + 1) if max(arcs) < _YEARS else sorted(arcs):
        word, there = arcs.get(n) or (next((w for w, _n in arcs.values() if w), ""), None)
        lost = [] if there is None else [x for x in range(1, int(max(there)) + 1) if x not in there]
        if there is None:
            out.append(f"{word} {n}")
        elif lost:
            out.append((f"{word} {n} " if word else "") + f"Volume {_runs(lost)}")
    return out


# -- the source ----------------------------------------------------------------------------

class _Held:
    """What is already read of a volume, and which of its rows are its own."""

    def __init__(self, novel: dict) -> None:
        self.novel = novel
        self.copy: Optional[set] = None               # rows to take from the copy with pictures; None: not looked yet
        # number -> (blocks, removed, from the copy, had words); None: no text behind it
        self.rows: Dict[int, Optional[tuple]] = {}
        self.again = False                            # rows without words have been asked for twice
        self.names = names = [_line(n) for n in novel["chapter_names"]]
        self.own = {n for n, name in enumerate(names, 1) if name == f"Chapter {n}"}
        foreign = [name for n, name in enumerate(names, 1) if n not in self.own]
        # Both volumes that were met with others mixed in have hundreds of those. A few rows of
        # this name among not so many with real ones are only the holes in the list: to take
        # them for the book would throw the book away.
        self.mixed = bool(self.own and foreign) and (len(self.own) >= len(foreign) or bool(novel.get("preferred_source")) and (
            len(names) > _MANY or any(map(_MTL.match, foreign))))
        self.named = not self.mixed and len(self.own) < len(names)  # the names are the titles of its chapters
        if self.named:
            self.own = set(range(1, len(names) + 1))

    def todo(self) -> List[int]:
        # Where others are mixed in, the copy alone knows which rows are the volume's.
        return sorted((self.copy if self.mixed and self.copy else self.own | self.copy) - self.rows.keys())


class NovelArchive(Source):
    site = "novelarchive"
    # Pictures and italics only where a volume's copy is still there, which is the exception.
    keeps = frozenset()

    def __init__(self) -> None:
        self._there: Dict[str, float] = {}  # entry -> when it last answered
        self._held: Optional[_Held] = None  # of a volume that failed, so that a second ask repeats only the rest

    # -- requests --
    def _ask(self, net: Net, path: str) -> dict:
        data = net.json(_API + path)
        if not isinstance(data, dict):
            raise BadBody("novelarchive.st did not answer as expected")
        return data

    def _novel(self, entry: str, net: Net) -> dict:
        novel = self._ask(net, f"/{entry}").get("novel")
        if not isinstance(novel, dict) or novel.get("id") != entry or not _line(novel.get("title")) or not isinstance(novel.get("chapter_names"), list):
            raise BadBody("novelarchive.st did not return this novel")
        if len(novel["chapter_names"]) < int(novel.get("total_chapters") or 0):  # the two have always been equal
            raise BadBody("novelarchive.st returned an incomplete chapter list")
        self._there[entry] = _now()
        return novel

    def _found(self, query: str, net: Net, page: int = 1) -> Tuple[List[_Entry], int]:
        """(one page of a search without the empty entries, number of pages)."""
        data = self._ask(net, "?" + urlencode({"search": query, "per_page": 100, "page": page, "ai_generated": "exclude"}))
        novels, pages = data.get("novels"), (data.get("pagination") or {}).get("total_pages")
        if not isinstance(novels, list) or not isinstance(pages, int):
            raise SourceError("novelarchive.st did not answer the search")
        entries = [_entry(n) for n in novels if isinstance(n, dict) and n.get("id")]
        return [e for e in entries if e.title and e.count], pages

    # -- links --
    @staticmethod
    def _link(url: str) -> Tuple[str, Optional[str]]:
        """(entry, what our fragment says: the key of a series, "" for the entry alone, None
        when the link is not one of ours)."""
        u = urlsplit(url)
        name = {"/novel": "id", "/reader": "novel"}.get(u.path.rstrip("/"))
        entry = (parse_qs(u.query).get(name or "") or [""])[0].strip().lower()
        if not _ID.fullmatch(entry):
            raise SourceError("this is not a link to a novel on novelarchive.st")
        kind, _, key = u.fragment.partition("=")
        key = _line(unquote(key).replace("-", " "))
        return entry, key if kind == "volumes" and key else "" if kind == "single" else None

    def series(self, url: str, net: Net) -> Series:
        entry, key = self._link(url)
        try:
            novel: Optional[dict] = self._novel(entry, net)
        except Gone:
            if not key:
                raise
            novel = None  # only the volume that the link names was taken away
        mine = _entry(novel, counted=False) if novel else None
        if key:
            return self._volumes(key, self._collect(key, mine, net))
        if key is None and mine.vol:  # a link from outside: is this entry one volume of a series?
            found = self._collect(None, mine, net)
            if mine.id not in [e.id for e in found.others] and (len(found.volumes) > 1 or _published(mine)):
                return self._volumes(mine.vol.key, found)
        return self._single(mine)

    def _collect(self, key: Optional[str], mine: Optional[_Entry], net: Net) -> _Sorted:
        """The volumes of a series: the stored `key`'s, else those of the entry in the link."""
        now = mine.vol if mine else None
        if now and key in (None, now.key):
            asks = [(now.story, now.key)]
        else:
            # The key has lost its punctuation, which the search wants, but its longest word is
            # spelled like that in the titles. And all volumes may have been given another name.
            asks = [(key, key), (max(key.split(), key=len), key), *([(now.story, now.key)] if now else [])]
        for story, wanted in dict.fromkeys(asks):
            found = {}
            for spelling in _SPELLINGS:
                page, pages = 0, 1
                while page < pages:
                    page += 1
                    entries, pages = self._found(f"{story}, {spelling}", net, page)
                    if pages > _PAGES:
                        raise SourceError(f"too many entries on novelarchive.st are named like \"{story}\" to find its volumes")
                    found.update((e.id, e) for e in entries if e.vol and e.vol.key == wanted)
            if mine and now and now.key == wanted:
                mine = found.setdefault(mine.id, mine)  # the search can be behind
            out = _sort(found.values(), mine.id if key and mine else "")
            if out.volumes or out.others and not key:
                return out
        raise Gone("novelarchive.st does not have the volumes of this series any more")

    # -- the two kinds of series --
    def _single(self, e: _Entry) -> Series:
        names = [_line(n) or f"Chapter {i}" for i, n in enumerate(e.raw["chapter_names"], 1)]
        author = _line(e.raw.get("author"))
        ai = e.ai or sum(bool(_MTL.match(n)) for n in names) > len(names) / 2
        return Series(
            id=e.id, title=e.title, url=f"{_SITE}/novel?id={e.id}" + ("#single" if volume_of(e.title) else ""), form=UNKNOWN,
            authors=[author] if author and author != "Unknown" else [], description=_about(e.raw), tags=_list(e.raw.get("genres")),
            status=e.raw.get("release_status"), cover=f"{_API}/{e.id}/cover",
            editions=[Edition("", "Novel Archive", len(names), ai=ai, first=names[0], last=names[-1])] if names else [],
            extra={"names": names}, remarks=["This site has plain text only, without italics and pictures."])

    def _volumes(self, key: str, found: _Sorted) -> Series:
        every = list(found.volumes.values())
        first, last = every[0], every[-1]
        shared = Counter(n for e in every for n in _names(e))
        missing = _missing(e.vol for e in every)
        twice = dict.fromkeys(_volume_name(e.vol) for e in found.twice)
        return Series(
            # No status: each volume says "completed", and a check of the library skips what is.
            id=_series_id(key), title=first.vol.story, url=_address(first.id, key), form=LIGHT,
            authors=[n for n in shared if shared[n] * 2 >= len(every)] or _names(first), description=_about(first.raw),
            tags=_list(first.raw.get("genres")), cover=f"{_API}/{first.id}/cover",
            editions=[Edition("", "Novel Archive", len(every), first=_volume_name(first.vol), last=_volume_name(last.vol))],
            extra={"volumes": found.volumes},
            remarks=[*([f"Not on this site: {'; '.join(missing)}."] if missing else []),
                     *([f"On this site twice, one upload is taken: {', '.join(twice)}."] if twice else []),
                     *(f"Left out, it looks like the work of somebody else: {e.title}" for e in found.others),
                     "Most volumes here are plain text: pictures, italics and scene breaks are missing."])

    def units(self, series: Series, edition: str, net: Net) -> List[dict]:
        if series.form == LIGHT:
            return [{"sid": sid, "label": _volume_name(e.vol) + (f": {e.vol.subtitle}" if e.vol.subtitle else ""),
                     "volume": _volume_name(e.vol), "state": "open"} for sid, e in series.extra["volumes"].items()]
        return [{"sid": f"{series.id}:{n}", "label": name, "volume": "", "state": "open"} for n, name in enumerate(series.extra["names"], 1)]

    def facts(self, series: Series, edition: str) -> Dict[str, Any]:
        return {"parts": {sid: e.count for sid, e in series.extra["volumes"].items() if e.count}} if series.form == LIGHT else {}

    # -- texts --
    def text(self, series: Series, row: dict, net: Net) -> Page:
        if series.form == LIGHT:
            e = series.extra["volumes"].get(row["sid"])
            if e is None:
                raise Gone("novelarchive.st does not have this volume")
            return self._volume(e, net)
        entry, _, n = row["sid"].partition(":")
        c = self._row(entry, n, net)
        return Page(markup.line_blocks(c["content"]), ident=f"{entry}:{c.get('number')}")

    def _row(self, entry: str, n: Any, net: Net) -> dict:
        try:
            data = self._ask(net, f"/{entry}/chapters/{n}?prefetch=1")
        except Gone as e:
            # A novel that was taken away answers 404 too, and Empty is final.
            if _now() - self._there.get(entry, -_FRESH) >= _FRESH:
                self._novel(entry, net)
            raise Empty("the site has no text for it") from e
        c = data.get("chapter")
        if not isinstance(c, dict) or not isinstance(c.get("content"), str) or (data.get("novel") or {}).get("id") != entry:
            raise BadBody("novelarchive.st returned no text")
        self._there[entry] = _now()
        return c

    def _copy(self, held: _Held, count: int, net: Net) -> set:
        """The rows of the copy with pictures and italics, none when there is none to be
        trusted: only the one that the volume was made from, with no row that the volume does
        not have, and with no fewer than the site has texts of it (`count`)."""
        entry, source = held.novel["id"], held.novel.get("preferred_source")
        if not source:
            return set()
        try:
            if source not in [s["id"] for s in self._ask(net, f"/{entry}/sources")["sources"]]:
                return set()
            rows = {c["number"] for c in self._ask(net, f"/{entry}/sources/{quote(source, safe='')}/chapters")["chapters"]}
        except Gone:
            return set()
        except (KeyError, TypeError) as e:
            raise BadBody("novelarchive.st did not answer as expected") from e
        return set() if not rows or min(rows) < 1 or max(rows) > len(held.novel["chapter_names"]) or (not held.mixed and len(rows) < count) else rows

    def _part(self, held: _Held, n: int, net: Net) -> Optional[tuple]:
        """One of _Held.rows. Cleaned here, since nobody can find a row's first and last lines
        in the whole volume."""
        entry, title = held.novel["id"], held.names[n - 1] if held.named else ""
        blocks = None
        if n in held.copy:
            try:
                c = self._ask(net, f"/{entry}/sources/{quote(held.novel['preferred_source'], safe='')}/chapters/{n}")
                if c.get("number") != n or not isinstance(c.get("content_html"), str):
                    raise BadBody("novelarchive.st returned another part")
                blocks = markup.html_blocks(c["content_html"])
            except Gone:
                held.copy.discard(n)  # taken away just now
        copied = bool(blocks)
        # The copy can have nothing, or only the picture, where the site does have a text.
        if not copied or (held.again and n in held.own and not words(blocks)):
            plain = []
            if n in held.own:
                with contextlib.suppress(Empty):
                    plain = markup.line_blocks(self._row(entry, n, net)["content"])
            if not plain and not copied:
                return None
            blocks, copied = (blocks or []) + plain, not plain
        had = bool(words(blocks))
        for b in blocks:
            if b[0] == "img":
                b[1] = urljoin(_SITE, b[1])
        blocks, removed = clean.clean_part(blocks, title, rules=self.rules)
        if title and blocks and blocks[0][0] != "h":
            blocks.insert(0, ["h", "", title, []])
        return blocks, removed, copied, had

    def _volume(self, e: _Entry, net: Net) -> Page:
        if self._held is None or self._held.novel["id"] != e.id:
            self._held = None
            self._held = _Held(self._novel(e.id, net))
        held = self._held
        if held.copy is None:
            held.copy = self._copy(held, e.count, net)
        while todo := held.todo():
            held.rows[todo[0]] = self._part(held, todo[0], net)
        there = sum(part is not None and part[3] for part in held.rows.values())
        if None in held.rows.values() and (held.mixed or not e.count or there < e.count):
            self._novel(e.id, net)  # taken away while it was read, its rows look just like those without a text
        if not held.mixed and there < e.count and not held.again:
            held.again = True
            for n in [n for n, part in held.rows.items() if part is None or not part[3]]:
                del held.rows[n]
            raise BadBody(f"the site counts {e.count} parts with a text, and only {there} were to be had")
        blocks: list = []
        removed: list = []
        parts = plain = last = 0
        for n, part in sorted(held.rows.items()):
            if part is None:
                continue
            removed += part[1]
            if not part[0]:
                continue
            if blocks and not part[2] and not _runs_on(blocks[-1], part[0][0], n == last + 1):
                blocks.append(["p", "break", "* * *", []])
            blocks += part[0]
            last = n
            if words(part[0]):
                parts += 1
                plain += not part[2]
        if not blocks:
            raise BadBody("none of its parts has a text")
        self._held = None
        remarks = []
        if plain:
            remarks.append(("only its plain text is to be had" if plain == parts else f"of {plain} of its {parts} parts only the plain text is to be had")
                           + ": pictures, italics and scene breaks are missing")
        if held.mixed:
            left = [name for n, name in enumerate(held.names, 1) if n not in held.rows]
            remarks.append(f"the site has mixed parts of something else into it. {len(left)} were left out: "
                           + ", ".join(f"\"{name}\"" for name in left[:3]) + (", ..." if len(left) > 3 else ""))
        elif there < e.count:
            remarks.append(f"the site counts {e.count} parts with a text, and only {there} were to be had")
        if parts > _MANY:
            remarks.append(f"it has {parts} parts, more than a volume usually has: some may be of another book")
        elif held.named and _published(e):
            remarks.append("its parts have names of their own, as hardly any volume here: some may be of another book")
        return Page(blocks, remarks=remarks, parts=parts, lacking=not held.mixed and there < e.count, removed=removed)

    # -- search --
    def search(self, query: str, net: Net) -> List[Hit]:
        query = " ".join(_VERSION.sub(" ", query).split()) or query
        start, asked = _now(), split_title(query)[0].split()
        entries, pages = self._found(query, net)
        if not entries and pages <= 1:
            rest = " ".join(w for w in query.split() if not _CLIPPED.fullmatch(w))
            if rest == " ".join(query.split()) or not re.search(r"\w{4}", rest):
                return []
            query = rest
            found, pages = self._found(query, net)
            entries = [e for e in found if any(set(asked) <= set(split_title(t)[0].split()) for t in (e.title, *self._also(e)))]
        for more in self._unfinished(query, entries, pages)[:_MORE]:
            if _now() - start > _MORE_SECONDS:
                break
            try:
                found = self._found(more, net)[0]
            except SourceError:
                break  # what is found already counts for more
            there = {e.id for e in entries}
            entries += [e for e in found if e.id not in there and e.vol]
        return self._hits(entries)

    @staticmethod
    def _unfinished(query: str, entries: List[_Entry], pages: int) -> List[str]:
        """Searches for the volumes that this one did not give: of everything named like the
        query when it was cut, else of the series that the query names along with something
        more, which only some of its volumes have ("Overlord, Vol. 4")."""
        named, stories = volume_of(query), Counter()
        if pages > 1:
            stories[named.story if named else query] = 1
        else:
            wanted = set(split_title(query)[0].split())
            stories.update(e.vol.story for e in entries if e.vol and set(split_title(e.vol.story)[0].split()) < wanted)
        more = [f"{story}, {s}" for story, _n in stories.most_common() for s in _SPELLINGS]
        return [m for m in more if split_title(m) != split_title(query)]

    @staticmethod
    def _also(e: _Entry) -> List[str]:
        return [n for n in map(_line, e.raw.get("associated_names") or []) if n]

    def _hits(self, entries: List[_Entry]) -> List[Hit]:
        series: Dict[str, List[_Entry]] = {}
        for e in entries:
            if e.vol:
                series.setdefault(e.vol.key, []).append(e)
        out, shown = [], set()
        found = {key: _sort(es) for key, es in series.items()}
        for e in entries:
            s = found.get(e.vol.key) if e.vol else None
            # A single volume that nothing calls published can be anybody's: series() looks.
            if s is None or e in s.others or (len(s.volumes) == 1 and not _published(e)):
                out.append(self._hit(e, []))
            elif e.vol.key not in shown:
                shown.add(e.vol.key)
                volumes = list(s.volumes.values())
                out.append(self._hit(volumes[0], volumes))
        return out

    def _hit(self, e: _Entry, volumes: List[_Entry]) -> Hit:
        cover, also = e.raw.get("cover_url"), Counter(n for v in volumes or [e] for n in self._also(v))
        m = _MTL.match(e.title) if e.ai else None
        title = e.vol.story if volumes else e.title[m.end():] if m else e.title
        author = _line(e.raw.get("author"))
        return Hit(
            site=self.site, url=_address(e.id, e.vol.key) if volumes else f"{_SITE}/novel?id={e.id}", title=title,
            form=LIGHT if volumes else UNKNOWN, count=len(volumes) or e.count, ai=e.ai,
            # A volume can carry the name of another one, but hardly half of them do.
            alt_titles=[n for n in also if n != title and also[n] * 2 >= len(volumes)][:4],
            authors=_names(e) if volumes else [author] if author and author != "Unknown" else [],
            cover=urljoin(_SITE, cover) if cover else None, status=None if volumes else e.raw.get("release_status"), description=_about(e.raw)[:600])


def _runs_on(before: list, after: list, next_row: bool) -> bool:
    """Two plain parts follow each other without a mark. Their titles were pictures or have
    been lost, so nearly always a chapter begins there; but long chapters are cut into files
    anywhere, also inside a sentence."""
    if {"h", "img"} & {before[0], after[0]} or "break" in (before[1], after[1]):
        return True
    return next_row and bool(re.search(r"[\w,;-]$", before[2])) and after[2][:1].islower()
