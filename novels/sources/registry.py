"""Every site with novels: one row of facts, its source loaded only when used.

What else depends on a site (the handlers of sites without comics, which links lead
to a novel, the app's capability list, the names on screen) is computed from these
rows. A further site is one row here and one module beside this one.

Read by aio_core (downloads, resumable, ops), which may not load the site handlers,
by sites/__init__.py and sites/novel_only.py, and by novels/run.py and search.py. So
this imports nothing of the project.
"""
from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit


@dataclass(frozen=True)
class Site:
    name: str               # the handler's name; part of every novel's identity, so it never changes
    label: str              # what people read
    hosts: Tuple[str, ...]  # without www.: today's first, then old ones and aliases
    module: str             # in this package
    cls: str
    path: str = ""          # only links below it are novels: the site has comics beside them
    only: bool = True       # no comics: sites/novel_only.py makes its handler

    @property
    def links(self) -> str:
        """What a link there is: "only" and "path" a novel, "maybe" known when it is read."""
        return "only" if self.only else "path" if self.path else "maybe"

    def source(self) -> Any:
        return getattr(import_module(f"novels.sources.{self.module}"), self.cls)()


SITES: Tuple[Site, ...] = (
    Site("atsumaru", "atsu.moe", ("atsu.moe",), "atsu", "AtsuNovels", only=False),
    # All domains of sites/asura.py: the old ones lead to its home page and lose the path.
    Site("asura", "Asura Scans", ("asurascans.com", "asuracomic.net", "asurascans.net", "asurascans.org", "asuracomic.com"),
         "asura", "AsuraNovels", path="/novels/", only=False),
    # freewebnovel.com, novelfull.com and readnovelfull.com are other sites.
    Site("novelbuddy", "Novel Buddy", ("novelbuddy.me", "novelbuddy.com", "novelbuddy.io", "novelfull.me", "freewebnovel.io",
                                       "readnovelfull.net", "webnovelpub.me", "lightnovelpub.io"), "novelbuddy", "NovelBuddy"),
    Site("novelarchive", "Novel Archive", ("novelarchive.st", "novelarchive.cc"), "novelarchive", "NovelArchive"),
    Site("lightnovelto", "lightnovel.to", ("lightnovel.to",), "lightnovelto", "LightNovelTo"),
    Site("lnori", "Lnori", ("lnori.com",), "lnori", "Lnori"),
)
BY_NAME: Dict[str, Site] = {s.name: s for s in SITES}
HOSTS: Dict[str, Site] = {h: s for s in SITES for h in s.hosts}


def site_of(url: Any) -> Optional[Site]:
    """The site a link is on, by its exact host (www. aside): other sites have names
    that contain these."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except (TypeError, ValueError, AttributeError):
        return None
    return HOSTS.get(host.removeprefix("www.")) if isinstance(host, str) else None


def is_novel_link(url: Any) -> bool:
    """The link leads to a novel, or may: on a "maybe" site it can still be a comic.
    Twin: UI-source/src/lib/novel.js novelLink."""
    site = site_of(url)
    if site is None:
        return False
    path = urlsplit(url).path
    return not site.path or (path.startswith(site.path) and path != site.path)


def canonical(url: str) -> str:
    """The same novel on the site's present host. An old host may be dead or drop the
    path, and a www. may redirect to itself. Any other link comes back unchanged."""
    if not is_novel_link(url):
        return url
    parts = urlsplit(url)
    return urlunsplit(("https", site_of(url).hosts[0], parts.path, parts.query, parts.fragment))


def label(name: str) -> str:
    site = BY_NAME.get(name)
    return site.label if site else name
