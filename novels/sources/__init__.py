"""What the prose engine needs from a site: the interface, its data and its failures.

A site handler offers novels by overriding BaseSiteHandler.novel_source (grep it in
sites/) to return an object with the methods of `Source`. Its comic methods stay as
they are: fetch_comic_context keeps raising NovelNotSupportedError for a novel,
which is what keeps novels out of comic search, matching and the REST API; only
aio-dl.py main() turns that into a novel run.

Implementations: the other modules of this package, named in registry.py. Used by
novels/run.py and novels/search.py. What every source must hold to is checked by
tests/novel_site_contract.py.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Union
from urllib.parse import urlsplit

from novels.text import words

WEB, LIGHT, UNKNOWN = "web_novel", "light_novel", "unknown"

_STATUS = {"Ongoing": ("ongoing", "releasing", "publishing", "active"), "Completed": ("completed", "complete", "finished", "ended"),
           "Hiatus": ("hiatus", "on hiatus"), "Cancelled": ("cancelled", "canceled", "dropped", "discontinued")}


def status_word(value: Any) -> Optional[str]:
    """A site's status in the one spelling the app compares: Check All leaves out
    what is not "Ongoing" (aio_core/updates.py checkable). Unknown words stay."""
    text = " ".join(str(value or "").replace("_", " ").split())
    return next((word for word, said in _STATUS.items() if text.lower() in said), text or None)


class SourceError(Exception):
    """The site could not be read or did not answer as expected. Says nothing about
    the chapter itself: it stays missing and is asked for again."""
    status: Optional[int] = None  # the HTTP status behind it; 0: no answer at all


class BadBody(SourceError):
    """An answer arrived, but it is no chapter (empty, cut short, an error page)."""


class Gone(SourceError):
    """The site answers, and says that it does not have this address (404, 410)."""


class Check(SourceError):
    """A Cloudflare check that this run could not pass stands before the page."""


class Locked(SourceError):
    """The site has this chapter, but not for us (paid, sign-in, not open yet). Raised
    from the page's own mark before its text is looked for: a teaser saved as the
    chapter would never be asked for again."""


class Empty(SourceError):
    """The site lists this row, and there is no text behind it: it says so itself, or all
    it has is an error page or the mark of another site. Final (novels/plan.py EMPTY)."""


@dataclass
class Edition:
    """One translation, by one group. Editions are never mixed in a book. A site
    without groups has exactly one, with the id "": the id is stored and must stay."""
    id: str
    name: str
    count: int
    ai: bool = False        # machine translation: chosen only when there is nothing else
    first: str = ""         # labels of its first and last chapter, for the user's choice
    last: str = ""
    locked: int = 0         # of `count`


def best_edition(editions: List[Edition]) -> Optional[Edition]:
    """The translation to take when nobody has chosen one, None without any. One with
    something to download comes first, then a human one, then the most open chapters."""
    return max(editions, key=lambda e: (e.count > e.locked, not e.ai, e.count - e.locked, e.count), default=None)


@dataclass
class Series:
    # The site's own id, as its API wants it. Letters, digits, "-" and "_" only: it goes
    # into folder names.
    id: str
    title: str
    url: str                # built from the id on today's host, never copied from the input
    form: str = UNKNOWN     # WEB | LIGHT | UNKNOWN
    authors: List[str] = field(default_factory=list)
    description: str = ""
    tags: List[str] = field(default_factory=list)
    status: Optional[str] = None  # any spelling goes in, status_word's comes out
    cover: Optional[str] = None
    editions: List[Edition] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)  # the source's own
    remarks: List[str] = field(default_factory=list)     # for the user: "Volumes 1 and 2 are not on this site"

    def __post_init__(self) -> None:
        self.status = status_word(self.status)


@dataclass
class Page:
    """One chapter as its page has it, or a volume that the source put together.
    novels/run.py checks `ident`, and `received` against `stated` (_whole), and cleans the
    blocks, except those of a volume with `parts`: its source has cleaned them row by row
    (novels/clean.py clean_part), because a row's edges inside a volume cannot be found again."""
    blocks: list                    # novels/text.py; picture addresses as src
    stated: Optional[int] = None    # the site's own word count
    counted: Optional[int] = None   # words of the raw answer, counted the site's way; None: the engine counts `blocks`
    ident: str = ""                 # the id the page itself names; row["sid"] when it is the right page
    remarks: List[str] = field(default_factory=list)  # for the user: "no pictures here"
    parts: Optional[int] = None     # rows with text that this volume was made of
    lacking: bool = False           # with `parts`: the site has more of it, which was not to be had now
    removed: list = field(default_factory=list)  # [rule, text] lines that the source has already taken out

    @property
    def received(self) -> int:
        """To be held against `stated`."""
        return words(self.blocks) if self.counted is None else self.counted


@dataclass(frozen=True)
class Rules:
    """What a site adds to its texts, as compiled patterns for novels/clean.py. `lines` and
    `inline` are matched against clean.fold(text), so they are written in small plain
    letters; `tails` against the text as it is."""
    lines: tuple = ()   # whole paragraphs, wherever they stand
    tails: tuple = ()   # glued to either end of a paragraph; groups `page` and `name`: a printed page's footer
    inline: tuple = ()  # inside a sentence


class _Passed:
    """What stood behind a Cloudflare check, in the shape of a response."""
    status_code = 200

    def __init__(self, text: str) -> None:
        self.text = text

    def json(self) -> Any:
        return json.loads(self.text)


class Net:
    """How a source reaches its site. `request(url)`, with headers= when there are any,
    is aio-dl.py's make_request or the search's quick one: they retry and wait, but hand
    a 4xx page back as if it were an answer, so the status is checked here. `session`
    takes over the cookies of a passed Cloudflare check."""

    def __init__(self, request: Callable[..., Any], session: Any = None) -> None:
        self._request, self._session = request, session

    def _ask(self, url: str, headers: Optional[dict]) -> Any:
        try:
            return self._request(url, headers=headers) if headers else self._request(url)
        except Exception as e:  # requests' and curl_cffi's errors have no common base
            r = getattr(e, "response", None)
            if r is not None:
                return r
            raise _failed(SourceError, f"{type(e).__name__}: {e}", 0) from e

    def get(self, url: str, headers: Optional[dict] = None) -> Any:
        """The response, always a 200. A Cloudflare check in its place is passed when
        this run can (the quiet ways always, a window only in a download), else Check."""
        r = self._ask(url, headers)
        kind = str((getattr(r, "headers", None) or {}).get("content-type") or "").lower()
        if "text/html" in kind and "charset" not in kind:
            r.encoding = "utf-8"  # requests would take it for Latin-1; curl_cffi lets nobody set it once .text was read
        if r.status_code != 200 or "text/html" in kind:
            r = self._past_check(url, r)
        return _ok(url, r)

    def page(self, url: str, headers: Optional[dict] = None) -> str:
        """A page's HTML."""
        return self.get(url, headers).text

    def json(self, url: str, headers: Optional[dict] = None) -> Any:
        r = self.get(url, headers)
        try:
            return r.json()
        except ValueError as e:
            raise SourceError(f"{url.split('?')[0]} did not answer with JSON") from e

    def picture(self, url: str) -> bytes:
        """Asked for as a browser's <img> does: some hosts answer anything else with a
        web page. The Referer is the session's (each handler's configure_session)."""
        from sites._image_io import IMAGE_ACCEPT_HEADERS  # loads every handler, which aio_core must not

        data = _ok(url, self._ask(url, dict(IMAGE_ACCEPT_HEADERS))).content
        if not data:
            raise BadBody("an empty picture")
        return data

    def _past_check(self, url: str, r: Any) -> Any:
        """`r` itself when it is no check."""
        from sites import cf_state
        from sites.crawlee_utils import is_cf_block, is_cf_challenge, rescue_cf_html

        text = getattr(r, "text", None) or ""
        if not is_cf_challenge(r.status_code, text) or is_cf_block(text):
            return r
        cf_state.note_check(url)  # aio-dl.py _exit_if_check_pending reports it
        try:
            return _Passed(rescue_cf_html(url, scraper=self._session))
        except Exception as e:
            behind = getattr(e, "response", None)
            if behind is not None and behind.status_code in (404, 410):
                return behind
            raise _failed(Check, f"{urlsplit(url).hostname} is behind a Cloudflare check that did not clear by itself", r.status_code) from e


def _failed(kind: type, message: str, status: int) -> SourceError:
    e = kind(message)
    e.status = status
    return e


def _ok(url: str, r: Any) -> Any:
    if r.status_code != 200:
        raise _failed(Gone if r.status_code in (404, 410) else SourceError, f"HTTP {r.status_code} from {url.split('?')[0]}", r.status_code)
    return r


class Source:
    """`site` is the handler's name; it is part of every novel's identity."""
    site = ""
    built = True                        # False: nothing in the app offers the site (Unbuilt)
    keeps: FrozenSet[str] = frozenset()  # what its texts still have, of "italics", "pictures", "count"
    rules = Rules()

    def series(self, url: str, net: Net) -> Series:
        """`url` is on today's host (registry.canonical). It may be a chapter's link."""
        raise NotImplementedError

    def units(self, series: Series, edition: str, net: Net) -> List[dict]:
        """The whole list in the site's reading order. Each row has exactly: sid (the
        site's own permanent id), label (what the reader sees), volume ("" when the unit
        is a chapter), state ("open" | "locked"). Every field is stored, so one that
        changes by itself would rewrite the book on each run. Raises SourceError rather
        than returning a list that may be cut short."""
        raise NotImplementedError

    def facts(self, series: Series, edition: str) -> Dict[str, Any]:
        """What the list just returned by `units` says beyond its rows. All optional:
        "positional": True    the ids are places in the list, so a chapter put in before
                              others gives them all another id. Costs one request for a
                              text whenever the list has grown.
        "parts": {sid: n}     volumes that `text` puts together from n rows with text. The
                              sid must be the volume's own name ("p5v6"), never the site's
                              id of an upload: a new title or upload is then no new volume.
                              A held volume is fetched again when its n has grown."""
        return {}

    def text(self, series: Series, row: dict, net: Net) -> Union[Page, list]:
        """The chapter; a bare list is Page(list). Raises Locked, Empty, Gone or BadBody
        rather than returning what is no chapter; whether words are missing is judged by its
        caller, from the Page. After BadBody it is asked a
        second time at once; a volume's source keeps the rows it has until then."""
        raise NotImplementedError

    def search(self, query: str, net: Net) -> list:
        """novels/search.py Hits in the site's order, without entries that have nothing
        to download. [] only when the site says that it found nothing."""
        raise NotImplementedError


class Unbuilt(Source):
    """A registered site whose source is not written yet: its links are recognised and
    refused in plain words, and the search and the app's screens leave it out. Writing
    the source replaces this base by `Source`."""
    built = False

    def series(self, url: str, net: Net) -> Series:
        raise SourceError("novels from this site can't be downloaded yet")

    def search(self, query: str, net: Net) -> list:
        return []
