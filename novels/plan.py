"""What each chapter of the site's list is to us right now.

One function for both the update check and the download (novels/run.py): the check
must never offer what a run would not take, nor hide what it would.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from novels.identity import Synced
from novels.store import State

HELD = "held"        # in a book
WAITING = "waiting"  # downloaded, not in a book yet
NEW = "new"          # to be had, and not here
RECHECK = "recheck"  # here in doubtful or shorter form, and the site offers its own text
LOCKED = "locked"    # not to be had
EMPTY = "empty"      # the site itself says that nothing is behind this row
RETIRED = "retired"  # the site split or merged it; what replaced it counts


@dataclass
class Unit:
    cls: str
    # of NEW: "failed" | "lost" (its file is gone) | "unlocked" (by the list) | "again" (looked
    # locked when it was read, and the wait is over) | ""; of RECHECK: "grown" | ""
    why: str = ""
    ignored: bool = False  # crossed out: never fetched, whatever its class
    last: bool = False     # failed before: asked for after all others, so it cannot use up a run's patience
    nopic: bool = False    # held, but without some of its pictures: fetched again when it is named
    met: int = 0           # of LOCKED: the list calls it open, but its page was locked at this time
    ask: bool = False      # held, and a longer version waits for the user's answer (novels/run.py _ask)
    parts: Tuple[int, ...] = ()  # of a grown volume: (rows it was made of, rows the site has now)


def rests(note: dict, now: float) -> bool:
    """Its page was locked not long ago (1, 2, 4, 8, then 14 days): not asked for yet."""
    days = min(2 ** (min(note.get("times") or 1, 5) - 1), 14)
    return bool(note.get("met")) and 0 <= now - note["met"] < days * 86400


def classify(synced: Synced, known: Dict[str, dict], state: Optional[State], waiting: Dict[str, dict],
             parts: Optional[Dict[str, int]] = None, now: Optional[float] = None) -> Dict[str, Unit]:
    """By uid, in the list's order. A successful RECHECK must leave the chapter HELD,
    or every check would offer it again: an edited one counts as settled once its
    place is proven, since the user's text is never replaced. `parts`: Source.facts."""
    parts, now = parts or {}, time.time() if now is None else now
    live = state.live if state else {}
    notes = state.notes if state else {}
    out: Dict[str, Unit] = {}
    for uid in synced.order:
        note = notes.get(uid) or {}
        held, locked = live.get(uid), uid in synced.locked
        if uid in waiting and (held is None or waiting[uid].get("redo")):
            u = Unit(WAITING)
        elif held is not None:
            r = held.rec
            doubtful = not r.get("placed") or (r.get("trans") != "own" and not r.get("edited"))
            there = parts.get(synced.records[uid]["info"]["sid"], 0) if r.get("parts") and not r.get("edited") else 0
            grown = there > max(r.get("parts") or 0, note.get("parts") or 0)
            ask = (doubtful or grown) and not locked and not rests(note, now)
            u = Unit(RECHECK if ask else HELD, last=note.get("recheck") == "failed",
                     nopic=bool(r.get("nopic")) and not doubtful and not ask and not r.get("edited") and not locked)
            if ask and grown and not doubtful:
                u.why, u.parts = "grown", (r["parts"], there)
        elif (known.get(uid) or {}).get("retired"):
            u = Unit(RETIRED)
        elif locked:
            u = Unit(LOCKED)
        elif note.get("state") == "empty" and note.get("label") == synced.records[uid]["info"]["label"]:
            u = Unit(EMPTY)
        elif note.get("state") == "locked" and note.get("met"):
            u = Unit(LOCKED, met=note["met"]) if rests(note, now) else Unit(NEW, "again", last=True)
        else:
            was = note.get("state")
            u = Unit(NEW, "failed" if was == "missing" else "lost" if (known.get(uid) or {}).get("hash") else
                     "unlocked" if was == "locked" else "", last=was == "missing")
        u.ask = held is not None and not held.rec.get("edited") and bool(note.get("ask"))
        u.ignored = bool(note.get("ignored"))
        out[uid] = u
    return out


def todo(units: Dict[str, Unit], wanted: List[str], named: bool = False) -> List[str]:
    """What a run fetches of `wanted`, in the order it asks: new chapters, then
    doubtful ones, then those that failed before. `named`: the user chose these, so
    also what is not offered by itself: an empty row, a lock that only a page showed.
    Twin: UI-source/src/lib/novel.js offered, askable."""
    take = [u for u in wanted if not units[u].ignored and (
        units[u].cls in (NEW, WAITING, RECHECK) or (named and (units[u].cls == EMPTY or units[u].met)))]
    return sorted(take, key=lambda u: (units[u].last, units[u].cls == RECHECK))
