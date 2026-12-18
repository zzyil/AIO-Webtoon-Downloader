"""Matches a site's fresh chapter list with the units a novel already has.

Ours and permanent: `uid` (store.new_uid) and `key`, the reading order as a
fixed-width string that also leads file names. The site's id, title and row are
attributes of a unit (`info`), so a site that renumbers or inserts a chapter moves
nothing. Pure functions; used by novels/run.py.
"""
from __future__ import annotations

import bisect
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from novels.store import new_uid

WIDTH = 9
STEP = 1000


class ListingShrank(Exception):
    """The list is empty or far shorter than what is known: more likely a fault of
    the site than hundreds of deleted chapters. Nothing may change on it."""


@dataclass
class Synced:
    records: Dict[str, dict]           # uid -> {key, info}: for Store.converge(records=)
    order: List[str]                   # uids as the site lists them now
    gone: List[str] = field(default_factory=list)
    moved: int = 0                     # known units the site now lists in another order
    locked: Set[str] = field(default_factory=set)


def _title(s: str) -> str:
    return re.sub(r"[\W_]+", " ", unicodedata.normalize("NFKC", s or "")).strip().casefold()


def _between(a: str, b: str) -> str:
    """A key after `a` and before `b` ("" = open end). Grows past WIDTH only when
    the gap is used up."""
    if not b:
        return f"{(int(a[:WIDTH]) // STEP + 1) * STEP:0{WIDTH}d}" if a else f"{STEP:0{WIDTH}d}"
    n = max(len(a), len(b), WIDTH)
    lo, hi = int((a or "0").ljust(n, "0")), int(b.ljust(n, "0"))
    while hi - lo < 2:
        lo, hi, n = lo * 10, hi * 10, n + 1
    return f"{(lo + hi) // 2:0{n}d}"


def _in_order(items: List[Tuple[str, object]]) -> list:
    """The longest run of `items` (key, what), as they stand, whose keys only rise."""
    ends: List[str] = []
    at: List[int] = []
    back: List[Optional[int]] = []
    for n, (key, _what) in enumerate(items):
        i = bisect.bisect_left(ends, key)
        back.append(at[i - 1] if i else None)
        ends[i:i + 1], at[i:i + 1] = [key], [n]
    out, n = [], at[-1] if at else None
    while n is not None:
        out.append(items[n])
        n = back[n]
    return out[::-1]


def sync(known: Dict[str, dict], listed: List[dict], site: str, last: int = 0) -> Synced:
    """`known`: the store's records. `listed`: in the site's order, each
    {"sid", "label", "state", ...}; all but the state becomes the unit's info.
    `last`: how many rows the site listed at the last run (0: not known)."""
    have = {r["info"]["sid"]: u for u, r in known.items()
            if not r.get("retired") and (r.get("info") or {}).get("sid")}
    before = last or len(have)
    if have and (not listed or (before >= 10 and len(listed) < before / 2)):
        raise ListingShrank(f"the site lists {len(listed)} chapters, before it were {before}")
    for row in listed:  # known only from the markers in a converted book
        uid = new_uid(site, row["sid"], ())
        if row["sid"] not in have and uid in known and not known[uid].get("info") and not known[uid].get("retired"):
            have[row["sid"]] = uid
    ids = {row["sid"] for row in listed}
    lost = {u: r for u, r in known.items() if u in have.values() and r.get("info") and r["info"]["sid"] not in ids}

    # A chapter whose id vanished while a new one has its title was renamed or
    # imported again. Only a title that is unique on both sides says so, and only at
    # the same place: a second "Interlude" after the last chapter is another one.
    def by_title(rows) -> Dict[str, object]:
        out: Dict[str, object] = {}
        for title, what in rows:
            out[title] = None if title in out or not title else what
        return out
    old = by_title((_title(r["info"].get("label", "")), u) for u, r in lost.items())
    new = by_title((_title(row["label"]), row["sid"]) for row in listed if row["sid"] not in have)
    place = {row["sid"]: n for n, row in enumerate(listed)}

    def steady() -> List[Tuple[str, object]]:
        """(key, row number) of the known rows that kept their order."""
        return _in_order([(known[have[s]]["key"], n) for s, n in place.items()
                          if s in have and known[have[s]].get("key")])
    fixed = steady()
    claims = []
    for sid, n in place.items():
        title = _title(listed[n]["label"])
        uid = old.get(title) if new.get(title) == sid else None
        if uid and known[uid].get("key"):
            lo = max((k for k, m in fixed if m < n), default="")
            hi = min((k for k, m in fixed if m > n), default="~")
            if lo < known[uid]["key"] < hi:
                claims.append((known[uid]["key"], (sid, uid)))
    for _key, (sid, uid) in _in_order(claims):
        have[sid] = uid
        lost.pop(uid)
    fixed = steady()

    keys = sorted(r["key"] for r in known.values() if r.get("key"))
    taken = set(known)
    records: Dict[str, dict] = {}
    order: List[str] = []
    still = {n for _k, n in fixed}
    end = max(still, default=-1)
    prev, moved = "", 0
    for n, row in enumerate(listed):
        uid = have.get(row["sid"])
        key = known[uid].get("key") if uid else None
        if key and n not in still:
            moved += 1  # it stays where it is, and is nobody's neighbour here
        elif not key:
            if not uid:
                uid = new_uid(site, row["sid"], taken)
                taken.add(uid)
            # What follows the last known row goes to the very end, also past chapters
            # that moved or that the site has dropped.
            if n > end and keys:
                prev = max(prev, keys[-1])
            i = bisect.bisect_right(keys, prev)
            key = _between(prev, keys[i] if i < len(keys) else "")
            keys.insert(i, key)
            prev = key
        else:
            prev = key
        records[uid] = {"key": key, "info": {k: v for k, v in row.items() if k != "state"}}
        order.append(uid)
    return Synced(records, order, sorted(lost), moved, {u for u, row in zip(order, listed) if row.get("state") == "locked"})
