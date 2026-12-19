"""What the prose engine needs from a site: the interface, its data and its failures.

A site handler offers novels by overriding BaseSiteHandler.novel_source (grep it in
sites/) to return an object with the methods of `Source`. Its comic methods stay as
they are: fetch_comic_context keeps raising NovelNotSupportedError for a novel,
which is what keeps novels out of comic search, matching and the REST API; only
aio-dl.py main() turns that into a novel run.

Implementations: the other modules of this package. Used by novels/run.py.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlsplit

WEB, LIGHT, UNKNOWN = "web_novel", "light_novel", "unknown"

# Host -> handler name of every site with a novel_source, for code that may not load the
# handlers (aio_core/downloads.py). tests/test_novel_core.py holds it against them.
HOSTS = {"atsu.moe": "atsumaru"}


def is_novel_host(url: Any) -> bool:
    """The link is on a site that has novels. It may still lead to a comic."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except (TypeError, ValueError, AttributeError):
        return False
    return host.removeprefix("www.") in HOSTS


class SourceError(Exception):
    """The site could not be read or did not answer as expected. Says nothing about
    the chapter itself: it stays missing and is asked for again."""


class BadBody(SourceError):
    """An answer arrived, but it is no chapter (empty, cut short, an error page)."""


class Gone(SourceError):
    """The site answers, and says that it does not have this address (404, 410)."""


@dataclass
class Edition:
    """One translation, by one group. Editions are never mixed in a book."""
    id: str
    name: str
    count: int
    ai: bool = False        # machine translation: chosen only when there is nothing else
    first: str = ""         # labels of its first and last chapter, for the user's choice
    last: str = ""


@dataclass
class Series:
    id: str                 # the site's own id, as its API wants it
    title: str
    url: str
    form: str = UNKNOWN     # WEB | LIGHT | UNKNOWN
    authors: List[str] = field(default_factory=list)
    description: str = ""
    tags: List[str] = field(default_factory=list)
    status: Optional[str] = None
    cover: Optional[str] = None
    editions: List[Edition] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)  # the source's own


class Net:
    """How a source reaches its site. `request(url)` is aio-dl.py's make_request:
    it retries, waits and keeps the run's heartbeat, but hands a 4xx page with a
    long body back as if it were an answer, so the status is checked here."""

    def __init__(self, request: Callable[[str], Any]) -> None:
        self._request = request

    def get(self, url: str) -> Any:
        try:
            r = self._request(url)
        except Exception as e:  # requests' and curl_cffi's errors have no common base
            r = getattr(e, "response", None)
            if r is None:
                raise SourceError(f"{type(e).__name__}: {e}") from e
        if r.status_code != 200:
            kind = Gone if r.status_code in (404, 410) else SourceError
            raise kind(f"HTTP {r.status_code} from {url.split('?')[0]}")
        return r

    def json(self, url: str) -> Any:
        r = self.get(url)
        try:
            return r.json()
        except ValueError as e:
            raise SourceError(f"{url.split('?')[0]} did not answer with JSON") from e

    def picture(self, url: str) -> bytes:
        data = self.get(url).content
        if not data:
            raise BadBody("an empty picture")
        return data


class Source:
    """`site` is the handler's name; it is part of every novel's identity."""
    site = ""

    def series(self, url: str, net: Net) -> Series:
        raise NotImplementedError

    def units(self, series: Series, edition: str, net: Net) -> List[dict]:
        """The whole list in the site's reading order. Each row: sid (the site's own
        permanent id), label (what the reader sees), volume ("" when the unit is a
        chapter), state ("open" | "locked"). Raises SourceError rather than
        returning a list that may be cut short."""
        raise NotImplementedError

    def text(self, series: Series, row: dict, net: Net) -> list:
        """The chapter as blocks (novels/text.py), picture addresses as src."""
        raise NotImplementedError

    def search(self, query: str, net: Net) -> list:
        """novels/search.py Hits in the site's order, without entries that have nothing
        to download."""
        raise NotImplementedError
