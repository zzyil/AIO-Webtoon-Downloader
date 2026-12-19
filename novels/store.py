"""What a novel's folder holds, and how it changes without ever losing text.

The user's books ARE the store: there is no second copy of the text, so a wrong
overwrite is gone for good. This module owns every write to the books, the index
and the staging folder. It knows nothing of EPUB (the `codec` does) or of sites.

How it works
------------
Every chapter copy carries a record with a revision (`rev`). The true state is a
JOIN over everything in the folder: the index, each book, and the staging folder
if it is complete. For each unit a copy the user edited wins, else the highest
revision. `Store.converge` computes that state, applies the chapters waiting in
tmp, works out which files should exist, and writes the ones that differ:

    1 write every changed book into .aio_novel_stage/<gen>/ and read it back
    2 write commit.json there: from here the change is decided as a whole
    3 move each staged book over its final name; remove books no longer needed
    4 write the index, then the ledger; the caller then drops what it had in tmp

A kill at any point needs no repair code: before 2 the stage is ignored, after 2
it takes part in the join, and the next converge writes whatever still differs.
Regrouping and corrections across several books are the same four steps.

`_spare` is the one gate in front of every overwrite and delete of a book: a file
holding anything that no other file holds, a chapter's text or something the user
added (Book.extra), is moved to "Kept copies/" instead.

Facts and owners
----------------
- book manifest: its chapters' records, `dead` (texts removed on purpose, so an
  old copy cannot bring them back), the series settings as of that write, the
  metadata we wrote.
- index (`.aio_novel.json`): the same records as a cache, units that have no text
  yet, `notes` (cross-outs, the site's state, tried sources, open questions) and file stamps.
  Losing it costs the notes only.

Record: uid, key (fixed-width sort key: the reading order), rev, hash, size,
trans ("own" | "other" | "ai"), placed (proven to be the right chapter), edited,
fill (the source chapter a stand-in came from), absorbed (hashes of edits already
taken in), nopic (pictures the site no longer had), parts (of a volume put together from
several rows: how many the site had), part + layout (split books), retired (the site split or merged it),
info (label, title, site id, volume; opaque here apart from label and volume).

Read by: novels/run.py. Tests: tests/test_novel_store.py stops at every write of
every operation, in memory with a toy codec.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

INDEX = ".aio_novel.json"
STAGE = ".aio_novel_stage"
COMMIT = "commit.json"
EXPORTS = "Chapters"
KEPT = "Kept copies"
SCHEMA = 1

DEFAULT_SETTINGS = {"group": "book", "split": None, "keep": False, "other": False, "layout": 1, "rev": 0}
_LAYOUT_KEYS = ("group", "split", "keep")


class Busy(Exception):
    """A file could not be read or kept changing. No text was lost; try later."""


class IndexUnusable(Exception):
    """set_ignored: there is no index, or it is broken or of a newer version. The next
    run writes a new one."""


class Newer(Exception):
    """The books were written by a later version, in a way this one would get wrong:
    such a version sets settings["needs"] to the SCHEMA a reader must know."""


class Stale(Exception):
    """codec.write: a book the index vouched for is not what it says (bad sectors
    change neither size nor time). The next attempt reads every book instead of
    trusting the index."""


class Damaged(Exception):
    """codec.read: this is our book, but part of it cannot be read.
    `book` holds what could be (None: nothing)."""

    def __init__(self, book: Optional["Book"] = None) -> None:
        super().__init__("damaged")
        self.book = book


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------

@dataclass
class Copy:
    """One chapter's text somewhere. `rec` is the record stored beside it, `hash`
    what the text hashes to now; they differ when someone edited the file."""
    rec: dict
    hash: str
    fetch: Callable[[], Any]  # the body, in whatever shape the codec writes
    path: str = ""
    # Converted books only: `hash` is what it was before the conversion (the letters
    # are the same), `real` what the text hashes to as it is now.
    real: str = ""

    @property
    def fresh(self) -> bool:
        return self.hash != self.rec["hash"]


@dataclass
class Book:
    slot: str               # "book" | "part:3" | "vol:<id>" | "ch:<uid>"
    layout: int
    gen: int
    settings: dict
    units: Dict[str, Copy] = field(default_factory=dict)
    dead: Dict[str, int] = field(default_factory=dict)
    gaps: list = field(default_factory=list)     # [key, label, state]: pages for absent chapters
    meta: dict = field(default_factory=dict)     # as found in the file
    written: dict = field(default_factory=dict)  # the app's own values; a difference is the user's change
    # Another program rebuilt the file: chapters recognised by their markers only.
    # Read from, never written to.
    converted: bool = False
    # What the file holds that is neither a chapter nor ours: name -> [checksum,
    # place]. place: the uid of the chapter a page follows in the reading order ("" =
    # before the first), None = not in the reading order, False = means something in
    # this very file only, so it is never taken to another one.
    extra: Dict[str, list] = field(default_factory=dict)
    # Set by converge, read by codec.write. base: the book whose cover and style this
    # one takes over. sources: [(path, names)], whose extras it takes over.
    base: str = ""
    sources: list = field(default_factory=list)

    def hashes(self) -> Dict[str, str]:
        return {u: c.hash for u, c in self.units.items()}


@dataclass
class Result:
    done: List[str] = field(default_factory=list)      # pending ids that can leave tmp
    refused: Dict[str, str] = field(default_factory=dict)  # pending id -> why (also leaves tmp)
    waiting: List[str] = field(default_factory=list)   # stays in tmp
    written: List[str] = field(default_factory=list)
    held: List[str] = field(default_factory=list)      # open in another program
    kept: List[str] = field(default_factory=list)      # moved to Kept copies
    extras: List[str] = field(default_factory=list)    # duplicate books, left alone
    foreign: List[str] = field(default_factory=list)   # listed, but nothing of ours left in it
    others: List[str] = field(default_factory=list)    # of another novel or translation, left alone


class Disk:
    """The real file system. Every change goes through one of these methods, which
    is what lets the tests stop between any two of them."""

    _BACKOFF = (0.05, 0.1, 0.2, 0.4, 0.8, 1.2, 1.6)  # atomic_io's: antivirus, library scan

    def list(self, folder: str) -> List[str]:
        try:
            return sorted(os.listdir(folder))
        except (FileNotFoundError, NotADirectoryError):
            return []

    def stamp(self, path: str) -> Optional[Tuple[int, int]]:
        try:
            st = os.stat(path)
        except FileNotFoundError:
            return None
        return st.st_size, st.st_mtime_ns

    def read(self, path: str) -> Optional[bytes]:
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except FileNotFoundError:
            return None

    def mkdir(self, path: str) -> None:
        os.makedirs(path, exist_ok=True)

    def write(self, path: str, data: bytes) -> None:
        with open(path, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())

    def _patiently(self, act: Callable[[], None]) -> None:
        for delay in (*self._BACKOFF, None):
            try:
                return act()
            except PermissionError:
                if delay is None:
                    raise
                time.sleep(delay)

    def move(self, src: str, dst: str) -> None:
        """Atomic. PermissionError when dst stays open elsewhere; unlike
        atomic_io.commit it never copies in place, which a kill would truncate."""
        self._patiently(lambda: os.replace(src, dst))

    def remove(self, path: str) -> None:
        try:
            self._patiently(lambda: os.remove(path))
        except FileNotFoundError:
            pass

    def rmdir(self, path: str) -> None:
        try:
            os.rmdir(path)
        except OSError:
            pass  # absent, or something of someone else's is in it


def new_uid(site: str, site_id: str, taken: Iterable[str]) -> str:
    """The permanent id for a unit first seen as *site_id*. Derived, so a run that
    lost its index gives the same chapter the same id; salted when the site has
    given an old id to a new chapter."""
    taken, n = set(taken), 0
    while True:
        uid = hashlib.sha1(f"{site}\0{site_id}\0{n}".encode("utf-8", "surrogatepass")).hexdigest()[:16]
        if uid not in taken:
            return uid
        n += 1


# --------------------------------------------------------------------------
# State: the join
# --------------------------------------------------------------------------

@dataclass
class State:
    settings: dict
    gen: int
    recs: Dict[str, dict]            # every known unit, with or without text
    live: Dict[str, Copy]            # the winning copy of each unit that has text
    dead: Dict[str, int]
    notes: Dict[str, dict]
    files: Dict[str, Book]           # final books by path
    stages: Dict[str, Dict[str, Book]]  # committed stage folder -> its books
    junk: List[str]                  # stage folders that never committed
    stamps: Dict[str, Any]           # every book-like file, ours or not
    extras: List[str]
    foreign: List[str]
    others: List[str]
    damaged: List[str]
    clash: Dict[str, List[str]]      # uid -> hashes of the user's other edits of it

    def missing(self) -> List[str]:
        """Units that had text whose file is gone."""
        return [u for u, r in self.recs.items() if r.get("hash") and u not in self.live]


def _rank(c: Copy) -> tuple:
    return c.rec["rev"], c.rec.get("layout") or 0


def _is_export(path: str) -> bool:
    return os.path.basename(os.path.dirname(path)) == EXPORTS


class Store:
    """One series folder. The caller holds the book lock (novels/locks.py) around
    every method. `hid`: the series, compared with settings["hid"] of each book."""

    def __init__(self, folder: str, codec: Any, disk: Optional[Disk] = None,
                 ledger: Callable[[State], None] = lambda s: None, hid: Optional[str] = None) -> None:
        self.folder, self.codec, self.disk, self.ledger, self.hid = folder, codec, disk or Disk(), ledger, hid
        self._trust_index = True
        self._by_size = False

    def _p(self, *parts: str) -> str:
        return os.path.join(self.folder, *parts)

    def _rel(self, path: str) -> str:
        return os.path.relpath(path, self.folder).replace("\\", "/")

    def _load_index(self) -> dict:
        raw = self.disk.read(self._p(INDEX))
        try:
            idx = json.loads(raw) if raw else {}
        except ValueError:
            idx = {}
        return idx if isinstance(idx, dict) and idx.get("schema") == SCHEMA else {}

    def _scan(self, folder: str) -> Iterable[str]:
        for name in self.disk.list(folder):
            if name.lower().endswith(self.codec.ext) and not name.startswith("."):
                yield os.path.join(folder, name)

    def _cached(self, path: str, stamp: Any, idx: dict) -> Optional[Book]:
        """The book as the index remembers it, when neither has changed since."""
        e = (idx.get("files") or {}).get(self._rel(path))
        if not self._trust_index or not e or "extra" not in e:
            return None
        if e["stamp"] != list(stamp) and not (self._by_size and e["stamp"][0] == stamp[0]):
            return None
        units = {}
        for uid, rev in e["units"].items():
            rec = idx["units"].get(uid)
            if not rec or rec["rev"] != rev:
                return None
            units[uid] = Copy(rec, rec["hash"], lambda u=uid: self.codec.fetch(path, u), path)
        return Book(e["slot"], e["layout"], e["gen"], e["settings"], units, e["dead"], e["gaps"],
                    e["meta"], e["written"], extra=e["extra"])

    def _open(self, path: str, idx: dict, damaged: List[str]) -> Tuple[Optional[Book], Any]:
        stamp = self.disk.stamp(path)
        if stamp is None:
            return None, None
        book = self._cached(path, stamp, idx)
        if book is None:
            try:
                book = self.codec.read(path)
            except Damaged as d:
                damaged.append(path)
                book = d.book
            except OSError as e:
                # Not "absent": acting on that would download the chapters again.
                raise Busy(f"{os.path.basename(path)} can't be read right now") from e
        for uid, c in (book.units.items() if book else ()):
            c.path = path
            if book.converted or path in damaged:  # markers hold part of a record
                c.rec = {**((idx.get("units") or {}).get(uid) or {}), **c.rec}
        return book, stamp

    def _others(self, idx: dict, files: Dict[str, Book]) -> List[str]:
        """Books of another novel, or of another translation of this one, that someone
        put into the folder. Joining them would mix two texts in one book."""
        def whose(s: dict) -> tuple:
            return s.get("hid"), s.get("edition")
        votes: Dict[tuple, int] = {}
        for b in files.values():
            if b.settings.get("hid") and self.hid in (None, b.settings["hid"]):
                votes[whose(b.settings)] = votes.get(whose(b.settings), 0) + len(b.units)
        mine = idx.get("settings") or {}
        # Without an index, the translation most of the chapters are in.
        us = whose(mine) if mine.get("hid") else max(votes, key=lambda k: (votes[k], str(k))) if votes else (self.hid, None)
        return [p for p, b in files.items() if b.settings.get("hid") and us[0] and whose(b.settings) != us]

    def load(self, by_size: bool = False) -> State:
        """`by_size`: a book of the recorded size counts as unchanged although its time
        differs. For update checks, which must not read 3,000 books because the library
        was copied; a run reads them, since an edit can keep the size."""
        self._by_size = by_size
        try:
            return self._load()
        finally:
            self._by_size = False

    def _load(self) -> State:
        idx = self._load_index()
        listed = idx.get("files") or {}
        files: Dict[str, Book] = {}
        stamps: Dict[str, Any] = {}
        damaged: List[str] = []
        foreign: List[str] = []
        for path in [*self._scan(self.folder), *self._scan(self._p(EXPORTS))]:
            book, stamp = self._open(path, idx, damaged)
            if stamp is not None:
                stamps[path] = stamp
            if book is not None:
                files[path] = book
            elif self._rel(path) in listed and path not in damaged:
                foreign.append(path)
        stages: Dict[str, Dict[str, Book]] = {}
        junk = []
        for name in self.disk.list(self._p(STAGE)):
            d = self._p(STAGE, name)
            if self.disk.read(os.path.join(d, COMMIT)) is None:
                junk.append(d)
                continue
            stages[d] = {}
            for path in self._scan(d):
                book, _ = self._open(path, {}, damaged)
                if book is not None:
                    stages[d][path] = book

        others = self._others(idx, files)
        for path in others:
            files.pop(path)

        # Two files for one place (a cloud client's conflict copy, a backup the
        # user made beside it): use one, leave and report the rest.
        extras: List[str] = []
        best: Dict[tuple, str] = {}
        for path in sorted(files, key=lambda p: (files[p].gen, self._rel(p) in listed, p), reverse=True):
            b = files[path]
            # (A salvaged book no longer says which place it had: its slot is "".)
            if not b.converted and b.slot and best.setdefault((b.slot, b.layout), path) != path:
                extras.append(path)
        for path in extras:
            files.pop(path)

        books = [*files.values(), *(b for s in stages.values() for b in s.values())]
        settings = max([idx.get("settings") or DEFAULT_SETTINGS, *(b.settings for b in books)],
                       key=lambda s: s["rev"])
        if settings.get("needs", 0) > SCHEMA:
            raise Newer()
        # Such a copy stays the user's after a regrouping, when it is the only file of
        # the old layout: the index lists every old file of ours that is still to go.
        holders: Dict[str, int] = {}
        for b in books:
            for uid in b.units:
                holders[uid] = holders.get(uid, 0) + 1
        for path, b in list(files.items()) if listed else ():
            if self._rel(path) not in listed and not b.converted and path not in damaged \
                    and b.layout < settings["layout"] and all(holders[u] > 1 for u in b.units):
                extras.append(path)
                books.remove(files.pop(path))
        dead: Dict[str, int] = {}
        for src in (idx.get("dead") or {}, *(b.dead for b in books)):
            for uid, rev in src.items():
                dead[uid] = max(rev, dead.get(uid, 0))
        recs: Dict[str, dict] = dict(idx.get("units") or {})
        gen = max([idx.get("gen", 0), settings["rev"], *dead.values(), *(b.gen for b in books),
                   *(r["rev"] for r in recs.values())])
        copies: Dict[str, List[Copy]] = {}
        doubtful = set()  # ids of copies to use only when there is no other
        for b in books:
            for uid, c in b.units.items():
                copies.setdefault(uid, []).append(c)
                if b.converted or c.path in damaged:
                    doubtful.add(id(c))
        live: Dict[str, Copy] = {}
        clash: Dict[str, List[str]] = {}
        for uid, cs in copies.items():
            top = max(cs, key=_rank)
            seen = set(top.rec.get("absorbed") or ())
            # Text taken in before is no news, unless it was put back after that: then
            # it stands beside the newest record.
            edits = [c for c in cs if c.fresh and c.hash != top.rec["hash"]
                     and (c.hash not in seen or c.rec["rev"] == top.rec["rev"])]
            good = [c for c in cs if c.hash == top.rec["hash"]]
            alive = top.rec["rev"] > dead.get(uid, 0)
            if not edits and not good and alive:
                edits = cs  # only older texts are left of it: better than none
            if edits:
                # An edit outranks every revision of ours; a main book's outranks an export's.
                pick = max(edits, key=lambda c: (not _is_export(c.path), _rank(c), c.path))
                others = sorted({c.hash for c in edits} - {pick.hash})
                if others:
                    clash[uid] = others
                live[uid] = Copy({**top.rec, "hash": pick.hash, "edited": True, "rev": gen + 1,
                                  "absorbed": sorted(seen | {c.hash for c in edits} | {top.rec["hash"]})},
                                 pick.hash, pick.fetch, pick.path)
            elif alive:
                # `top` can itself be a stale edit that was taken in since; use a
                # copy whose text is what the record says.
                pick = min(good, key=lambda c: id(c) in doubtful)
                rec = top.rec
                if pick.real and pick.real != pick.hash:  # what the converter lost is lost: say so
                    rec = {**rec, "hash": pick.real, "rev": gen + 1}
                live[uid] = Copy(rec, rec["hash"], pick.fetch, pick.path)
            if uid in live:
                recs[uid] = live[uid].rec
                dead.pop(uid, None)
            elif uid not in recs or recs[uid]["rev"] < top.rec["rev"]:
                recs[uid] = {**top.rec, "hash": None} if uid in dead else top.rec
        return State(settings, gen, recs, live, dead, dict(idx.get("notes") or {}), files, stages, junk,
                     stamps, extras, foreign, others, damaged, clash)

    # ----------------------------------------------------------------------
    # Pending chapters against what is held (plan D1c)
    # ----------------------------------------------------------------------

    def _apply(self, s: State, pending: List[dict], gen: int, res: Result) -> List[str]:
        """Apply pending items to `s`; returns the ids to drop from tmp once the
        books are in place. Items:
          {id, op:"text", rec, hash, fetch, correction?}  a chapter's text
          {id, op:"proof", uid, hash, ok}                 the text with this hash was checked
          {id, op:"retire", uid, by:[uids]}               the site split or merged it
          {id, op:"align", moves:{from: to}, fill:{from: source id}}
                                                          stand-ins sit one or more rows off
        Applying an item a second time changes nothing: it stays in tmp until the
        result is in a final book, and a kill can come before it is dropped."""
        taken: List[str] = []

        def put(uid: str, rec: dict, hash_: str, fetch: Callable, path: str = "") -> None:
            old = s.recs.get(uid) or {}
            # Place and title come from the latest list, not from the day it was fetched.
            rec = {**rec, **{k: old[k] for k in ("key", "info") if k in old}, "uid": uid, "hash": hash_, "rev": gen}
            for k in ("part", "layout"):
                rec.pop(k, None)
                if k in old:
                    rec[k] = old[k]
            s.recs[uid], s.live[uid] = rec, Copy(rec, hash_, fetch, path)
            s.dead.pop(uid, None)

        def mark(uid: str, **kw: Any) -> None:
            c = s.live[uid]
            if any(c.rec.get(k) != v for k, v in kw.items()):
                s.recs[uid] = c.rec = {**c.rec, **kw, "rev": gen}

        def kill(uid: str, **kw: Any) -> None:
            if s.live.pop(uid, None) is not None:
                s.dead[uid] = gen
            if uid in s.recs:
                s.recs[uid] = {**s.recs[uid], "hash": None, "edited": False, "fill": None, **kw}

        for p in pending:
            if p["op"] != "align":
                continue
            before, landed = dict(s.live), set()
            for a, b in p["moves"].items():
                src, there = before.get(a), before.get(b)
                if src is None or src.rec.get("fill") != p["fill"][a]:
                    continue  # done in an earlier attempt, or replaced since
                if there and there.rec.get("edited") and b not in p["moves"]:
                    continue
                put(b, {k: src.rec.get(k) for k in ("trans", "placed", "edited", "fill", "size", "absorbed")},
                    src.hash, src.fetch, src.path)
                landed.add(b)
            for a in p["moves"]:
                if a not in landed and a in before and before[a].rec.get("fill") == p["fill"][a] \
                        and p["moves"][a] in landed:
                    kill(a)
            taken.append(p["id"])

        texts = {p["rec"]["uid"] for p in pending if p["op"] == "text"}
        blocked: Dict[str, str] = {}  # successor, or retire id -> why; "" = wait for the rest
        for p in pending:
            if p["op"] != "retire":
                continue
            old = s.live.get(p["uid"])
            if old and old.rec.get("edited"):
                why: Optional[str] = "the chapter it replaces was edited by you"
            else:
                why = "" if any(u not in texts and u not in s.live for u in p["by"]) else None
            if why is not None:
                blocked.update({u: why for u in (p["id"], *p["by"])})

        def stopped(key: str, pid: str) -> bool:
            if key not in blocked:
                return False
            if blocked[key]:
                res.refused[pid] = blocked[key]
            else:
                res.waiting.append(pid)
            return True

        for p in pending:
            if p["op"] != "text":
                continue
            new, uid = p["rec"], p["rec"]["uid"]
            have = s.live.get(uid)
            if have is None and stopped(uid, p["id"]):
                continue
            if have is None and (s.notes.get(uid) or {}).get("ignored"):
                res.refused[p["id"]] = "crossed out"
                continue
            taken.append(p["id"])
            if have is None:
                put(uid, new, p["hash"], p["fetch"])
            elif have.rec.get("edited"):
                if new.get("trans") == "own":
                    mark(uid, placed=True)
            elif have.hash == p["hash"]:
                if have.rec.get("trans") != "own" or not have.rec.get("placed"):
                    mark(uid, trans=new.get("trans"), fill=new.get("fill"),
                         placed=bool(new.get("placed") or have.rec.get("placed")))
            elif p.get("correction") or (new.get("trans") == "own" and have.rec.get("trans") != "own"):
                # Otherwise it stays: own text is not fetched twice by intent, and
                # one stand-in replaces another only when told it is a correction.
                put(uid, new, p["hash"], p["fetch"])

        for p in pending:
            if p["op"] == "proof":
                have = s.live.get(p["uid"])
                if have and have.rec.get("edited"):
                    if p["ok"]:
                        mark(p["uid"], placed=True)
                elif have and have.hash == p["hash"]:  # else another text is there by now
                    if p["ok"]:
                        mark(p["uid"], placed=True)
                    elif have.rec.get("trans") != "own":
                        kill(p["uid"])
                taken.append(p["id"])
            elif p["op"] == "retire" and not stopped(p["id"], p["id"]):
                kill(p["uid"], retired=True)
                taken.append(p["id"])
        return taken

    # ----------------------------------------------------------------------
    # Which files should exist
    # ----------------------------------------------------------------------

    def _assign_parts(self, s: State) -> None:
        """Give each unit without one a part number. A unit never changes part
        afterwards, so a finished part is rewritten only for a late insert, which
        goes where its neighbour is. split = ["ch", n] or ["size", n]."""
        mode, limit = s.settings["split"]
        layout = s.settings["layout"]
        weight = (lambda r: 1) if mode == "ch" else (lambda r: r.get("size") or 0)
        # A unit whose file is gone keeps its seat: it will be downloaded again.
        order = sorted((r for u, r in s.recs.items() if u in s.live or (r.get("layout") == layout and r.get("hash"))),
                       key=lambda r: (r["key"], r["uid"]))
        used: Dict[int, int] = {}
        for r in order:
            if r.get("layout") == layout:
                used[r["part"]] = used.get(r["part"], 0) + weight(r)
        later: List[Optional[int]] = [None] * len(order)
        nxt = None
        for i in range(len(order) - 1, -1, -1):
            if order[i].get("layout") == layout:
                nxt = order[i]["part"]
            later[i] = nxt
        prev = None
        for i, r in enumerate(order):
            if r.get("layout") != layout:
                part = prev or later[i] or 1
                if later[i] is None and used.get(part) and used[part] + weight(r) > limit:
                    part += 1
                used[part] = used.get(part, 0) + weight(r)
                r = {**r, "part": part, "layout": layout}
                s.recs[r["uid"]] = s.live[r["uid"]].rec = r
            prev = r["part"]

    def _slots(self, s: State) -> Dict[str, List[str]]:
        group = s.settings["group"]
        if group == "split":
            self._assign_parts(s)
        out: Dict[str, List[str]] = {}
        for uid in sorted(s.live, key=lambda u: (s.recs[u]["key"], u)):
            r = s.recs[uid]
            slot = {"book": "book", "split": f"part:{r.get('part')}", "chapter": f"ch:{uid}",
                    "volume": f"vol:{(r.get('info') or {}).get('volume', '')}"}[group]
            out.setdefault(slot, []).append(uid)
            if s.settings["keep"] and group != "chapter":
                out[f"ch:{uid}"] = [uid]
        return out

    def _gaps(self, s: State, uids: List[str], order: List[dict]) -> list:
        """Chapters known to be absent BETWEEN the ones in this book."""
        if len(uids) < 2:
            return []
        lo, hi = s.recs[uids[0]]["key"], s.recs[uids[-1]]["key"]
        out = []
        for r in order:
            note = s.notes.get(r["uid"]) or {}
            if lo < r["key"] < hi and not note.get("ignored"):
                out.append([r["key"], (r.get("info") or {}).get("label", ""), note.get("state", "missing")])
        return out

    # ----------------------------------------------------------------------
    # Writing
    # ----------------------------------------------------------------------

    def _spare(self, path: str, book: Optional[Book], s: State, safe: Dict[str, Dict[str, str]],
               bits: Dict[str, set], res: Result) -> bool:
        """The gate before `path` is overwritten or removed. True: every text in it
        is in another file too (`safe`: path -> {uid: hash}), has a newer revision
        in one, or was removed on purpose; and everything the user added is in one
        (`bits`: path -> checksums). Otherwise the file is moved aside."""
        ok = book is not None and path not in s.damaged
        others = [f for p, f in safe.items() if p != path]
        if ok and book.extra:
            ok = all(any(e[0] in f for p, f in bits.items() if p != path) for e in book.extra.values())
        for uid, c in (book.units.items() if ok else ()):
            if any(f.get(uid) == c.hash for f in others):
                continue
            if c.fresh:
                ok = c.hash in (s.recs[uid].get("absorbed") or ()) and c.hash not in s.clash.get(uid, ()) \
                    and any(uid in f for f in others)
            else:
                ok = s.dead.get(uid, 0) >= c.rec["rev"] or (
                    s.recs[uid]["rev"] > c.rec["rev"] and any(uid in f for f in others))
            if not ok:
                break
        if ok:
            return True
        self.disk.mkdir(self._p(KEPT))
        stem, ext = os.path.splitext(os.path.basename(path))
        there = {n.lower() for n in self.disk.list(self._p(KEPT))}
        n, name = 1, stem + ext
        while name.lower() in there:
            n += 1
            name = f"{stem} ({n}){ext}"
        self.disk.move(path, self._p(KEPT, name))
        res.kept.append(f"{KEPT}/{name}")
        return False

    def converge(self, pending: Iterable[dict] = (), *, meta: Optional[dict] = None,
                 settings: Optional[dict] = None, records: Optional[Dict[str, dict]] = None,
                 notes: Optional[Dict[str, dict]] = None) -> Result:
        """Bring the folder to its settled state with `pending` applied.

        records: units the site lists, {uid: {key, info}}: new ones, or changes.
        notes: {uid: fields}, added to what is noted there; None takes a field away.
        settings: group/split/keep regroup the series; `other` alone does not.
        Raises Busy when it could not finish deciding; no text is lost."""
        kept: List[str] = []
        for _ in range(3):
            res = Result()
            finished = self._once(list(pending), meta or {}, settings, records or {}, notes or {}, res)
            kept += res.kept
            if finished:
                res.kept = kept
                return res
        raise Busy("the books keep changing")

    def _once(self, pending: List[dict], meta: dict, settings: Optional[dict], records: Dict[str, dict],
              notes: Dict[str, dict], res: Result) -> bool:
        """One attempt. False: someone wrote to a book meanwhile, decide again."""
        disk = self.disk
        s = self.load()
        res.extras, res.foreign, res.others = ([self._rel(p) for p in ps] for ps in (s.extras, s.foreign, s.others))
        gen = s.gen + 2  # load() may have stamped the user's edits with +1
        if settings:
            new = {**s.settings, **settings}
            if any(new[k] != s.settings[k] for k in _LAYOUT_KEYS):
                new["layout"] = s.settings["layout"] + 1
            if new != s.settings:
                s.settings = {**new, "rev": gen}
        for uid, r in records.items():
            old = s.recs.get(uid) or {"uid": uid, "hash": None}
            if any(old.get(k) != v for k, v in r.items()):
                s.recs[uid] = {**old, **r, "rev": gen}
                if uid in s.live:
                    s.live[uid].rec = s.recs[uid]
        self._place(s, gen)
        for uid, n in notes.items():
            s.notes[uid] = {k: v for k, v in {**(s.notes.get(uid) or {}), **n}.items() if v is not None}
        taken = self._apply(s, pending, gen, res)

        slots = self._slots(s)
        layout = s.settings["layout"]
        at = {b.slot: p for p, b in sorted(s.files.items(), key=lambda x: x[0] not in s.damaged)
              if b.layout == layout and not b.converted}
        old = {p: b for p, b in s.files.items() if not b.converted and (b.layout != layout or b.slot not in slots)}
        incoming = self._incoming(s, slots, old, at)
        inherited = self._user_meta([b for b in s.files.values() if not b.converted])
        first = next((p for p, b in s.files.items() if not b.converted), "")
        free = {os.path.normcase(p) for p, b in s.files.items() if b.layout != layout and not b.converted}
        free |= {os.path.normcase(p) for p in s.damaged if p not in at.values()}
        used = {os.path.normcase(p) for p in s.stamps} - free
        absent = sorted((r for u, r in s.recs.items() if u not in s.live and not r.get("retired")), key=lambda r: r["key"])
        targets: Dict[str, Tuple[str, Book]] = {}  # slot -> (final path, book)
        for slot, uids in slots.items():
            path = at.get(slot)
            cur = s.files[path] if path else None
            ours = {**(cur.written if cur else {}), **meta}
            # A book that goes whole into this one (its volume was renamed, say) hands
            # over its own title and cover too.
            heir = [p for p, b in old.items() if b.units and not _is_export(p) and set(b.units) <= set(uids)]
            before = path or (heir[0] if len(heir) == 1 else "")
            theirs = self._user_meta([s.files[before]]) if before else inherited
            book = Book(slot, layout, gen, s.settings, {u: s.live[u] for u in uids}, dict(s.dead),
                        self._gaps(s, uids, absent), {**ours, **theirs}, ours, base=before or first,
                        sources=[*([(path, list(cur.extra))] if cur else ()), *incoming.get(slot, ())])
            if cur and path not in s.damaged and slot not in incoming and not self._differs(cur, book):
                continue
            targets[slot] = (path or self._name(slot, s, used), book)
        final = {p for p, _ in targets.values()}
        gone = [p for p in old if p not in final]

        # 1-2: the whole change, off to the side, then decided by one write.
        for d in s.junk:
            self._drop_stage(d)
        stage = self._p(STAGE, f"{gen:08d}")
        staged: Dict[str, str] = {}
        if targets:
            disk.mkdir(stage)
            for n, (slot, (_path, book)) in enumerate(targets.items()):
                staged[slot] = os.path.join(stage, f"{n:05d}{self.codec.ext}")
                try:
                    self.codec.write(staged[slot], book)
                    back = self.codec.read(staged[slot])
                except (Stale, Damaged):
                    self._trust_index = False
                    return False
                want = [(u, c.hash, c.rec["rev"], c.rec["hash"]) for u, c in book.units.items()]
                if back is None or [(u, c.hash, c.rec["rev"], c.rec["hash"]) for u, c in back.units.items()] != want:
                    raise Busy("a book did not read back as it was written")
                book.extra = back.extra
            # A book changed by someone since load() needs no check here: the swap
            # below refuses it, and the next attempt's join prefers their edit.
            disk.write(os.path.join(stage, COMMIT), b"{}")

        # 3: `safe` is what each file holds right now (a converted one is the
        # user's to delete, so it does not count).
        safe = {p: b.hashes() for p, b in s.files.items() if not b.converted}
        for books in s.stages.values():
            safe.update({p: b.hashes() for p, b in books.items()})
        safe.update({staged[k]: b.hashes() for k, (_p, b) in targets.items()})
        bits = {p: {e[0] for e in b.extra.values()} for p, b in
                [*((p, b) for p, b in s.files.items() if not b.converted),
                 *(x for books in s.stages.values() for x in books.items()),
                 *((staged[k], b) for k, (_p, b) in targets.items())]}
        # Books that only gain chapters first: after a kill in between, what the
        # user sees has chapters twice rather than not at all.
        for slot in sorted(targets, key=lambda k: bool(set(safe.get(targets[k][0], ())) - set(targets[k][1].units))):
            path, book = targets[slot]
            try:
                if disk.stamp(path) != s.stamps.get(path):
                    return False
                if path in s.stamps:
                    self._spare(path, s.files.get(path), s, safe, bits, res)
                else:
                    disk.mkdir(os.path.dirname(path))
                disk.move(staged[slot], path)
            except PermissionError:
                res.held.append(self._rel(path))
                continue
            safe[path], bits[path] = safe.pop(staged[slot]), bits.pop(staged[slot])
            s.stamps[path], s.files[path] = disk.stamp(path), book
            if path in s.damaged:
                s.damaged.remove(path)
            res.written.append(self._rel(path))
        for path in gone:
            try:
                if disk.stamp(path) != s.stamps.get(path):
                    return False
                if self._spare(path, s.files[path], s, safe, bits, res):
                    disk.remove(path)
            except PermissionError:
                res.held.append(self._rel(path))
                continue
            for d in (safe, bits, s.stamps, s.files):
                d.pop(path, None)
        if gone:
            disk.rmdir(self._p(EXPORTS))  # only when nothing is left in it
        if not res.held:
            for d in [*s.stages, *([stage] if targets else [])]:
                self._drop_stage(d)

        # 4
        s.gen = gen
        self._write_index(s)
        self.ledger(s)
        (res.waiting if res.held else res.done).extend(taken)
        return True

    @staticmethod
    def _place(s: State, gen: int) -> None:
        """A chapter known only from a converted book's markers has no place when the
        site no longer lists it and the index is gone: it goes to the end."""
        seen = [u for b in s.files.values() for u in b.units]
        top = max((r["key"] for r in s.recs.values() if r.get("key")), default="0")
        for uid in dict.fromkeys([*seen, *s.recs]):
            r = s.recs.get(uid)
            if r is not None and not r.get("key"):
                top = f"{(int(top[:9]) // 1000 + 1) * 1000:09d}"  # the shape of identity._between's
                s.recs[uid] = {**r, "key": top, "rev": gen}
                if uid in s.live:
                    s.live[uid].rec = s.recs[uid]

    @staticmethod
    def _incoming(s: State, slots: Dict[str, List[str]], old: Dict[str, Book], at: Dict[str, str]) -> Dict[str, list]:
        """Where the things the user added go when their book does: a page to the book
        with the chapter it follows; pictures, fonts and the like along with the pages,
        or with the first chapter. slot -> [(old path, [names])]."""
        home = {u: slot for slot, uids in slots.items() for u in uids
                if not slot.startswith("ch:") or s.settings["group"] == "chapter"}
        out: Dict[str, list] = {}
        for path, b in old.items():
            if path in s.damaged or not home:
                continue
            to: Dict[str, List[str]] = {}
            first = next((home[u] for u in b.units if u in home), next(iter(home.values())))
            for name, (_crc, place) in b.extra.items():
                if isinstance(place, str):
                    to.setdefault(home.get(place, first), []).append(name)
            for name, (_crc, place) in b.extra.items():
                if place is None:
                    for slot in list(to) or [first]:
                        to.setdefault(slot, []).append(name)
            for slot, names in to.items():
                cur = s.files.get(at.get(slot, ""))
                have = {e[0] for e in cur.extra.values()} if cur else ()
                names = [n for n in names if b.extra[n][0] not in have]
                if names:
                    out.setdefault(slot, []).append((path, names))
        return out

    @staticmethod
    def _user_meta(books: List[Book]) -> dict:
        """Metadata the user changed in the same way in all of these books: what a
        new book of the series takes over. One part's own title is not."""
        return {k: v for k, v in (books[0].meta.items() if books else ())
                if all(k in b.meta and b.meta[k] == v != b.written.get(k) for b in books)}

    @staticmethod
    def _differs(cur: Book, new: Book) -> bool:
        def sig(b: Book) -> tuple:
            return [(u, c.rec["rev"], c.hash) for u, c in b.units.items()], [list(g) for g in b.gaps]
        return sig(cur) != sig(new)

    def _name(self, slot: str, s: State, used: set) -> str:
        """A path for a new book, stepping around files that are not ours to take."""
        folder = self._p(EXPORTS) if slot.startswith("ch:") and s.settings["group"] != "chapter" else self.folder
        stem = self.codec.name(slot, s.recs[slot[3:]] if slot.startswith("ch:") else None)
        n, path = 1, os.path.join(folder, stem + self.codec.ext)
        while os.path.normcase(path) in used:
            n += 1
            path = os.path.join(folder, f"{stem} ({n}){self.codec.ext}")
        used.add(os.path.normcase(path))
        return path

    def _drop_stage(self, d: str) -> None:
        """commit.json goes first: without it the rest means nothing."""
        self.disk.remove(os.path.join(d, COMMIT))
        for name in self.disk.list(d):
            self.disk.remove(os.path.join(d, name))
        self.disk.rmdir(d)
        self.disk.rmdir(self._p(STAGE))

    def note(self, uid: str, fields: dict) -> None:
        """Notes something without touching a book, for a run that may change nothing else.
        Without a usable index it is not noted (set_ignored says why none is started)."""
        idx = self._load_index()
        if idx:
            notes = idx.setdefault("notes", {})
            notes[uid] = {**(notes.get(uid) or {}), **fields}
            self._save_index(idx)

    def set_ignored(self, uids: Iterable[str], on: bool) -> None:
        """Crosses chapters out, or takes that back. Only the index changes and no book
        is opened, so the app can do it between two downloads; a run that is fetching
        sees it when it writes. Raises IndexUnusable rather than start a new index:
        that one would hide what the books have."""
        raw = self.disk.read(self._p(INDEX))
        idx = self._load_index()
        if not raw or not idx:
            raise IndexUnusable("missing" if raw is None else "unreadable")
        notes = idx.setdefault("notes", {})
        for uid in uids:
            note = {k: v for k, v in (notes.get(uid) or {}).items() if k != "ignored"}
            if on:
                note["ignored"] = True
            if note:
                notes[uid] = note
            else:
                notes.pop(uid, None)
        self._save_index(idx)

    def ignored(self) -> Optional[set]:
        """What is crossed out right now; None without a readable index."""
        idx = self._load_index()
        return {u for u, n in (idx.get("notes") or {}).items() if n.get("ignored")} if idx else None

    def _save_index(self, idx: dict) -> None:
        tmp = self._p(".tmp_" + INDEX)
        self.disk.write(tmp, json.dumps(idx, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogatepass"))
        try:
            self.disk.move(tmp, self._p(INDEX))
        except PermissionError:
            self.disk.remove(tmp)
            raise

    def _write_index(self, s: State) -> None:
        files = {}
        for p, b in s.files.items():
            if b.converted or p in s.damaged or any(c.fresh for c in b.units.values()):
                continue
            files[self._rel(p)] = {
                "stamp": list(s.stamps[p]), "slot": b.slot, "layout": b.layout, "gen": b.gen, "settings": b.settings,
                "units": {u: c.rec["rev"] for u, c in b.units.items()}, "dead": b.dead, "gaps": b.gaps,
                "meta": b.meta, "written": b.written, "extra": b.extra}
        try:
            self._save_index({"schema": SCHEMA, "gen": s.gen, "settings": s.settings, "units": s.recs, "dead": s.dead,
                              "notes": s.notes, "files": files})
        except PermissionError:
            pass  # it is a cache: the next run rebuilds it from the books
