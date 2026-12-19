"""Matches a site's fresh chapter list with the units a novel already has.

Ours and permanent: `uid` (store.new_uid) and `key`, the reading order as a
fixed-width string that also leads file names. The site's id, title and row are
attributes of a unit (`info`), so a site that renumbers or inserts a chapter moves
nothing.

`sync` pairs rows with units by id, and by title where an id vanished. `settle` is what
a run uses: "the ids moved on by one" and "the site corrected its titles" look the same
in ids and titles, so those only propose a pairing and a few texts already held decide.
Known blind spot: ids that are positions, titles that are only numbers, one chapter
deleted and one added. The list is then the same as before. Scenarios:
tests/test_novel_engine.py. Pure functions; used by novels/run.py.
"""
from __future__ import annotations

import bisect
import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Callable, Collection, Dict, List, Optional, Set, Tuple

from novels.store import new_uid

WIDTH = 9
STEP = 1000
_WAS = "was:"  # leads the id of a chapter whose row now belongs to another one


class ListingShrank(Exception):
    """The list is empty or far shorter than what is known: more likely a fault of
    the site than hundreds of deleted chapters. Nothing may change on it."""


class ListMoved(Exception):
    """No pairing of the list with the held chapters is right. `pairs`: [uid, sid] that
    were compared and hold different texts; [] when no text could be had to compare."""

    def __init__(self, pairs: List[List[str]]) -> None:
        super().__init__("the list does not fit the held chapters")
        self.pairs = pairs


@dataclass
class Synced:
    records: Dict[str, dict]           # uid -> {key, info}: for Store.converge(records=)
    order: List[str]                   # uids as the site lists them now
    gone: List[str] = field(default_factory=list)
    moved: int = 0                     # known units the site now lists in another order
    locked: Set[str] = field(default_factory=set)


def _title(s: str) -> str:
    return re.sub(r"[\W_]+", " ", unicodedata.normalize("NFKC", s or "")).strip().casefold()


def _between(a: str, b: str, many: int = 1) -> List[str]:
    """`many` keys in order, after `a` and before `b` ("" = open end). Grows past
    WIDTH only when the gap is used up. Spread evenly: each in the middle of what is
    left would grow by a digit every three rows, and keys are part of file names."""
    if not b:
        first = int(a[:WIDTH]) // STEP + 1 if a else 1
        return [f"{(first + i) * STEP:0{WIDTH}d}" for i in range(many)]
    n = max(len(a), len(b), WIDTH)
    lo, hi = int((a or "0").ljust(n, "0")), int(b.ljust(n, "0"))
    while hi - lo <= many:
        lo, hi, n = lo * 10, hi * 10, n + 1
    return [f"{lo + (hi - lo) * (i + 1) // (many + 1):0{n}d}" for i in range(many)]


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


def sync(known: Dict[str, dict], listed: List[dict], site: str, last: int = 0, accept: bool = False,
         apart: Collection[str] = ()) -> Synced:
    """`known`: the store's records. `listed`: in the site's order, each
    {"sid", "label", "state", ...}; all but the state becomes the unit's info.
    `last`: how many rows the site listed at the last run (0: not known). `accept`:
    the user says that the list really did get that short. `apart`: units that no title
    may tie to a new id."""
    have = {r["info"]["sid"]: u for u, r in known.items()
            if not r.get("retired") and (r.get("info") or {}).get("sid")}
    before = last or len(have)
    if have and (not listed or (before >= 10 and len(listed) < before / 2 and not accept)):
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
    old = by_title((_title(r["info"].get("label", "")), u) for u, r in lost.items() if u not in apart)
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
    prev, moved = "", 0
    fresh: List[str] = []  # new ones in a row, since `prev`

    def place_fresh() -> None:
        i = bisect.bisect_right(keys, prev)
        for uid, key in zip(fresh, _between(prev, keys[i] if i < len(keys) else "", len(fresh))):
            records[uid]["key"] = key
        fresh.clear()
    for n, row in enumerate(listed):
        uid = have.get(row["sid"])
        key = known[uid].get("key") if uid else None
        if not uid:
            uid = new_uid(site, row["sid"], taken)
            taken.add(uid)
        records[uid] = {"key": key, "info": {k: v for k, v in row.items() if k != "state"}}
        order.append(uid)
        if not key:
            fresh.append(uid)
        elif n in still:
            place_fresh()
            prev = key
        else:
            moved += 1  # it stays where it is, and is nobody's neighbour here
    # What follows the last known row goes to the very end, also past chapters that
    # moved or that the site has dropped.
    if keys:
        prev = max(prev, keys[-1])
    place_fresh()
    return Synced(records, order, sorted(lost), moved, {u for u, row in zip(order, listed) if row.get("state") == "locked"})


def alike(a: list, b: list) -> Optional[bool]:
    """Two bodies (novels/text.py blocks) are one chapter, None when one has no words: half of the shorter one's runs
    of five words stand in the other. Two chapters of one novel share next to none, while
    the same one keeps most after corrections, another cleaning or a cut end."""
    def runs(blocks: list) -> set:
        # Chinese and Japanese have no spaces: each sign is a word.
        w = re.findall(r"[\u3040-\u30ff\u3400-\u9fff]|\w+", " ".join(x[2] for x in blocks if x[0] != "img").casefold())
        return {tuple(w[i:i + 5]) for i in range(max(1, len(w) - 4))} if w else set()
    x, y = runs(a), runs(b)
    return len(x & y) * 2 >= min(len(x), len(y)) if x and y else None


def _name(label: str) -> str:
    """A title without its number, which a site counts on when a chapter is put in before."""
    return _title(re.sub(r"^\s*(?:(?:chapter|chap|ch|episode|ep)\b\W*)?\d[\w.]*\W+", "", label or "", flags=re.I)) or _title(label)


def _by_titles(known: Dict[str, dict], listed: List[dict]) -> Optional[Dict[str, dict]]:
    """`known` with each id put where the order of the titles says it is now; None when
    that is where it stands."""
    units = sorted((u for u, r in known.items() if r.get("key") and (r.get("info") or {}).get("sid") and not r.get("retired")),
                   key=lambda u: known[u]["key"])
    old, new = [_name(known[u]["info"].get("label", "")) for u in units], [_name(r["label"]) for r in listed]
    to = {units[m.a + i]: listed[m.b + i]["sid"] for m in SequenceMatcher(None, old, new, autojunk=False).get_matching_blocks()
          for i in range(m.size) if old[m.a + i]}
    if all(known[u]["info"]["sid"] == sid for u, sid in to.items()):
        return None
    taken, out = set(to.values()), dict(known)
    for u in units:
        info = known[u]["info"]
        sid = to.get(u) or (_WAS + info["sid"] if info["sid"] in taken else info["sid"])
        if sid != info["sid"]:
            out[u] = {**known[u], "info": {**info, "sid": sid}}
    return out


def settle(known: Dict[str, dict], listed: List[dict], site: str, last: int = 0, accept: bool = False, *,
           fit: Collection[str] = (), same: Callable[[str, dict], Optional[bool]] = lambda uid, row: None,
           positional: bool = False, named: Collection[str] = ()) -> Synced:
    """`sync`, with every pairing that ids and titles leave in doubt decided by text.

    `same(uid, row)`: the row's text on the site is the one held as `uid`; None when the
    site does not give it. Asked for at most three chapters per pairing (first, middle,
    last of those in doubt), and not at all when only the list's end has changed. `fit`:
    units whose held text can say so (the site's own, not edited). `positional`: the ids
    are places in the list, so a longer or shorter list is in doubt too. `named`: ids that
    are the unit's own name (a volume's number); a new title there says nothing.

    Raises ListMoved rather than return a pairing that the texts disprove."""
    plain = sync(known, listed, site, last, accept)
    have = {u: r["info"] for u, r in known.items() if (r.get("info") or {}).get("sid") and not r.get("retired")}
    said: Dict[Tuple[str, str], Optional[bool]] = {}

    def pairs(s: Synced) -> Dict[str, str]:
        return {u: row["sid"] for u, row in zip(s.order, listed) if u in have}

    def ask(uid: str, row: dict) -> Optional[bool]:
        pair = uid, row["sid"]
        if pair not in said:
            said[pair] = same(uid, row)
        return said[pair]

    def proven(s: Synced) -> bool:
        able, doubts, moved = [], [], positional
        for uid, row in zip(s.order, listed):
            if uid not in have:
                continue
            other = row["sid"] != have[uid]["sid"]
            renamed = row["sid"] not in named and _title(row["label"]) != _title(have[uid].get("label", ""))
            if uid in fit and row.get("state") != "locked":
                able.append((uid, row))
                if other or renamed:
                    doubts.append((uid, row))
                    moved = moved or other
        if not doubts and positional and len(listed) != (last or len(have)):
            doubts = able[-1:]
        if not doubts:
            return True
        first = list(dict.fromkeys((0, len(doubts) // 2, len(doubts) - 1)))
        rest = [i for i in range(len(doubts)) if i not in first]
        got = []
        for i in first:
            got.append(ask(*doubts[i]))
            if got[-1] is False:
                return False
        for i in rest[::max(1, len(rest) // 3)][:3] if True not in got else ():
            got.append(ask(*doubts[i]))
            if got[-1] is not None:
                break
        # Without any answer a permanent id is still believed, a place or a title is not.
        return False not in got and (True in got or not moved)

    tries, moved = [plain], _by_titles(known, listed)
    if moved:
        other = sync(moved, listed, site, last, accept)
        for uid in other.gone:  # its old id names another chapter from now on
            if moved[uid] is not known[uid]:
                other.records[uid] = {k: moved[uid].get(k) for k in ("key", "info")}
        mine, theirs = pairs(plain), pairs(other)
        if theirs != mine:  # first when it only adds to what the ids say: repeated titles of a new import
            tries.insert(0 if all(theirs.get(u) == sid for u, sid in mine.items()) else 1, other)
    for s in tries:
        if proven(s):
            return s
    # A new row can share its title with a chapter that the site has dropped. With few of
    # them each was compared; the others are new chapters, as their ids say.
    claims = {(u, sid) for u, sid in pairs(plain).items() if sid != have[u]["sid"]}
    apart: Set[str] = set()
    while len(claims) <= 3:
        more = {u for u, sid in claims if said.get((u, sid)) is False} - apart
        if not more:
            break
        apart |= more
        s = sync(known, listed, site, last, accept, apart)
        if proven(s):
            return s
    raise ListMoved([list(pair) for pair, yes in said.items() if yes is False])
