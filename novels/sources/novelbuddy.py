"""Novels on novelbuddy.me, through its JSON API.

Links: /titles/{id}-{slug}, a reader link with /{chapter id}-{slug} behind it, and the old
/{slug} and /{slug}/{chapter slug}, which redirect to these. An id ends at the first "-"
and is case-sensitive; the API takes nothing but the id.

The API ({success, data, message} around everything):
- /titles/{id}   details, with the newest 50 chapters only.
- /titles/{id}/chapters   the whole list in one answer, newest first.
- /titles/{id}/chapters/{chapter id}   `content` (HTML) and `word_count`.
- /titles/search?q=&limit=&page=   `q` up to 200 characters, `limit` up to 100.

Facts that cost something to get wrong:
- A row is named by its id, an encoded row number of the site's database. `number` is an
  order: two rows can share one, with the same text or with another.
- An import of the whole title anew gives its rows new ids (seen on one title).
- `word_count` is exact once tags, named and decimal entities count as spaces (_counted):
  "don&apos;t" is two words.
- No field says web or light novel, and "(LN)" titles are split into chapters like any
  other. A few titles have whole volumes as rows (_whole_volumes).
- Nothing is locked here, and no text but those of such volumes has had a picture, from
  another host.
"""
from __future__ import annotations

import re
from html import unescape
from typing import Any, List
from urllib.parse import quote, urlencode, urlsplit

from novels import markup
from novels.search import Hit
from novels.sources import LIGHT, UNKNOWN, BadBody, Edition, Empty, Net, Page, Series, Source, SourceError

_SITE = "https://novelbuddy.me"
_API = "https://api.novelbuddy.me"
_ID = re.compile(r"[A-Za-z0-9]+")
_MTL = re.compile(r"MTL\b[\s-]*(?=.)")  # always in the name; `is_mtl` is in search results only
_VOLUME = re.compile(r"vol(?:ume)?\.?\s*(\d+(?:\.\d+)?)", re.I)


def _name(value: Any) -> str:
    """A name as the reader sees it: "&#039;" and U+200C around every word occur."""
    return " ".join(re.sub("[\u200b-\u200d\ufeff]", "", unescape(str(value or ""))).split())


def _names(value: Any) -> List[str]:
    """Lists of {"name": ...} repeat themselves."""
    return list(dict.fromkeys(filter(None, (_name(x.get("name")) for x in value or [] if isinstance(x, dict)))))


def _whole_volumes(labels: List[str]) -> bool:
    """The rows are volumes: nearly all begin with "Volume N", and N moves on from row to
    row. Where a volume is split into chapters, N repeats."""
    numbers = [m[1] for m in map(_VOLUME.match, labels) if m]
    return len(labels) > 1 and len(numbers) >= 0.9 * len(labels) and len(set(numbers)) > 0.5 * len(labels)


def _counted(content: str) -> int:
    return len(re.sub(r"<[^>]+>|&(?:\w+|#\d+);", " ", content).split())


class NovelBuddy(Source):
    site = "novelbuddy"
    keeps = frozenset({"italics", "count"})

    def _ask(self, net: Net, path: str) -> dict:
        data = net.json(_API + path)
        data = data.get("data") if isinstance(data, dict) else None
        if not isinstance(data, dict):
            raise BadBody("novelbuddy.me did not answer as expected")
        return data

    def _id(self, url: str, net: Net) -> str:
        parts = [p for p in urlsplit(url).path.split("/") if p]
        if parts and parts[0] == "titles":
            m = _ID.match(parts[1]) if len(parts) > 1 else None
        elif 1 <= len(parts) <= 2:  # of old links only the site itself knows the id
            m = re.search(rf'<link rel="canonical"[^>]* href="{re.escape(_SITE)}/titles/([A-Za-z0-9]+)',
                          net.page(f"{_SITE}/{'/'.join(quote(p, safe='%') for p in parts)}"))
            m = m and _ID.fullmatch(m[1])
        else:
            m = None
        if not m:
            raise SourceError("this is not a link to a novel on novelbuddy.me")
        return m[0]

    def series(self, url: str, net: Net) -> Series:
        sid = self._id(url, net)
        t = self._ask(net, f"/titles/{sid}").get("title")
        if not isinstance(t, dict) or not _name(t.get("name")):
            raise SourceError("novelbuddy.me did not return this series")
        listed = self._ask(net, f"/titles/{sid}/chapters").get("chapters")
        if not isinstance(listed, list):
            raise SourceError("novelbuddy.me returned no chapter list")
        rows = [(str(r["id"]), _name(r.get("name"))) for r in reversed(listed) if isinstance(r, dict) and r.get("id")]
        rows = [(i, label or f"Chapter {n}") for n, (i, label) in enumerate(rows, 1)]
        # The two have always been equal; a list cut short would look like chapters taken away.
        said = (t.get("stats") or {}).get("chapters_count")
        if isinstance(said, int) and len(rows) < 0.9 * said:
            raise SourceError(f"novelbuddy.me returned only {len(rows)} of {said} chapters")
        title, labels = _name(t["name"]), [label for _i, label in rows]
        return Series(
            id=sid, title=title, url=f"{_SITE}/titles/{sid}", form=LIGHT if _whole_volumes(labels) else UNKNOWN,
            authors=_names(t.get("authors")), description=markup.html_text(str(t.get("summary") or "")), tags=_names(t.get("genres")),
            status=t.get("status"), cover=t.get("cover") or None,
            editions=[Edition("", "Novel Buddy", len(rows), ai=bool(_MTL.match(title)), first=labels[0], last=labels[-1])] if rows else [],
            extra={"rows": rows})

    def units(self, series: Series, edition: str, net: Net) -> List[dict]:
        return [{"sid": i, "label": label, "volume": label if series.form == LIGHT else "", "state": "open"}
                for i, label in series.extra["rows"]]

    def text(self, series: Series, row: dict, net: Net) -> Page:
        data = self._ask(net, f"/titles/{series.id}/chapters/{quote(row['sid'], safe='')}")
        c = data.get("chapter")
        if not isinstance(c, dict) or not isinstance(c.get("content"), str) or data.get("content_type") != "novel":
            raise BadBody("novelbuddy.me returned no text")
        blocks, stated = markup.html_blocks(c["content"]), c.get("word_count")
        if not blocks:
            raise Empty("the site has no text for it") if stated == 0 else BadBody("novelbuddy.me returned an empty page")
        return Page(blocks, stated=stated if isinstance(stated, int) else None, counted=_counted(c["content"]), ident=str(c.get("id") or ""))

    def search(self, query: str, net: Net) -> List[Hit]:
        items = self._ask(net, "/titles/search?" + urlencode({"q": query[:200], "limit": 50, "page": 1})).get("items")
        if not isinstance(items, list):
            raise SourceError("novelbuddy.me did not answer the search")
        out = []
        for t in items:
            title, count = _name(t.get("name")), (t.get("stats") or {}).get("chapters_count")
            if not t.get("id") or not title or count == 0:
                continue
            m = _MTL.match(title)
            out.append(Hit(
                site=self.site, url=f"{_SITE}/titles/{t['id']}", title=title[m.end():] if m else title,
                count=count if isinstance(count, int) else None, ai=bool(m or t.get("is_mtl")),
                alt_titles=[n for n in _names(t.get("alt_names")) if n != title][:4], cover=t.get("cover") or None,
                status=t.get("status"), description=markup.html_text(str(t.get("summary") or ""))[:600]))
        return out
