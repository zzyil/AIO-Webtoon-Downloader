"""Finding novels on every site that has them, for --search --search-kind novels|both.

Apart from the comic search (sites/search_orchestrator.py) on purpose. That one merges
hits by title and rates sources by their pictures: a novel and its comic share the
title, and a light novel (one entry per volume) and its web novel share it too, though
their text differs. So nothing is merged here, and a novel site that fails does not
count against the same site's comics.

Read by aio_search_cli.py run_search_mode. Result rows: SearchTab.jsx via
aio_core/search.py, as `novels` beside the comics' `candidates`.
"""
from __future__ import annotations

import sys
import threading
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from novels.sources import UNKNOWN, Net, Source


@dataclass
class Hit:
    site: str
    url: str
    title: str
    form: str = UNKNOWN            # LIGHT: `count` is volumes
    count: Optional[int] = None    # chapters of the largest translation
    ai: bool = False               # a machine translation, as far as the site says so
    alt_titles: List[str] = field(default_factory=list)
    authors: List[str] = field(default_factory=list)
    cover: Optional[str] = None
    year: Optional[int] = None
    status: Optional[str] = None
    description: str = ""


def search(query: str, sources: List[Tuple[Source, Callable[[str], Any]]], timeout: float) -> Tuple[List[dict], List[dict]]:
    """(hits, sites that gave no answer: {"site", "message"}). Each site's own order,
    machine translations after all others. Never raises for a site."""
    done: Dict[str, list] = {}
    failed: Dict[str, str] = {}

    def ask(source: Source, request: Callable[[str], Any]) -> None:
        try:
            done[source.site] = source.search(query, Net(request))
        except Exception as e:  # a changed answer raises whatever it likes
            failed[source.site] = f"{type(e).__name__}: {e}"
    threads = [(s.site, threading.Thread(target=ask, args=(s, r), daemon=True)) for s, r in sources]
    for _site, t in threads:
        t.start()
    for site, t in threads:
        t.join(timeout)
        if t.is_alive():
            failed[site] = f"no answer in {timeout:.0f} seconds"
    hits = [h for site, _t in threads if site not in failed for h in done.get(site, [])]
    for site, why in failed.items():
        print(f"[!] {site}: novels could not be searched: {why}", file=sys.stderr)
    return [asdict(h) for h in sorted(hits, key=lambda h: h.ai)], [{"site": s, "message": m} for s, m in failed.items()]
