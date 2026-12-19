"""Finding novels on every site that has them, for --search --search-kind novels|both,
and what a pasted link to a novel leads to.

Apart from the comic search (sites/search_orchestrator.py) on purpose. That one merges
hits by title and rates sources by their pictures: a novel and its comic share the
title, and a light novel and its web novel share it too, though their text differs. So
here a row is made of equal titles in the same version only (novels/titles.py
fold_title): an alternative title is no reason, fan works carry the original's. A row
never means "the same text"; it is how the choice is shown. A novel site that fails does
not count against the same site's comics.

The steps of search(): ask all sites, under one deadline; _arrange (fit, cap per site,
rows, the order inside a row); _probe (read a few chapters of the best rows and see
whether their words are all there), in a budget of its own.

Read by aio_search_cli.py (_search_novels, _novel_link). Result rows: components/novels/NovelResults.jsx
and lib/novel.js (novelRows, probeNote, hitNotes: story, fit, suggested, why, lacks, probe) via
aio_core/search.py, as `novels` (flat, in display order) and `novel_errors` beside the
comics' `candidates`.
"""
from __future__ import annotations

import re
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from difflib import SequenceMatcher
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from novels.sources import LIGHT, UNKNOWN, BadBody, Check, Empty, Gone, Locked, Net, Page, Source, best_edition, status_word
from novels.sources.registry import label
from novels.titles import split_title, volume_of

PER_SITE = 12     # hits of one site at most; of them LOOSE of fit 0
LOOSE = 3
TRUSTED = 2       # a site's first hits stay in sight whatever their titles say: it may know a name it does not send
# What a text without italics and scene breaks costs in the order of a row, as a share of the
# row's most open chapters: it wins only over a formatted one that has less than 90% of them.
PLAIN = 0.10
PROBE_STORIES = 2
PROBE_PER_SITE = 3   # entries, of up to 5 requests each
PROBE_SECONDS = 12.0
SLACK = 5         # words: sites differ in what a word is

_now = time.monotonic  # the tests' clock


@dataclass
class Hit:
    """The last block is this module's to fill, never a source's."""
    site: str
    url: str
    title: str
    form: str = UNKNOWN            # LIGHT: `count` is volumes
    count: Optional[int] = None    # chapters of the largest translation
    locked: int = 0                # of `count`, as far as the site says so
    ai: bool = False               # a machine translation, as far as the site says so
    alt_titles: List[str] = field(default_factory=list)
    authors: List[str] = field(default_factory=list)
    cover: Optional[str] = None
    year: Optional[int] = None
    status: Optional[str] = None   # any spelling goes in, status_word's comes out
    description: str = ""

    label: str = ""                # the site's name for people
    # Set by search(), not for a pasted link.
    story: Optional[int] = None    # hits of one number are one row; they follow each other, best first
    # How well the title fits the query: 5 equal, 4 begins with it, 3 contains it or has it as
    # another name, 2 all its words or a typo, 1 only the site's word for it, 0 a loose match.
    fit: Optional[int] = None
    why: List[str] = field(default_factory=list)    # what speaks for it: "most chapters"
    lacks: List[str] = field(default_factory=list)  # and against it: "no pictures"
    suggested: bool = False        # the one to take of its row
    # None: not looked at. {"sampled": chapters read, "missing": the share of its words that
    # the worst of them lacks or None, "checkable": the site says how many there should be}
    probe: Optional[dict] = None

    def __post_init__(self) -> None:
        self.status = status_word(self.status)


def error(site: str, e: Exception) -> dict:
    """A site that gave no answer: {"site", "label", "kind", "message"}. The kinds differ
    in what a person can do (SearchTab.jsx NOVEL_ERRORS): "slow" try again, "check" pass
    the Cloudflare check, "blocked" nothing, "changed" wait for a new version.
    aio_search_cli.py _novel_link adds "unsupported": a site this version knows but cannot
    read yet."""
    status = getattr(e, "status", None)
    if status is None:
        status = getattr(getattr(e, "response", None), "status_code", None)
    kind = ("check" if isinstance(e, Check) else "changed" if status is None else "blocked" if status in (401, 403, 451) else
            "slow" if status in (0, 408, 429) or status >= 500 else "changed")
    return {"site": site, "label": label(site), "kind": kind, "message": f"{type(e).__name__}: {e}"}


def search(query: str, sources: List[Tuple[Source, Net]], timeout: float) -> Tuple[List[dict], List[dict]]:
    """(hits in display order, errors of the sites without an answer), after `timeout`
    and PROBE_SECONDS at the latest, however many sites hang. Never raises for a site."""
    answers: Dict[str, Any] = {}  # site -> its hits, or what it raised

    def ask(source: Source, net: Net) -> None:
        try:
            answers[source.site] = source.search(query, net)
        except Exception as e:  # a changed answer raises whatever it likes
            answers[source.site] = e
    threads = [threading.Thread(target=ask, args=x, daemon=True) for x in sources]
    for t in threads:
        t.start()
    end = time.monotonic() + timeout
    for t in threads:
        t.join(max(0.0, end - time.monotonic()))
    got = dict(answers)  # a late thread still writes to the other one
    found: List[Tuple[Source, List[Hit]]] = []
    errors: List[dict] = []
    for source, _net in sources:
        answer = got.get(source.site, TimeoutError())
        if isinstance(answer, TimeoutError):
            errors.append({**error(source.site, answer), "kind": "slow", "message": f"no answer in {timeout:.0f} seconds"})
        elif isinstance(answer, Exception):
            errors.append(error(source.site, answer))
        else:
            found.append((source, answer))
    for e in errors:
        print(f"[!] {e['site']}: novels could not be searched: {e['message']}", file=sys.stderr)
    hits = _arrange(query, found)
    _probe(hits, sources, PROBE_SECONDS)
    return [{**asdict(h), "label": label(h.site)} for h in hits], errors


# -- the order ---------------------------------------------------------------------------

def _version(h: Hit) -> Tuple[str, str]:
    """split_title, where a list of whole volumes is the light novel though its title does not say so."""
    words, mark = split_title(h.title)
    return words, mark or ("ln" if h.form == LIGHT else "")


def _fit(query: str, h: Hit) -> int:
    volume = volume_of(query)  # "Overlord, Vol. 4": what the sites have is Overlord
    (q, wanted), (title, mark) = split_title(volume.story if volume else query), _version(h)

    def of(words: str) -> int:
        bare, want = (re.sub(r"^(?:the|an?) (?=.)", "", x) for x in (words, q))
        if bare == want:
            return 5
        if bare.startswith(want + " "):
            return 4
        if f" {want} " in f" {bare} " or (not want.isascii() and want in bare):  # no spaces between words in Japanese
            return 3
        if set(want.split()) <= set(bare.split()) or (len(want) >= 6 and SequenceMatcher(None, want, bare).ratio() >= 0.9):
            return 2
        return 0
    best = of(title)
    if best == 5 and (mark != wanted if wanted else mark == "fan"):
        best = 4
    return max([best, *(min(3, of(split_title(n)[0])) for n in h.alt_titles)])


def _open(h: Hit) -> int:
    return max(0, (h.count or 0) - h.locked)


def _arrange(query: str, found: List[Tuple[Source, List[Hit]]]) -> List[Hit]:
    """The hits worth showing, in display order and with everything about their place filled
    in. Rows: by fit, those with nothing but machine translations after others of the same
    fit; then published volumes, or the many fan works whose names begin like a famous one
    push it out of sight; then by how many sites have them."""
    rows: Dict[Tuple[str, str], List[Tuple[int, Hit]]] = {}  # title and version -> (place on its site, hit)
    keeps = {source.site: source.keeps for source, _hits in found}
    for _source, hits in found:
        for at, h in enumerate(hits):
            h.fit = max(_fit(query, h), 1 if at < TRUSTED else 0)
        best = sorted(enumerate(hits), key=lambda x: (x[0] >= TRUSTED, -x[1].fit, x[1].ai, x[1].form != LIGHT, x[0]))[:PER_SITE]
        loose = [x for x in best if not x[1].fit]
        for at, h in best:
            if h.fit or (at, h) in loose[:LOOSE]:
                rows.setdefault(_version(h), []).append((at, h))
    out: List[Hit] = []
    for n, row in enumerate(sorted(rows.values(), key=lambda r: (
            -max(h.fit for _at, h in r), all(h.ai for _at, h in r), all(h.form != LIGHT for _at, h in r),
            -len({h.site for _at, h in r}), min(at for at, _h in r))), 1):
        for h in _best_first([h for _at, h in row], keeps):
            h.story = n
            out.append(h)
    return out


def _best_first(row: List[Hit], keeps: Dict[str, FrozenSet[str]]) -> List[Hit]:
    """Machine translations below everything else, then the most open chapters, less PLAIN.
    Volumes are compared with volumes only, chapters with chapters."""
    score: Dict[int, float] = {}
    for h in row:
        light, kept = h.form == LIGHT, keeps[h.site]
        counts = [_open(x) for x in row if not x.ai and x.count is not None and (x.form == LIGHT) == light]
        most = max(counts, default=0)
        score[id(h)] = _open(h) / (most or 1) - (0 if "italics" in kept else PLAIN)
        if not h.ai and _open(h) == most > min(counts, default=most):
            h.why.append("most volumes" if light else "most chapters")
        has = [x for x in ("italics", "pictures") if x in kept]
        if has:
            h.why.append("keeps " + " and ".join(has))
        if len(has) < 2:
            h.lacks.append("no " + " or ".join(x for x in ("italics", "pictures") if x not in has))
        if h.locked:
            h.lacks.append(f"{h.locked} locked")
    row = sorted(row, key=lambda h: (h.ai, -score[id(h)], -len(keeps[h.site])))
    first = next((h for h in row if _open(h) or h.count is None), None)
    if first:
        first.suggested = True
    return row


# -- are the texts whole -------------------------------------------------------------------

def _probe(hits: List[Hit], sources: List[Tuple[Source, Net]], seconds: float) -> None:
    """Fills Hit.probe of the first rows whose title is the one asked for, from the first,
    middle and last open chapter of each entry: words received against words stated. Sites
    are read at once, each one request at a time; what is not there after `seconds` is left
    out. Whole volumes are not read, they are many requests each."""
    full = [h for h in hits if h.fit == 5 and not h.ai and h.form != LIGHT]
    rows = list(dict.fromkeys(h.story for h in full))[:PROBE_STORIES]
    end, threads = _now() + seconds, []
    pages: Dict[int, List[Page]] = {}  # id(hit) -> what was read of it so far; taken out when it turns out to be volumes

    def read(source: Source, net: Net, mine: List[Hit]) -> None:
        try:
            for h in mine:
                if _now() >= end:
                    return
                s = source.series(h.url, net)
                e = best_edition(s.editions)  # what a download takes by itself
                if s.form == LIGHT or e is None or e.ai:
                    del pages[id(h)]
                    continue
                if _now() >= end:
                    return
                units = [r for r in source.units(s, e.id, net) if r["state"] == "open" and not r["volume"]]
                for n in sorted({0, len(units) // 2, len(units) - 1}) if units else ():
                    if _now() >= end:
                        return
                    try:
                        page = source.text(s, units[n], net)
                    except (BadBody, Gone, Locked, Empty):
                        continue  # says something about this chapter only
                    pages[id(h)].append(page if isinstance(page, Page) else Page(page))
        except Exception:  # the site does not answer as it should: no further request, and its cards say nothing
            return
    for source, net in sources:
        mine = [h for h in full if h.site == source.site and h.story in rows]
        if mine and "count" not in source.keeps:
            for h in mine:
                h.probe = {"sampled": 0, "missing": None, "checkable": False}
        elif mine:
            pages.update((id(h), []) for h in mine[:PROBE_PER_SITE])
            threads.append(threading.Thread(target=read, args=(source, net, mine[:PROBE_PER_SITE]), daemon=True))
    for t in threads:
        t.start()
    for t in threads:
        t.join(max(0.0, end - _now()))
    for h in full:
        got = pages.get(id(h))  # a late thread may still take it out
        if got is not None:
            h.probe = _measured(list(got))


def _measured(pages: List[Page]) -> dict:
    lacking = [(p.stated - p.received, p.stated) for p in pages if p.stated]
    missing = max((n / of if n > SLACK else 0.0 for n, of in lacking), default=None)
    return {"sampled": len(lacking) or len(pages), "missing": None if missing is None else round(missing, 3),
            "checkable": bool(lacking) or not pages}


# -- a pasted link -------------------------------------------------------------------------

def of_link(url: str, source: Source, net: Net) -> dict:
    """The novel behind a link, as a hit. Raises what the source raises."""
    s = source.series(url, net)
    best = best_edition(s.editions)
    return asdict(Hit(
        site=source.site, url=s.url, title=s.title, form=s.form, count=best.count if best else None, locked=best.locked if best else 0,
        ai=bool(best and best.ai), authors=s.authors, cover=s.cover, status=s.status, description=s.description[:600],
        label=label(source.site)))
