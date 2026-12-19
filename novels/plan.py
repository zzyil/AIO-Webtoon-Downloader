"""What each chapter of the site's list is to us right now.

One function for both the update check and the download (novels/run.py): the check
must never offer what a run would not take, nor hide what it would.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

from novels.identity import Synced
from novels.store import State

HELD = "held"        # in a book
WAITING = "waiting"  # downloaded, not in a book yet
NEW = "new"          # to be had, and not here
RECHECK = "recheck"  # here in doubtful form, and the site offers its own text
LOCKED = "locked"    # not to be had
RETIRED = "retired"  # the site split or merged it; what replaced it counts


@dataclass
class Unit:
    cls: str
    why: str = ""          # of NEW: "failed" | "lost" (its file is gone) | "unlocked" | ""
    ignored: bool = False  # crossed out: never fetched, whatever its class
    last: bool = False     # failed before: asked for after all others, so it cannot use up a run's patience
    nopic: bool = False    # held, but without some of its pictures: fetched again when it is named


def classify(synced: Synced, known: Dict[str, dict], state: Optional[State], waiting: Dict[str, dict]) -> Dict[str, Unit]:
    """By uid, in the list's order. A successful RECHECK must leave the chapter HELD,
    or every check would offer it again: an edited one counts as settled once its
    place is proven, since the user's text is never replaced."""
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
            u = Unit(RECHECK if doubtful and not locked else HELD, last=note.get("recheck") == "failed",
                     nopic=bool(r.get("nopic")) and not doubtful and not r.get("edited") and not locked)
        elif (known.get(uid) or {}).get("retired"):
            u = Unit(RETIRED)
        elif locked:
            u = Unit(LOCKED)
        else:
            was = note.get("state")
            u = Unit(NEW, "failed" if was == "missing" else "lost" if (known.get(uid) or {}).get("hash") else
                     "unlocked" if was == "locked" else "", last=was == "missing")
        u.ignored = bool(note.get("ignored"))
        out[uid] = u
    return out


def todo(units: Dict[str, Unit], wanted: List[str]) -> List[str]:
    """What a run fetches of `wanted`, in the order it asks: new chapters, then
    doubtful ones, then those that failed before."""
    take = [u for u in wanted if units[u].cls in (NEW, WAITING, RECHECK) and not units[u].ignored]
    return sorted(take, key=lambda u: (units[u].last, units[u].cls == RECHECK))
