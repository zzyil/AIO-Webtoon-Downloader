"""Novels on atsu.moe. The comic side is sites/atsumaru.py; nothing here is shared
with it, so a change for novels cannot change which scan a comic gets.

The API (read from the site's own reader, 2026-12-18):
- /api/manga/page?id=          details; `medium` is "Novel" (`type` says Manga).
- /api/manga/allChapters?mangaId=   every row of every group, with
  `scanlationMangaId` (the edition), `title`, `index`.
- /api/read/novelChapter?mangaId=&chapterId=   {readNovelChapter: {paragraphs,
  kinds, marks, images, wordCount}}. `kinds` may be shorter or empty; a mark is
  {at: paragraph, from, to (exclusive), style}; an image goes BEFORE paragraph `at`.

Facts that cost something to get wrong:
- `number` is no identity and no label: 447 rows of one title are 776 + k/448, and
  all of them change when a row is added. Only `id` names a row.
- `index` counts inside one group and holds the upstream site's mistakes (chapter
  266 after 269). It is still the best order there is; nothing is re-sorted here.
- Two groups with touching ranges are not one translation (group texts differ, and
  one group numbers a title one ahead of the other).
- Ids are case-sensitive and may start with "-" or "_".
- Search documents (/collections/…/search, at most 250 a page): `chapterCount` is the
  largest group's count, 0 when there is nothing to read; `officialTranslation` says
  that one exists somewhere, not that this text is it; "NovelFire" as an author is the
  site the text was copied from. "(Volume)" also ends comic titles.
"""
from __future__ import annotations

import re
from typing import Any, List, Optional
from urllib.parse import quote, urlencode, urlparse

from novels.search import Hit
from novels.sources import BadBody, Edition, LIGHT, Net, Page, Rules, Series, Source, SourceError, UNKNOWN

_API = "https://atsu.moe/api"
_STATIC = "https://cdn.atsu.moe/static/"


def _static(path: Any) -> Optional[str]:
    if not isinstance(path, str) or not path:
        return None
    path = path.lstrip("/")
    return _STATIC + (path[len("static/"):] if path.startswith("static/") else path)


def _rows(value: Any) -> List[dict]:
    return [x for x in value or [] if isinstance(x, dict)] if isinstance(value, list) else []


def _place(row: dict) -> float:
    return row["index"] if isinstance(row.get("index"), (int, float)) else float("inf")


_MTL = "MTL - "  # nothing else on the site tells a machine translation apart


def _form(title: str) -> str:
    """One row per book on these entries; `hasVolumes` is false on them."""
    return LIGHT if title.lower().endswith("(volume)") else UNKNOWN


def _plain(markdown: str) -> str:
    """A synopsis without its links and emphasis. A lone * or _ stays: F**k."""
    s = re.sub(r"\[([^\]\n]+)\]\([^()\s]*(?:\([^()\s]*\)[^()\s]*)*\)", r"\1", markdown)
    return re.sub(r"(?<![\w*])(\*{1,3})(?=[^\s*])([^*\n]*[^\s*])\1(?![\w*])", r"\2", s)


# An uploader's page footer on volumes made from a PDF, glued to the end of a page's last
# paragraph or to the start of the next: "... spoke. 7 Name | site.com". The number is the
# page's only when it fits the page before (novels/clean.py _tails).
_FOOTER = r"(?P<page>\d{1,4})? ?(?P<name>\b[^\W\d]\w* \| [\w-]+\.com)"


class AtsuNovels(Source):
    site = "atsumaru"
    keeps = frozenset({"italics", "pictures", "count"})
    rules = Rules(lines=(re.compile(r"\W*oceanofpdf\.com\W*"),),
                  tails=(re.compile(rf"\s*{_FOOTER}$"), re.compile(rf"^{_FOOTER}(?:\s+|$)")))

    def _id(self, url: str) -> str:
        parts = [p for p in urlparse(url).path.split("/") if p]
        # /manga/<id>, and a reader link /read/<id>/<chapter>
        if len(parts) >= 2 and parts[0] in ("manga", "read", "novel"):
            return parts[1]
        raise SourceError("this is not a link to a series on atsu.moe")

    def series(self, url: str, net: Net) -> Series:
        sid = self._id(url)
        page = net.json(f"{_API}/manga/page?id={quote(sid, safe='')}")
        m = page.get("mangaPage") if isinstance(page, dict) else None
        if not isinstance(m, dict) or not m.get("title"):
            raise SourceError("atsu.moe did not return this series")
        rows = self._all(sid, net)
        counts: dict = {}
        for r in rows:
            counts[r["scanlationMangaId"]] = counts.get(r["scanlationMangaId"], 0) + 1
        names = {s.get("id"): s.get("name") for s in _rows(m.get("scanlators"))}
        people = _rows(m.get("authors"))
        authors = [p["name"] for p in people if p.get("name") and p.get("type") == "Author"]
        ends: dict = {}
        for r in sorted(rows, key=_place):
            ends.setdefault(r["scanlationMangaId"], []).append(" ".join(str(r.get("title") or "").split()))
        poster = m.get("poster")
        title = str(m["title"]).strip()
        return Series(
            id=sid, title=title, url=f"https://atsu.moe/manga/{sid}",
            form=_form(title),
            authors=authors or [p["name"] for p in people if p.get("name")],
            description=_plain(str(m.get("synopsis") or "")),
            # "Unweighted" must stay: some titles have nothing else.
            tags=[g["name"] for g in _rows(m.get("genres")) if g.get("name") and g.get("weight") != "Incidental"],
            status=m.get("status"), cover=_static(poster.get("image") if isinstance(poster, dict) else poster),
            editions=sorted((Edition(i, names.get(i) or i, n, ai=title.startswith(_MTL), first=ends[i][0], last=ends[i][-1])
                             for i, n in counts.items()), key=lambda e: -e.count),
            extra={"rows": rows})

    def search(self, query: str, net: Net) -> List[Hit]:
        data = net.json("https://atsu.moe/collections/manga/documents/search?" + urlencode({
            "q": query, "query_by": "title,englishTitle,otherNames", "per_page": 50, "filter_by": "medium:=Novel"}))
        if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
            raise SourceError("atsu.moe did not answer the search")
        out = []
        for d in _rows([h.get("document") for h in _rows(data["hits"])]):
            title, count = str(d.get("title") or "").strip(), d.get("chapterCount")
            if not d.get("id") or not title or count == 0 or d.get("medium") != "Novel":
                continue
            # The list is padded with respellings, all of them in small Latin letters.
            names = [n for n in (d.get("englishTitle"), *(d.get("otherNames") or [])) if isinstance(n, str)
                     and n.strip() and n != title and not (n == n.lower() and re.search("[a-z]", n))]
            out.append(Hit(
                site=self.site, url=f"https://atsu.moe/manga/{d['id']}", title=title.removeprefix(_MTL), form=_form(title),
                count=count if isinstance(count, int) else None, ai=title.startswith(_MTL), alt_titles=names[:4],
                authors=[a for a in d.get("authors") or [] if isinstance(a, str) and a != "NovelFire"],
                cover=_static(d.get("posterMedium") or d.get("poster")),
                year=d["year"] if isinstance(d.get("year"), int) else None, status=d.get("status"),
                description=_plain(str(d.get("synopsis") or ""))[:600]))
        return out

    def _all(self, sid: str, net: Net) -> List[dict]:
        data = net.json(f"{_API}/manga/allChapters?mangaId={quote(sid, safe='')}")
        rows = data.get("chapters") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise SourceError("atsu.moe returned no chapter list")
        return [{**r, "scanlationMangaId": str(r.get("scanlationMangaId") or "")} for r in _rows(rows) if r.get("id")]

    def units(self, series: Series, edition: str, net: Net) -> List[dict]:
        rows = [r for r in series.extra["rows"] if r["scanlationMangaId"] == edition]
        rows.sort(key=_place)
        out = []
        for n, r in enumerate(rows, 1):
            label = " ".join(str(r.get("title") or "").replace("\ufe0f", "").split()) or f"Chapter {n}"
            out.append({"sid": str(r["id"]), "label": label, "volume": label if series.form == LIGHT else "", "state": "open"})
        return out

    def text(self, series: Series, row: dict, net: Net) -> Page:
        data = net.json(f"{_API}/read/novelChapter?mangaId={quote(series.id, safe='')}&chapterId={quote(row['sid'], safe='')}")
        c = data.get("readNovelChapter") if isinstance(data, dict) else None
        if not isinstance(c, dict) or not isinstance(c.get("paragraphs"), list):
            raise BadBody("atsu.moe returned no text")
        want = c.get("wordCount")
        # Equal to the words of the paragraphs on every sample.
        return Page(to_blocks(c), stated=want if isinstance(want, int) else None)


def to_blocks(c: dict) -> list:
    paragraphs = [p if isinstance(p, str) else "" for p in c["paragraphs"]]
    kinds = c.get("kinds") if isinstance(c.get("kinds"), list) else []
    marks: dict = {}
    for m in _rows(c.get("marks")):
        try:
            marks.setdefault(int(m["at"]), []).append([int(m["from"]), int(m["to"]), m["style"]])
        except (KeyError, TypeError, ValueError):
            continue
    def at_(i: dict) -> float:
        try:
            return float(i.get("at") or 0)
        except (TypeError, ValueError):
            return float("inf")
    images = sorted((i for i in _rows(c.get("images")) if i.get("key")), key=at_)
    blocks: list = []

    def pictures(upto: float) -> None:
        while images and at_(images[0]) <= upto:
            i = images.pop(0)
            blocks.append(["img", _static(i["key"]), str(i.get("alt") or ""), str(i.get("caption") or "")])
    for at, text in enumerate(paragraphs):
        pictures(at)
        kind = kinds[at] if at < len(kinds) else ""
        # JavaScript counts UTF-16 units; they differ from ours after an emoji.
        mine = marks.get(at, [])
        if mine and any(ord(ch) > 0xFFFF for ch in text):
            pos = []
            for i, ch in enumerate(text):
                pos += [i] * (2 if ord(ch) > 0xFFFF else 1)
            pos.append(len(text))
            mine = [[pos[min(max(a, 0), len(pos) - 1)], pos[min(max(b, 0), len(pos) - 1)], s] for a, b, s in mine]
        blocks.append(["p", kind or "", text, mine])
    pictures(float("inf"))
    return blocks
