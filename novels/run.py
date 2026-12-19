"""One novel run: --list-chapters, or download and bring the books up to date.

Entered from aio-dl.py main() (grep _run_novel there) when a handler that has a
`novel_source` says the link is a novel. `Host` carries what this package may not
import from aio-dl.py. Nothing of the comic run's resume block is shared: that one
wipes its tmp folder on a changed setting, and ours can hold the only copy of text.

Order of a run: read the site -> find the series' folder -> compare -> claim the
folder -> fetch each chapter into tmp -> put everything waiting there into the
books -> clean up. Locks: run, then book, then the ledger's.

Comparing can fetch a few chapters that are held already (_compare): ids and titles of a
changed list cannot say which chapter is which. When the texts fit no pairing, the run
stops before anything is changed and notes what it compared, so that later checks say so
without asking the site again. Losing that note, like all of them, costs requests only.

What decides the file layout: the series' own stored settings. Flags count only
when a series is new, or with --regroup: a script sends the same ones with every
update, and those must not merge a split series or scatter a single book. The app
sends a job instead (novels/job.py), and then no comic flag counts at all.

The tmp folder (tmpnovel_<hid>) holds units/ (novels/pending.py), run_params.json (what
was asked, for a resume) and run_meta.json: for the app's lists, under "chosen" the chapters
that a typed --chapters meant, and under "novel" what a local run needs to make good books
without the site. Its "fetched" says that the run
got to the end of its list; only then may a local run delete the folder, or finishing an
interrupted download would end it.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import statistics
import sys
import time
import zlib
from dataclasses import dataclass
from html import escape
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import atomic_io
import series_ledger
from item_kinds import NOVEL_TMP_PREFIX
from novels import choose, clean, epub, identity, locks, plan
from novels.job import Job, parse
from novels.pending import CHOICE, Pending
from novels.sources import LIGHT, UNKNOWN, BadBody, Empty, Gone, Locked, Net, Page, Series, Source, SourceError, best_edition
from novels.sources.registry import canonical, label
from novels.store import DEFAULT_SETTINGS, INDEX, SCHEMA, Busy, Newer, Stale, State, Store
from novels.text import Body, canon, words, xml_safe

# Starts every novel's hid. "~" turns up in no site's slug, so a novel can never be
# taken for a comic of that name (aio-dl.py _series_identity_matches, grep is_novel_hid).
HID = "novel~"
_NOTHING = "No chapters selected: "  # aio-dl.py --update-all looks for these words
NOTHING_NEW = _NOTHING + "everything asked for is already in the book."
# Chapters failing in a row: the site is down, not the chapter. An answer that says
# something about the one chapter (_ONE) counts a fifth of that: a site that
# changed its addresses must not be asked for 3,000 of them.
_GIVE_UP = 5
_ONE = (BadBody, Gone)
# Not for us, as the page itself says: no failure, and counted apart from those. So many
# in a row end the asking too; the rest is asked for by the next run, while these rest.
_SHUT = (Locked, Empty)
_SHUT_ROW = 25
# Store notes are by uid; this one is about the list itself: {"listed": rows, "moved":
# [[uid, sid]] found to be different texts, "at": when}. A check believes "moved" for a week.
_LIST = "*"
_BELIEVED = 7 * 86400
# Takes out of a chapter's note what an earlier page said (novels/plan.py classify reads
# met and times of a lock, label of an empty row).
_FORGET = {"met": None, "times": None, "label": None}
# The site's words in place of a chapter. Only in a short text: a story can say any of them.
_ERROR_PAGE = re.compile(
    r"\b(?:page|chapter|content|novel) (?:was |is |could )?not (?:be )?(?:found|available)\b|\b404\b.{0,20}\bnot found\b"
    r"|\benable javascript\b|\bchecking your browser\b|\bverify (?:that )?you are (?:a )?human\b", re.I)
_SIGN_IN = re.compile(r"\b(?:log|sign) ?in to (?:read|continue|view)\b", re.I)
_ODD = (ValueError, TypeError, KeyError, IndexError, AttributeError)  # an answer of a shape the source does not expect


@dataclass
class Host:
    """The parts of aio-dl.py a run uses."""
    request: Callable[..., Any]
    session: Any                                # what `request` uses; None for a local job
    emit: Callable[..., None]
    beat: Callable[[str, str], None]
    find_folder: Callable[..., Optional[str]]   # (title, hid, root, site, url, series_dir) -> folder | None
    claim_folder: Callable[..., str]            # (title, hid, root, site, url, series_dir, on_claim) -> folder
    rm_tree: Callable[[str], None]
    parse_size: Callable[[str], int]
    sanitize: Callable[[str], str]
    warn_duplicates: Callable[..., None]
    save_params: Callable[[str, str], None]     # (run_params.json path, library root)
    restore_params: Callable[[str], bool]       # puts a saved run's settings into args; False: no such file


class Stop(Exception):
    """Ends the run with a message. `code`: for the app (aio_core/progress.py FAILURE_TEXT)."""

    def __init__(self, message: str, code: str = "novel_failed") -> None:
        super().__init__(message)
        self.code = code


def hid_for(site: str, sid: str) -> str:
    """Ids can differ only in case, which Windows folder names do not tell apart."""
    tail = f"~{zlib.crc32(sid.encode()) & 0xffff:04x}" if sid != sid.lower() else ""
    return f"{HID}{site}~{sid}{tail}"


# --------------------------------------------------------------------------
# What was asked for
# --------------------------------------------------------------------------

def layout_from(args: Any, form: str, parse_size: Callable[[str], int]) -> dict:
    """The layout this command line asks for (a new series, or --regroup)."""
    asked = getattr(args, "_user_set_dests", set())
    out = {"group": "volume" if form == LIGHT else "book", "split": None, "keep": False}
    if getattr(args, "komikku", False) or "no_final_file" in asked:
        out["group"] = "chapter"
    elif getattr(args, "split", None):
        split = str(args.split).strip().lower()
        try:
            how = ["ch", int(split[:-2])] if split.endswith("ch") else ["size", parse_size(split)]
            if how[1] < 1:
                raise ValueError
        except ValueError:
            raise Stop(f"--split '{args.split}': use a number of chapters such as 100ch, or a size such as 5MB") from None
        out.update(group="split", split=how)
    out["keep"] = "keep_chapters" in asked and bool(args.keep_chapters) and out["group"] != "chapter"
    return out


def sid_of(hid: str) -> str:
    """The site's id out of hid_for's result."""
    sid = hid.split("~", 2)[2]
    head, _, tail = sid.rpartition("~")
    return head if head and hid_for("x", head) == f"{HID}x~{head}~{tail}" else sid


def choose_edition(series: Series, stored: Optional[str], wanted: List[str], exact: Optional[str] = None,
                   before: Optional[str] = None, start_over: str = "") -> str:
    """`stored` None: nothing binds the series to one yet ("" is a real id). `wanted`:
    --group, which aio-dl.py has split at its commas. `exact`: an id, from the app.
    `before`: what an earlier run was told, which stands until something else is asked
    for. `start_over`: how to get rid of what binds it, when that is not in a book."""
    if not series.editions:
        raise Stop(f"{series.title} has no chapters on this site.")
    listing = "; ".join(f"{e.name} ({e.count}, id {e.id})" for e in series.editions)

    def same(name: str) -> str:
        return re.sub(r"\s*,\s*", ",", name.strip()).casefold()
    asked = next((e for e in series.editions if e.id == exact), None) if exact is not None else next((e for w in [",".join(wanted or []), *(wanted or [])] for e in series.editions
                  if w and (w == e.id or same(w) == same(e.name))), None)
    if exact is not None and asked is None:
        raise Stop(f"The chosen translation is not on the site any more. There are: {listing}. Nothing was changed.", "novel_edition_gone")
    if wanted and asked is None:
        raise Stop(f"No translation named {', '.join(wanted)} here. There are: {listing}")
    if stored is not None:
        if asked and asked.id != stored:
            raise Stop("This novel is already being saved in another translation, and the two are never mixed. "
                       + (start_over or ("Move its folder out of the library" if exact is None else "Delete it from the library")
                          + " first to start over."), "novel_edition_fixed")
        if not any(e.id == stored for e in series.editions):
            raise Stop(f"The translation this novel was saved in is no longer on the site. There are: {listing}. "
                       "Nothing was changed.", "novel_edition_gone")
        return stored
    return (asked or next((e for e in series.editions if e.id == before), None) or best_edition(series.editions)).id


# --------------------------------------------------------------------------
# Pictures
# --------------------------------------------------------------------------

def _rgb(im: Any) -> Any:
    """Without transparency and colour profile: on white, in sRGB."""
    from PIL import Image, ImageCms

    icc = im.info.get("icc_profile")
    if im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info:
        im = im.convert("RGBA")
        im = Image.alpha_composite(Image.new("RGBA", im.size, "white"), im).convert("RGB")
    if icc:
        try:
            return ImageCms.profileToProfile(im, ImageCms.ImageCmsProfile(io.BytesIO(icc)), ImageCms.createProfile("sRGB"),
                                             outputMode="RGB")
        except (ImageCms.PyCMSError, OSError, ValueError):
            pass  # a broken or unfitting profile: the numbers as they are
    return im.convert("RGB")


def _book_picture(data: bytes) -> Tuple[bytes, str]:
    """(bytes, extension) every EPUB reader can show. JPEG, PNG and GIF stay as they
    are; the rest (atsu.moe sends AVIF) is converted once, at a quality where the
    loss is not visible. Without a decoder for it the original is kept. BadBody when
    it is damaged: there is no second copy to notice that later."""
    from PIL import Image, features

    for kind, magic in (("avif", data[4:12] in (b"ftypavif", b"ftypavis")),
                        ("webp", data[:4] == b"RIFF" and data[8:12] == b"WEBP")):
        if magic and not features.check(kind):
            return data, f".{kind}"
    try:
        for magic, ext in ((b"\xff\xd8\xff", ".jpg"), (b"\x89PNG", ".png"), (b"GIF8", ".gif")):
            if data.startswith(magic):
                with Image.open(io.BytesIO(data)) as im:
                    im.load()
                return data, ext
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            kind = (im.format or "").lower()
            alpha = im.mode in ("RGBA", "LA", "PA") and im.convert("RGBA").getextrema()[3][0] < 255
            buf = io.BytesIO()
            if alpha:
                im.convert("RGBA").save(buf, "PNG", optimize=True, icc_profile=im.info.get("icc_profile"))
                return buf.getvalue(), ".png"
            gray = im.mode in ("1", "L", "I;16")
            (im.convert("L") if gray else _rgb(im)).save(buf, "JPEG", quality=92, optimize=True)
            return buf.getvalue(), ".jpg"
    except Exception as e:  # Pillow raises whatever its plugins raise
        raise BadBody(f"a picture that cannot be read ({e})") from e


def _cover(url: Optional[str], net: Net) -> Optional[bytes]:
    from PIL import Image

    if not url:
        return None
    try:
        with Image.open(io.BytesIO(net.picture(url))) as im:
            im = _rgb(im)
            im.thumbnail((1600, 2400))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=90, optimize=True)
            return buf.getvalue()
    except Exception as e:
        print(f"[i] No cover: {e}", file=sys.stderr)
        return None


# --------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------

def list_json(series: Series, hid: str, site: str, edition: str, rows: List[dict], uids: List[str],
              units: Dict[str, plan.Unit], **more: Any) -> dict:
    """For the app's update check and its preview (aio_core/library/update_check.py).
    `chapters` stays empty: what compares chapter NUMBERS must find none here."""
    return {"hid": hid, "title": series.title, "url": series.url, "site": site, "site_label": label(site), "status": series.status,
            "authors": series.authors, "cover": series.cover, "genres": series.tags, "description": series.description, "kind": "novel", "form": series.form,
            "total": 0, "chapters": [], "units_total": len(rows),
            "units": [{"uid": u, "sid": r["sid"], "label": r["label"], "is": units[u].cls,
                       **({"volume": r["volume"]} if r["volume"] else {}), **({"why": units[u].why} if units[u].why else {}),
                       **({"ignored": True} if units[u].ignored else {}), **({"failed": True} if units[u].last and units[u].why != "again" else {}),
                       **({"nopic": True} if units[u].nopic else {}), **({"ask": True} if units[u].ask else {}), **({"met": units[u].met} if units[u].met else {}),
                       **({"parts": list(units[u].parts)} if units[u].parts else {})}
                      for u, r in zip(uids, rows)],
            "edition": edition, "editions": [{"id": e.id, "name": e.name, "count": e.count, "ai": e.ai, "first": e.first,
                                              "last": e.last, "locked": e.locked} for e in series.editions],
            "remarks": series.remarks, **more}


class Run:
    def __init__(self, host: Host, source: Optional[Source], args: Any, url: str) -> None:
        self.h, self.source, self.args, self.url = host, source, args, canonical(url)
        self.site = source.site if source else ""
        self.details: dict = {}                # run_meta.json "novel"
        self.net = Net(host.request, host.session)
        self.silent: Dict[str, int] = {}       # foreign picture host -> failures in a row
        self.facts: dict = {}                  # Source.facts of the list that was read
        self.notes: Dict[str, dict] = {}       # the store's, of this translation
        self.missed: Dict[str, str] = {}
        self.locked = self.empty = 0           # chosen chapters that are not to be had
        self.unasked = 0                       # left out behind a long row of those
        self.asked = 0                         # longer versions put aside for the user to decide
        self.idle = False                      # nothing to fetch, and _nothing has said why
        self.vanished = 0                      # chosen chapters the site does not list any more
        self.picture: Optional[bytes] = None   # the cover, until a book has it
        self.local = False
        # What a typed --chapters meant, [{uid, sid, label}]: kept in run_meta.json, so that a
        # resume takes the same chapters though the list has changed, or "-3" moved on.
        self.chosen: Optional[List[dict]] = None
        self._read_job()

    def _read_job(self) -> None:
        text = getattr(self.args, "novel_job", None)
        try:
            self.job: Optional[Job] = parse(text) if text else None
        except ValueError as e:
            raise Stop(str(e)) from e

    def go(self) -> None:
        if self.job and self.job.local:
            self.local, self.hid = True, self.job.hid
            self.site = self.hid.split("~")[1]
            return self._guarded(self._local)
        try:
            self.series = s = self.source.series(self.url, self.net)
        except (SourceError, *_ODD) as e:
            raise Stop(f"The novel's page could not be read: {e}") from e
        s.title = " ".join(xml_safe(s.title).split()) or "novel"
        self.hid = hid_for(self.site, s.id)
        if getattr(self.args, "list_chapters", False):
            return self._guarded(self._list, lock=False)
        print(f"{s.title} (hid={self.hid})")
        for r in s.remarks:
            print(f"[i] {r}")
        self._guarded(self._download)

    def _guarded(self, work: Callable[[], None], lock: bool = True) -> None:
        try:
            # Not at once: an update check holds it for a moment to see whether a run is on.
            with locks.run_lock(self.site, self.hid, timeout=2.0) if lock else contextlib.nullcontext():
                work()
        except locks.Locked as e:
            raise Stop(f"Nothing was changed: {e}.", "novel_busy") from e
        except Busy as e:
            raise Stop(f"{e}. Nothing is lost; run this again in a moment.", "novel_busy") from e
        except Newer as e:
            raise Stop("These books were made by a newer version of this program. Update it first. Nothing was changed.",
                       "novel_newer") from e
        except OSError as e:
            raise Stop(f"The books could not be read or written: {e}. Downloaded chapters are kept; run this again.") from e
        except identity.ListingShrank as e:
            raise Stop(f"Nothing was changed: {e}. That looks like a fault of the site.", "novel_list_shrank") from e

    def _units(self, edition: str) -> List[dict]:
        try:
            rows = self.source.units(self.series, edition, self.net)
            self.facts = self.source.facts(self.series, edition) or {}
        except (SourceError, *_ODD) as e:
            raise Stop(f"The chapter list could not be read: {e}") from e
        if not rows:
            raise Stop("The site lists no chapters of this translation.")
        for n, r in enumerate(rows, 1):
            for k in ("label", "volume"):
                r[k] = " ".join(xml_safe(r[k]).split())
            r["label"] = r["label"] or f"Chapter {n}"
        return rows

    def _store(self, folder: str, settings: dict) -> Store:
        self.codec = epub.Epub(settings.get("title") or self.series.title, language=getattr(self.args, "language", None) or "en",
                               series=f"{self.site}:{self.series.id}", source=self.series.url, sanitize=self.h.sanitize)
        return Store(folder, self.codec, ledger=lambda s: self._ledger(folder, s), hid=self.hid)

    def _tmp(self) -> str:
        return os.path.abspath(os.path.join(getattr(self.args, "temp_dir", None) or "", f"{NOVEL_TMP_PREFIX}{self.hid}"))

    def _where(self) -> dict:
        return dict(hid=self.hid, site=self.site, url=self.series.url, series_dir=getattr(self.args, "series_dir", None))

    def _stored(self, folder: Optional[str], state: Optional[State]) -> Tuple[dict, bool]:
        """(the series' settings, whether its index or books hold them). Both can be gone:
        a library copied without its hidden files, a first download whose index was
        damaged. Then the last run's tmp folder or the ledger still names the
        translation; without it the next run would mix another one into the book."""
        now = state.settings if state else {}
        if now.get("edition") is not None:
            return now, True
        d = _read_json(os.path.join(self._tmp(), "run_meta.json")).get("novel") or {}
        ledger = series_ledger.load_series_meta(folder) if folder else {}
        block = series_ledger.novel_block(ledger) or {}
        for edition, files, title in ((d.get("edition"), d.get("settings"), d.get("title")),
                                      (block.get("edition"), block.get("files"), ledger.get("title"))):
            if edition is not None:
                layout = {k: v for k, v in _layout_of(files or {}).items() if v is not None}
                return {**DEFAULT_SETTINGS, **now, **layout, "edition": edition, "site": self.site, "hid": self.hid,
                        **({"title": title} if title else {})}, False
        return now, False

    def _waiting(self, tmp: str, edition: Optional[str]) -> Pending:
        return Pending(tmp, f"{self.site}:{self.series.id}:{edition}")

    def _compare(self, rows: List[dict], state: Optional[State], had: Optional[str], edition: str, waiting: Dict[str, dict],
                 folder: Optional[str], look: bool = False) -> Tuple[identity.Synced, Dict[str, plan.Unit], Dict[str, dict]]:
        """The site's list against what is here: (list with our ids, what each chapter
        is, the known records). Changes `rows` (volume names). `look`: an update check,
        which asks for a text only when it would offer something, and writes nothing."""
        if edition != had and had is not None:
            state = None  # what is here is of another translation
        known = state.recs if state and edition == had else {}
        # Waiting chapters are known ones too: their place and their match with the
        # list are found anew, or an inserted chapter would break the order for good.
        known = {**waiting, **known, **{u: {**waiting[u], **known[u]} for u in waiting if u in known}}
        self.notes = notes = state.notes if state else {}
        of_list, parts = notes.get(_LIST) or {}, self.facts.get("parts") or {}
        ask = self.site, of_list.get("listed") or 0, bool(self.job and self.job.accept_list)
        live, mine = state.live if state else {}, self._waiting(self._tmp(), edition)

        def classes(synced: identity.Synced) -> Dict[str, plan.Unit]:
            return plan.classify(synced, known, state, waiting, parts)
        synced = identity.sync(known, rows, *ask) if look else None
        if synced is None or any(u.cls in (plan.NEW, plan.RECHECK, plan.WAITING) and not u.ignored for u in classes(synced).values()):
            own = {u: c.rec for u, c in live.items()}
            fit = {u for u, r in {**waiting, **own}.items() if r.get("trans") == "own" and r.get("placed")
                   and not r.get("edited") and not r.get("nopic")}  # its placeholders are words the site does not have
            fresh = look and 0 <= time.time() - (of_list.get("at") or 0) < _BELIEVED
            other = {tuple(p) for p in of_list.get("moved") or ()} if fresh else set()
            texts: Dict[str, Optional[list]] = {}

            def same(uid: str, row: dict) -> Optional[bool]:
                if (uid, row["sid"]) in other:
                    return False
                if not texts and not look:
                    print("  The site's list has changed. Comparing some of its chapters with yours.")
                if row["sid"] not in texts:
                    texts[row["sid"]] = self._peek(row)
                theirs, ours = texts[row["sid"]], self._held(folder, live.get(uid), mine, uid)
                return None if theirs is None or ours is None else identity.alike(ours, theirs)
            try:
                synced = identity.settle(known, rows, *ask, fit=fit, same=same, positional=bool(self.facts.get("positional")), named=parts)
            except identity.ListMoved as e:
                if not e.pairs:
                    raise Stop("The site's chapter list has changed, and none of the chapters that could show how was to be had. "
                               "Nothing was changed; try again later.") from e
                if folder and not look:
                    with locks.book_lock(folder):
                        self._store(folder, {}).note(_LIST, {"moved": e.pairs, "at": int(time.time())})
                raise Stop("The site has renumbered or replaced its chapters: their texts are not the ones your book has in those "
                           "places. Nothing was changed.", "novel_list_moved") from e
        _volumes(rows, synced, known)
        return synced, classes(synced), known

    def _peek(self, row: dict) -> Optional[list]:
        """A listed chapter's text, only to compare it; None when the site does not give it."""
        self.h.beat("chapter", row["label"])
        try:
            return self._page(row)[1]
        except (*_ONE, *_SHUT):
            return None
        except SourceError as e:
            raise Stop(f"The site's chapter list has changed, and the chapters to compare with yours could not be read: {e}") from e

    def _held(self, folder: Optional[str], copy: Any, pending: Pending, uid: str) -> Optional[list]:
        """The text we have of it, from a book or still waiting."""
        try:
            if copy is None:
                return pending.body(uid).blocks
            with locks.book_lock(folder):
                try:
                    return self.codec.blocks(copy)
                finally:
                    self.codec.close()  # an open book cannot be replaced on Windows
        except (Stale, OSError, ValueError, KeyError):
            return None

    def _list(self) -> None:
        """Reads only. What it says of a chapter is what _download would do with it."""
        s = self.series
        folder = self.h.find_folder(s.title, root=os.path.abspath(self.args.output_dir), **self._where())
        state: Optional[State] = None
        if folder:
            with locks.book_lock(folder, timeout=3.0):
                state = self._store(folder, {}).load(by_size=True)
        try:
            with locks.run_lock(self.site, self.hid):
                busy = False
        except locks.Locked:
            busy = True
        tmp, stored = self._tmp(), self._stored(folder, state)[0]
        had = stored.get("edition")
        waiting = self._waiting(tmp, had).left(tidy=False) if had is not None else {}
        fixed = "text" if state and any(r.get("hash") for r in state.recs.values()) else "waiting" if waiting else ""
        # Another translation than the saved one can be looked at, as if nothing were here.
        asked = self.job.edition if self.job else None
        look = asked is not None or bool(self.args.group)
        edition = choose_edition(s, had if fixed and not look else None, self.args.group, asked, before=had)
        if edition != had:
            waiting = self._waiting(tmp, edition).left(tidy=False)
        mine = state if state and edition == had else None
        rows = self._units(edition)
        synced, units, _known = self._compare(rows, state, had, edition, waiting, folder, look=True)
        print(json.dumps(list_json(
            s, self.hid, self.site, edition, rows, synced.order, units,
            # fixed: why the translation cannot be changed: "text", "waiting" (Job.discard), "".
            folder=folder, busy=busy, saved_edition=had if fixed else None, fixed=fixed,
            unfinished=bool(mine and mine.stages), held=len(mine.live) if mine else 0,
            unproven=_unproven(mine) if mine else 0, files=_layout_of(stored) if mine else None)))

    def _local(self) -> None:
        """Finish, or regroup: from tmp and the folder alone, so it also works when the
        site is gone. Nothing may be needed here that only the site can tell."""
        h, job, tmp = self.h, self.job, self._tmp()
        saved = _read_json(os.path.join(tmp, "run_meta.json"))
        d = self.details = saved.get("novel") or {}
        self.series = s = Series(
            id=sid_of(self.hid), title=d.get("title") or saved.get("title") or "", url=d.get("url") or self.url,
            form=d.get("form") or UNKNOWN, authors=d.get("authors") or [], description=d.get("description") or "",
            tags=d.get("tags") or [], status=d.get("status"), cover=d.get("cover"))
        root = os.path.abspath(self.args.output_dir)
        folder = h.find_folder(s.title or "novel", root=root, **self._where())
        state: Optional[State] = None
        if folder:
            with locks.book_lock(folder):
                state = self._store(folder, {}).load()
            ledger = series_ledger.load_series_meta(folder)
            s.title = s.title or state.settings.get("title") or ledger.get("title") or "novel"
            if not d:
                s.url, s.authors, s.tags = ledger.get("url") or s.url, ledger.get("authors") or [], ledger.get("genres") or []
                s.form = (series_ledger.novel_block(ledger) or {}).get("form") or s.form
                s.description = _written(state).get("description") or ""
        print(f"{s.title} (hid={self.hid})")
        h.emit("series", title=s.title, hid=self.hid, url=s.url, item_kind="novel")
        stored, sound = self._stored(folder, state)
        pending = self._waiting(tmp, stored.get("edition"))
        waiting = pending.left()
        told = self._answers(folder, state, pending, job.answers or {})
        waiting = pending.left() if told else waiting
        settings = None
        if job.layout or (not sound and stored):
            settings = {**{k: stored[k] for k in ("edition", "site", "hid", "title") if k in stored},
                        **(_for_form(job.layout, s.form) if job.layout else _layout_of(stored))}
            if folder and job.layout:
                print(f"  Files: {_describe({**stored, **settings})}")
        if not (folder or (waiting and settings)) or not (waiting or told or job.layout or (state and state.stages)):
            print("There is nothing to finish for this novel.")
            return h.emit("done", ok=True, aborted=False, output_dir=folder or root)
        if waiting:
            print(f"  {len(waiting)} downloaded chapters are put into the book.")
        folder = h.claim_folder(s.title, root=root, on_claim=lambda f: claim(f, settings, state), **self._where())
        try:
            with open(os.path.join(tmp, "cover.jpg"), "rb") as f:
                self.picture = f.read()
        except OSError:
            pass
        h.emit("phase", phase="building_final")
        res = self._settle(folder, pending, settings, None, told)
        whole = bool(saved.get("fetched")) or not os.path.exists(os.path.join(tmp, "run_params.json"))
        self._finish(folder, tmp, pending, res, whole=whole)
        self._forget(folder, pending, told)

    def _download(self) -> None:
        a, h, s = self.args, self.h, self.series
        tmp = self._tmp()
        if getattr(a, "restore_parameters", False):
            anew = "chapters" in getattr(a, "_user_set_dests", ())
            if not h.restore_params(os.path.join(tmp, "run_params.json")):
                raise Stop("There is nothing to resume for this novel. Start it as a normal download.")
            self._read_job()
            if not anew:
                self.chosen = _read_json(os.path.join(tmp, "run_meta.json")).get("chosen")
        job = self.job
        # Every run leaves its own selection for a resume, and before the app learns
        # the hid (the "series" event): stopped a moment later, it looks for this
        # folder, and an older run's settings there would be replayed as this one's.
        if os.path.exists(os.path.join(tmp, "run_params.json")):
            self._leave_params(tmp)
        h.emit("series", title=s.title, hid=self.hid, url=self.url, item_kind="novel")
        if not job and "format" in getattr(a, "_user_set_dests", ()) and a.format != "epub":
            print("[i] Novels are saved as EPUB; --format is for comics.")
        root = os.path.abspath(a.output_dir)
        where = self._where()
        folder = h.find_folder(s.title, root=root, **where)
        state: Optional[State] = None
        if folder:
            with locks.book_lock(folder):
                state = self._store(folder, {}).load()
        stored, sound = self._stored(folder, state)
        # A first run that saved nothing decided nothing for good.
        empty = not any(r.get("hash") for r in (state.recs if state else {}).values())
        had = stored.get("edition")
        waits = list(self._waiting(tmp, had).left()) if had is not None else []
        asked = job.edition if job else None
        if job and job.discard and empty and waits and asked not in (None, had):
            choose_edition(s, None, [], asked)  # it exists: else nothing is dropped
            for uid in waits:
                self._waiting(tmp, had).drop(uid)
            print(f"  {len(waits)} chapters that were waiting in another translation were dropped.")
            waits = []
        edition = choose_edition(s, None if empty and not waits else had, [] if job else a.group, asked, before=had,
                                 start_over=f"{len(waits)} chapters of it are downloaded but in no book yet, in '{tmp}'. "
                                 "Delete that folder to start over." if empty else "")
        rows = self._units(edition)
        pending = self._waiting(tmp, edition)
        waiting = pending.left()
        synced, units, _known = self._compare(rows, state, had, edition, waiting, folder)
        if synced.moved:
            print(f"[i] The site now lists {synced.moved} known chapters in another place. They stay where they are in the book.")

        settings = None
        fresh = had is None or empty or getattr(a, "regroup", False)
        if fresh or not sound or (job and job.layout):
            if not job and fresh:
                layout = layout_from(a, s.form, h.parse_size)
            elif job and (job.layout or had is None):
                layout = _for_form(job.layout or job.default_layout or {"group": "book", "split": None, "keep": False}, s.form)
            else:  # an earlier run's choice: no text yet, or its index is lost
                layout = _layout_of(stored)
            settings = {**layout, "edition": edition, "site": self.site, "hid": self.hid, "title": stored.get("title") or s.title}
            print(f"  Files: {_describe({**stored, **settings})}")
        elif not job and ("split" in getattr(a, "_user_set_dests", ()) or getattr(a, "komikku", False)) and any(
                stored[k] != v for k, v in layout_from(a, s.form, h.parse_size).items()):
            print(f"[i] This novel keeps its file layout ({_describe(stored)}). Add --regroup to change it.")

        if waiting:
            h.emit("phase", phase="resuming")
            print(f"  {len(waiting)} chapters from an earlier run are waiting and will be used.")
        live = state.live if state else {}
        typed = (a.chapters or "all").strip().lower() != "all" and (not job or job.places)
        # The app sends --chapters beside a job only for a pasted link started at once,
        # before anyone knew that it is a novel.
        picks = job.units if job and job.units is not None else self.chosen if typed else None
        named = typed or picks is not None
        if picks is not None or not typed:
            # By our id when it is known: the site's may name another chapter since the choice.
            # The name last, when the site has given the chapter a new id and nobody else its name.
            there = {r["sid"]: u for u, r in zip(synced.order, rows)}
            ours, called = set(synced.order), {}
            for u, r in zip(synced.order, rows):
                name = tuple(choose.tokens(r["label"]))
                called[name] = None if name in called or not name else u
            chosen = [p["uid"] if p["uid"] in ours else there.get(p["sid"]) or called.get(tuple(choose.tokens(p.get("label") or "")))
                      for p in picks or ()]
            picked = set(chosen)
            wanted = [u for u in synced.order if not named or u in picked]
            self.vanished = chosen.count(None)
            if self.vanished:
                print(f"[i] {self.vanished} chosen chapters are no longer on the site.")
            if self.vanished and not wanted and not waiting:
                raise Stop("None of the chosen chapters is on the site any more. Nothing was changed.", "novel_selection_gone")
        else:
            try:
                at, lacking = choose.choose(a.chapters, rows)
            except choose.Unclear as e:
                raise Stop(f"--chapters: {e}\nNothing was downloaded.", "novel_selection_unclear") from e
            wanted = [synced.order[i] for i in at]
            real = [x for x in map(choose.number, rows) if x is not None]
            has = f"the site has {'volumes' if rows[0]['volume'] else 'chapters'} {min(real):g} to {max(real):g}" if real else f"the list has {len(rows)} chapters"
            if not wanted and live and re.search(r"\d\s*-\s*$", a.chapters):
                print(f"Nothing from there on yet: {has}.")
            elif not wanted:
                raise Stop(f"--chapters {a.chapters}: {has}. Nothing was changed.")
            elif lacking:
                print(f"[i] Not on the site: {', '.join(lacking)}. For the rest: {has}.")
            self.chosen = [{"uid": synced.order[i], "sid": rows[i]["sid"], "label": rows[i]["label"]} for i in at]
        row_of = dict(zip(synced.order, rows))
        todo = plan.todo(units, wanted, named)
        self.locked = sum(units[u].cls == plan.LOCKED and not units[u].ignored for u in set(wanted) - set(todo))
        redo = {u for u in todo if units[u].cls == plan.RECHECK}
        if named:  # try its lost pictures again
            again = [u for u in wanted if units[u].nopic and not units[u].ignored]
            redo |= set(again)
            todo += again
        told = {}
        if getattr(a, "replace_longer", False):
            told = self._answers(folder, state, pending, {
                u: "replace" for u in wanted if units[u].ask and not units[u].ignored and u not in todo})
            waiting = pending.left() if told else waiting
        lost = [u for u in todo if units[u].why == "lost"]
        if lost:
            print(f"[i] {len(lost)} chapters were saved before but their file is gone; they are downloaded again.")
        if not todo and not waiting and not told and (settings is None or not folder):
            self.idle = True
            print(self._nothing([units[u] for u in wanted if not units[u].ignored]))
            if not folder:
                self._tell()
                return h.emit("done", ok=True, aborted=False, output_dir=root)
            # Still settles the folder: a book edited, renamed or left half done.
            self._fetch_cover(tmp, state)
            return self._finish(folder, tmp, pending, self._settle(folder, pending, None, synced, {}))
        print(f"  Selected {len(todo)} of {len(rows)} chapters"
              + (f": {row_of[todo[0]]['label']} ... {row_of[todo[-1]]['label']}." if todo else "."))
        h.emit("chapters_selected", total=len(todo))

        self.folder = folder = h.claim_folder(s.title, root=root, on_claim=lambda f: claim(f, settings, state, had != edition), **where)
        self.details = {"title": s.title, "url": s.url, "form": s.form, "authors": s.authors, "description": s.description,
                        "tags": s.tags, "status": s.status, "cover": s.cover, "edition": edition, "settings": settings or stored}
        self._leave_params(tmp)
        self._fetch_cover(tmp, state)

        states = {**told, **self._fetch(todo, row_of, synced, units, waiting, pending, redo, state)}
        self._leave_meta(tmp, fetched=True)
        h.emit("phase", phase="building_final")
        res = self._settle(folder, pending, settings, synced, states)
        self._finish(folder, tmp, pending, res)
        self._forget(folder, pending, told)
        # A doubtful chapter that could not be had again still has its text, and a locked one
        # is no failure (it is not among the missed).
        if todo and len(self.missed) == len(todo) and any(u not in live for u in todo):
            raise Stop(f"None of the {len(todo)} chapters could be downloaded. First reason: {next(iter(self.missed.values()))}")

    @staticmethod
    def _nothing(asked: List[plan.Unit]) -> str:
        """Why there is nothing to fetch among the chapters asked for."""
        locked, empty = (sum(u.cls == c for u in asked) for c in (plan.LOCKED, plan.EMPTY))
        if not locked:
            return f"{_NOTHING}the site has no text for what was asked for." if empty and empty == len(asked) else NOTHING_NEW
        if locked + empty == len(asked):
            return f"{_NOTHING}all {locked} that are left are locked on the site."
        return f"{_NOTHING}{locked} are locked on the site, and everything else asked for is already in the book."

    def _tell(self, **counts: int) -> None:
        """The app's summary of the run (aio_core/progress.py); still_missed is for the log."""
        self.h.emit("novel_result", **{"saved": 0, "waiting": 0, **counts}, missed=len(self.missed), vanished=self.vanished,
                    locked=self.locked, empty=self.empty, unasked=self.unasked, asks=self.asked)

    def _leave_params(self, tmp: str) -> None:
        """What aio_core/resumable.py reads, and --restore-parameters replays."""
        os.makedirs(tmp, exist_ok=True)
        self._leave_meta(tmp)
        self.h.save_params(os.path.join(tmp, "run_params.json"), os.path.abspath(self.args.output_dir))

    def _leave_meta(self, tmp: str, fetched: bool = False) -> None:
        path = os.path.join(tmp, "run_meta.json")
        # At the very start of a run the details are not known yet: keep the last run's.
        details = self.details or _read_json(path).get("novel")
        atomic_io.write_json(path, {
            "url": self.url, "format": "epub", "title": self.series.title, "hid": self.hid, "kind": "novel",
            **({"novel": details} if details else {}), **({"chosen": self.chosen} if self.chosen else {}),
            **({"fetched": True} if fetched else {})}, indent=4)

    def _fetch_cover(self, tmp: str, state: Optional[State]) -> None:
        """Once per series, and before any chapter: a local run may have to make the
        first book, and no request may be made while the books are locked."""
        if state and any(b.written.get("cover") for b in state.files.values()):
            return
        path = os.path.join(tmp, "cover.jpg")
        try:
            with open(path, "rb") as f:
                self.picture = f.read()
            return
        except OSError:
            self.picture = _cover(self.series.cover, self.net)
        if self.picture and os.path.isdir(tmp):
            atomic_io.write_bytes(path, self.picture)

    def _fetch(self, todo: List[str], row_of: Dict[str, dict], synced: identity.Synced, units: Dict[str, plan.Unit],
               waiting: Dict[str, dict], pending: Pending, redo: set, state: Optional[State]) -> Dict[str, dict]:
        states: Dict[str, dict] = {}
        bad, shut = 0.0, 0
        parts = self.facts.get("parts") or {}
        sizes: List[Tuple[str, int]] = []  # (label, words) of the chapters fetched here
        for n, uid in enumerate(todo, 1):
            row = row_of[uid]
            self.h.beat("chapter", row["label"])
            self.h.emit("chapter_start", chapter=n, label=row["label"], resumed=uid in waiting)
            if uid in waiting:
                continue
            held = state.live.get(uid) if state and uid in redo else None
            grown = units[uid].why == "grown"
            if grown:  # an earlier run got it and was stopped before it could ask
                had = self._choice(self.folder, pending).one(uid)
                if had and had[0].get("parts") == parts.get(row["sid"]):
                    states[uid] = self._ask(uid, row, *had, held, pending)
                    continue
            try:
                body, flags, nopic, page = self._chapter(row)
            except _SHUT as e:
                print(f"  [i] {row['label']}: {'locked on the site' if isinstance(e, Locked) else 'the site has no text for it'}")
                wait = {"met": int(time.time()), "times": ((self.notes.get(uid) or {}).get("times") or 0) + 1}
                if uid in redo:  # what is held stays, and rests like a lock
                    states[uid] = {"recheck": "failed", **wait}
                elif isinstance(e, Locked):
                    states[uid], self.locked = {"state": "locked", **wait}, self.locked + 1
                else:
                    states[uid], self.empty = {**_FORGET, "state": "empty", "label": row["label"]}, self.empty + 1
                shut += 1
                if shut >= _SHUT_ROW and n < len(todo):
                    self.unasked = sum(rest not in waiting for rest in todo[n:])
                    print(f"[i] {shut} chapters in a row are locked or empty, so this run stops asking. What it has is saved.")
                    break
                continue
            except SourceError as e:
                # Never "gone": the site has just listed it.
                # One that has a text keeps it, and is asked for last from now on.
                states[uid] = {"recheck": "failed"} if uid in redo else {**_FORGET, "state": "missing"}
                self.missed[uid] = str(e)
                print(f"  [!] {row['label']}: {e}", file=sys.stderr)
                bad += 0.2 if isinstance(e, _ONE) else 1
                if bad >= _GIVE_UP - 0.01:
                    print("[!] Too many chapters in a row failed, so this run stops asking. What it has is saved.", file=sys.stderr)
                    for rest in todo[n:]:
                        if rest not in waiting:
                            self.missed[rest] = "not asked for: the site stopped answering"
                    break
                continue
            bad, shut = 0.0, 0
            for f in flags:
                print(f"  [i] {row['label']}: {f}")
            got = page.received
            short = bool(page.stated) and got < page.stated * 0.98 and page.stated - got > 5
            if units[uid].nopic and held and (short or nopic >= held.rec["nopic"]):
                print(f"  [i] {row['label']}: the site does not have it any better. Yours stays.")
                continue
            if grown:
                ours = self._held(self.folder, held, pending, uid)
                if ours is not None and words(body.blocks) <= words(ours):
                    print(f"  [i] {row['label']}: the site lists more parts of it, but not more text. Yours stays.")
                    states[uid] = {**_FORGET, "recheck": "", "parts": parts.get(row["sid"])}
                    continue
            if not row["volume"]:
                sizes.append((row["label"], words(body.blocks)))
            hash_ = epub.seal(body)
            rec = {**synced.records[uid], "uid": uid, "trans": "own", "placed": True,
                   "size": sum(len(b[2].encode("utf-8")) for b in body.blocks if b[0] != "img") + sum(map(len, body.assets.values()))}
            if nopic:
                rec["nopic"] = nopic
            # What the site had then, not only what came of it: a row it counts and leaves
            # empty must not make the volume look grown. One that the source knows to be
            # incomplete does look so, and is fetched once more: then its note has the number.
            if page.parts:
                rec["parts"] = page.parts if page.lacking else max(page.parts, parts.get(row["sid"]) or 0)
            if short:
                rec["short"] = [got, page.stated]
            if grown:
                states[uid] = self._ask(uid, row, rec, hash_, body, held, pending)
                continue
            if uid in redo:
                rec["redo"] = True  # novels/pending.py ops
            pending.save(rec, hash_, body)
            states[uid] = {**_FORGET, "state": "have", **({"recheck": ""} if uid in redo else {})}
            print(f"  [{n}/{len(todo)}] {row['label']}")
            self.h.emit("chapter_saved", chapter=n, label=row["label"], format="text")
        for i, (what, n) in enumerate(sizes):
            near = [m for _l, m in sizes[max(0, i - 10):i] + sizes[i + 1:i + 11]]
            usual = statistics.median(near) if len(near) >= 5 else 0
            if n < 300 and n < usual / 4:
                print(f"  [i] {what} has only {n} words; the chapters around it have about {usual:,.0f}.")
        return states

    # -- longer versions: the user decides --
    def _choice(self, folder: str, pending: Pending) -> Pending:
        return Pending(os.path.join(folder, CHOICE), pending.series)

    def _ask(self, uid: str, row: dict, rec: dict, hash_: str, body: Body, held: Any, pending: Pending) -> dict:
        """A longer version of a volume in the book never replaces it by itself (user decision
        2026-12-19). It is put aside, and the returned note holds the question: what each of
        the two has. The app finds it in the ledger (_ledger `asks`; aio_core/library/
        questions.py) and answers with Job.answers. `parts` in the note keeps the volume from
        being offered again until the site has still more, whether or not it is answered.
        With --replace-longer the user has answered beforehand."""
        theirs = _has(body.blocks)
        ours = self._held(self.folder, held, pending, uid)
        there = (self.facts.get("parts") or {}).get(row["sid"]) or rec.get("parts")
        what = f"{theirs['words']:,} words" + (f", yours {words(ours):,}" if ours is not None else "")
        if getattr(self.args, "replace_longer", False):
            pending.save({**rec, "redo": True}, hash_, body)
            self._choice(self.folder, pending).drop(uid)  # an older one, put aside before
            print(f"  [i] {row['label']}: replaced by the site's longer version ({what}).")
            return {**_FORGET, "state": "have", "recheck": "", "ask": None, "parts": there}
        self._choice(self.folder, pending).save(rec, hash_, body)
        self.asked += 1
        print(f"  [i] {row['label']}: the site has a longer version ({what}). It is put aside and yours stays; "
              + ("the app asks which one to keep." if self.job else "run this again with --replace-longer to take it."))
        return {**_FORGET, "recheck": "", "parts": there,
                "ask": {"ours": _has(ours) if ours is not None else None, "theirs": theirs}}

    def _answers(self, folder: Optional[str], state: Optional[State], pending: Pending, answers: Dict[str, str]) -> Dict[str, dict]:
        """Carries out what the user said, as far as the books are not touched yet: a chosen
        version now waits like any other chapter. Returns the notes that close the questions.
        A question that is closed already is passed over, so an answer given twice does nothing."""
        out: Dict[str, dict] = {}
        for uid, answer in answers.items() if folder and state else ():
            copy = state.live.get(uid)
            if copy is None or not (state.notes.get(uid) or {}).get("ask"):
                continue
            name, out[uid] = copy.rec["info"]["label"], {"ask": None}
            if answer == "keep":
                mine, new = pending.one(uid), self._choice(folder, pending).one(uid)
                if mine and new and mine[1] == new[1]:  # a "replace" that was stopped halfway
                    pending.drop(uid)
                print(f"  {name}: yours stays.")
            elif copy.rec.get("edited"):
                print(f"[i] {name}: you have edited yours since, so it stays.")
            else:
                new = self._choice(folder, pending).one(uid)
                if new:
                    pending.save({**new[0], "redo": True}, *new[1:])
                    print(f"  {name}: replaced by the longer version.")
                else:
                    out[uid]["parts"] = None
                    print(f"[!] {name}: the longer version is not there any more. Yours stays, and the next check offers it again.")
        return out

    def _forget(self, folder: str, pending: Pending, told: Dict[str, dict]) -> None:
        """Last: until the question is closed in the index, this is the only copy."""
        if told:
            choice = self._choice(folder, pending)
            for uid in told:
                choice.drop(uid)
            choice.tidy()

    def _page(self, row: dict) -> Tuple[Page, list, list, List[str]]:
        """(the site's answer, its text cleaned, the lines taken out, remarks for the user)."""
        if clean.is_junk_title(row["label"]):
            raise Empty("the site saved an error page instead of this chapter")
        for attempt in (0, 1):
            try:
                try:
                    page = self.source.text(self.series, row, self.net)
                    page = page if isinstance(page, Page) else Page(page)
                    page.blocks = canon(page.blocks)
                except _ODD as e:
                    raise BadBody(f"its answer could not be read ({type(e).__name__}: {e})") from e
                _whole(page, row)
                break
            except BadBody:
                if attempt:
                    raise
                time.sleep(2)
        if page.parts is not None:
            return page, page.blocks, list(page.removed), list(page.remarks)
        blocks, removed, flags = clean.clean(page.blocks, row["label"], rules=self.source.rules, volume=bool(row["volume"]))
        if not blocks:  # an illustrations row that lost its pictures, with another site's mark in it
            raise Empty("nothing of it is the chapter's")
        return page, blocks, [*page.removed, *removed], [*flags, *page.remarks]

    def _chapter(self, row: dict) -> Tuple[Body, List[str], int, Page]:
        """(text, remarks for the user, pictures the site does not have any more, its answer)."""
        page, blocks, removed, flags = self._page(row)
        assets: Dict[str, bytes] = {}
        names: Dict[str, str] = {}  # address -> file name, "" = not to be had
        for b in blocks:
            if b[0] == "img":
                if b[1] not in names:
                    self.h.beat("picture", b[1])
                    data, ext = self._picture(b[1])
                    names[b[1]] = f"{len(names) + 1:03d}{ext}" if data else ""
                    if data:
                        assets[names[b[1]]] = data
                if names[b[1]]:
                    b[1] = names[b[1]]
                else:  # the text is worth more than its picture; the gap stays visible
                    b[:] = ["p", "note", " ".join(filter(None, ("[Picture not available]", b[3] or b[2]))), []]
        nopic = sum(not n for n in names.values())
        if nopic:
            flags.append(f"{nopic} of its pictures could not be had from the site. "
                         + ("Check for updates on the novel's page in the Library to try again" if self.job else "Name this chapter with --chapters to try again"))
        if not assets and words(blocks) < 5:
            flags.append(f"it has only {words(blocks)} words")
        return Body(blocks, assets, removed), flags, nopic, page

    def _picture(self, url: str) -> Tuple[Optional[bytes], str]:
        """None for one that is gone or damaged, and for any that another host than the
        site's own does not give. The site itself not answering is an error: placeholders
        must not fill a book for that."""
        host, home = (urlsplit(u).hostname or "" for u in (url, self.series.url))
        home = home.removeprefix("www.")
        foreign = host != home and not host.endswith(f".{home}")
        if self.silent.get(host, 0) >= 3:  # a dead host costs minutes of waiting per picture
            return None, ""
        for attempt in (0, 1):
            try:
                data = self.net.picture(url)
                self.silent.pop(host, None)
                return _book_picture(data)
            except Gone:
                break
            except BadBody:
                if not attempt:
                    time.sleep(2)
            except SourceError:
                if not foreign:
                    raise
                self.silent[host] = self.silent.get(host, 0) + 1
                break
        return None, ""

    def _settle(self, folder: str, pending: Pending, settings: Optional[dict], synced: Optional[identity.Synced],
                states: Dict[str, dict]) -> Any:
        """`synced` None: a local run, which has learned nothing about the list."""
        s = self.series
        store = self._store(folder, settings or {})
        with locks.book_lock(folder):
            now = store.load()
            self.codec.title = (settings or now.settings).get("title") or s.title
            # `late_cover`: for the rare book that needs it when no file here has it any more.
            had = next((b.written.get("cover") for b in now.files.values() if b.written.get("cover")), None)
            self.codec.late_cover = lambda: self.picture or (None if self.local else _cover(s.cover, self.net))
            # A new book gets only what is given here, so a local run hands on what the books say.
            meta = _written(now) if self.local else {}
            if self.details or not self.local:
                meta.update({k: epub._text(v) for k, v in {"title": s.title, "authors": s.authors, "description": s.description,
                                                           "tags": s.tags, "publisher": ""}.items()})
            meta.pop("cover", None)
            if not had and self.picture:
                had = self.codec.add_cover(self.picture)
            if had:
                meta["cover"] = had
            self._room(folder, now, pending)
            self.h.beat("building", folder)
            return store.converge(pending.ops(), meta=meta, settings=settings, records=synced.records if synced else None,
                                  notes=self._notes(now, synced, states) if synced else states)

    @staticmethod
    def _notes(now: State, synced: identity.Synced, states: Dict[str, dict]) -> Dict[str, dict]:
        """What this run learned about each chapter (novels/store.py notes)."""
        notes: Dict[str, dict] = {_LIST: {"listed": len(synced.order), "moved": None, "at": None}}
        for uid in synced.gone:
            if uid in now.recs:
                notes[uid] = {"state": "gone"}
        for uid in synced.order:
            note = now.notes.get(uid) or {}
            was = note.get("state")
            if uid in synced.locked and uid not in now.live:
                notes[uid] = {"state": "locked", **_FORGET}  # once the list calls it open, it is
            elif was == "gone" or (was == "locked" and not note.get("met")):
                notes[uid] = {"state": "have" if uid in now.live else "open"}
        return {**notes, **states}

    @staticmethod
    def _room(folder: str, now: State, pending: Pending) -> None:
        """A changed book is written whole beside the old one."""
        need = sum((stamp or (0,))[0] for stamp in now.stamps.values()) + pending.size() + (32 << 20)
        free = shutil.disk_usage(folder).free
        if free < need:
            raise Stop(f"Not enough space to write the book: {need >> 20} MB needed, {free >> 20} MB free. "
                       "The downloaded chapters are kept; free some space and run this again.")

    def _finish(self, folder: str, tmp: str, pending: Pending, res: Any, whole: bool = True) -> None:
        """`whole` False: the download this tmp folder belongs to has chapters left to
        fetch, so its selection must stay for a resume."""
        h = self.h
        waited = pending.left()
        short = [(waited[u]["info"]["label"], *waited[u]["short"]) for u in res.done if waited.get(u, {}).get("short")]
        for uid in (*res.done, *res.refused):
            pending.drop(uid)
        for f in res.written:
            print(f"EPUB saved \u2192 {f}")
            h.emit("file_saved", format="epub", path=os.path.join(folder, *f.split("/")))
        for f in res.kept:
            print(f"[i] An older file with text of its own was moved to '{f}'.")
        for f in res.extras:
            print(f"[i] '{f}' is a second copy of one of this novel's books. It was left alone.")
        for f in res.foreign:
            print(f"[i] '{f}' was rebuilt by another program and nothing of it could be recognised. It was left alone.")
        for f in res.others:
            print(f"[i] '{f}' belongs to another novel or another translation. It was left alone.")
        if res.written:
            self._reader_files(folder)
        h.warn_duplicates(folder, hid=self.hid, site=self.site, url=self.series.url)
        if self.missed:
            print(f"[!] {len(self.missed)} chapters could not be downloaded. The next run tries them again.")
            h.emit("still_missed", count=len(self.missed), log_path=None)
        if self.locked and not self.idle:
            print(f"[i] {self.locked} chapters are locked on the site.")
        if self.empty:
            print(f"[i] {self.empty} chapters have no text on the site. They are not asked for again unless you name them.")
        if self.asked:
            print(f"[i] {self.asked} longer versions wait for your decision. Your books are unchanged until then.")
        if self.unasked:
            print(f"[i] {self.unasked} chapters behind these were not asked for. The next run goes on there.")
        self._tell(saved=len(res.done), waiting=len(res.waiting))
        if res.held:
            names = ", ".join(f"'{f}'" for f in res.held)
            print(f"[!] Downloaded, but {names} is open in another program. Close it and "
                  + ("choose Finish" if self.job else "run this again to finish") + "; nothing will be downloaded twice.")
            h.emit("pending_finish", files=res.held)
            h.emit("done", ok=True, aborted=False, output_dir=folder, temp_dir=tmp)
            return
        if whole and pending.empty() and not getattr(self.args, "no_cleanup", False):
            h.rm_tree(tmp)
        print("\nDone.")
        # Last in the log, where the user looks for it.
        if short:
            print(f"\n[!] Parts of {len(short)} saved chapters may be missing: the site sent fewer words than it states.")
            for what, got, stated in short:
                print(f"  {what}: {100 - 100 * got / stated:.0f}% missing ({got:,} of {stated:,} words)")
        h.emit("done", ok=True, aborted=False, output_dir=folder)

    def _reader_files(self, folder: str) -> None:
        """One book per chapter is the layout for Mihon-style readers: Tsundoku takes
        the series' details from ComicInfo.xml, else from the first .json it finds,
        which would be our ledger. Written once; the user may edit them."""
        state = Store(folder, self.codec).load()
        if state.settings["group"] != "chapter" or not state.files:
            return
        s, path = self.series, os.path.join(folder, "ComicInfo.xml")
        if not os.path.exists(path):
            tags = {"Series": s.title, "Writer": ", ".join(s.authors), "Summary": s.description, "Genre": ", ".join(s.tags),
                    "Web": s.url}
            atomic_io.write_text(path, '<?xml version="1.0" encoding="utf-8"?>\n<ComicInfo>' + "".join(
                f"<{k}>{escape(epub._text(v), quote=False)}</{k}>" for k, v in tags.items() if v) + "</ComicInfo>\n")
        path = os.path.join(folder, "cover.jpg")
        data = None if os.path.exists(path) else self.codec.cover_of(next(iter(state.files)))
        if data:
            atomic_io.write_bytes(path, data)

    def _ledger(self, folder: str, state: State) -> None:
        s = self.series
        block = {
            "schema": 1, "units": len(state.live),
            "unproven": _unproven(state),
            # listed: every chapter the site had at the last run. missing: wanted, but
            # the download failed or the file holding it is gone.
            "listed": sum(1 for r in state.recs.values() if not r.get("retired")),
            "missing": len({*state.missing(), *(u for u, n in state.notes.items() if n.get("state") == "missing")} - set(state.live)),
            "locked": sum(1 for u, n in state.notes.items() if n.get("state") == "locked" and u not in state.live),
            "empty": sum(1 for u, n in state.notes.items() if n.get("state") == "empty" and u not in state.live),
            # Open questions about longer versions (_ask), for the app's prompt.
            "asks": [{"uid": u, "label": state.recs[u]["info"]["label"], **n["ask"]} for u, n in state.notes.items()
                     if n.get("ask") and u in state.live and not state.live[u].rec.get("edited")],
            "edition": state.settings.get("edition"), "files": _layout_of(state.settings), "form": s.form,
            "language": getattr(self.args, "language", None) or "en", "format": "epub",
        }
        ours = next((e for e in s.editions if e.id == block["edition"]), None)
        if ours:
            block.update(edition_name=ours.name, ai=ours.ai)

        def merged(old: dict) -> dict:
            was = series_ledger.novel_block(old) or {}
            keep = {k: was[k] for k in ("edition_name", "ai") if not ours and k in was and was.get("edition") == block["edition"]}
            # A regroup knows no more than the ledger does, so it leaves the rest as it is.
            return series_ledger.merge_novel_run(old, shared={} if self.local and not self.details else shared, block={**block, **keep})
        shared = {"url": s.url, "hid": self.hid, "title": s.title, "site": self.site, "status": s.status,
                  "authors": s.authors, "cover": s.cover, "genres": s.tags}
        try:
            series_ledger.update_series_meta(folder, merged)
        except Exception as e:  # a cache of the books (novels/store.py); the next run writes it again
            print(f"[i] The library entry could not be updated: {e}", file=sys.stderr)


def _whole(page: Page, row: dict) -> None:
    """Raises for what is not this chapter, or has lost a tenth of it. A smaller
    loss is saved and named at the end of the log (_finish): some sites count otherwise."""
    if page.ident and page.ident != row["sid"]:
        raise BadBody("the site answered with another chapter")
    if not page.blocks:
        raise BadBody("the site's page for it is empty")
    got = page.received
    if page.stated and got < page.stated * 0.9 and page.stated - got > 5:
        raise BadBody(f"it arrived cut short ({got:,} of {page.stated:,} words)")
    if words(page.blocks) < 80:
        text = " ".join(b[2] for b in page.blocks if b[0] != "img")
        if _SIGN_IN.search(text):
            raise Locked("the site asks to sign in for it")
        found = _ERROR_PAGE.search(text)
        if found:  # with a word count that fits, this is what the site has saved as the chapter
            raise (Empty if page.stated else BadBody)(f"the site sent a message instead of the chapter (\"{found[0]}\")")


def _has(blocks: list) -> dict:
    """What a reader would miss of it, for the question which of two versions to keep.
    `italics`: paragraphs with any emphasis. A picture that was lost is a note by now."""
    return {"words": words(blocks), "pictures": sum(b[0] == "img" for b in blocks),
            "italics": sum(b[0] != "img" and bool(b[3]) for b in blocks),
            "breaks": sum(b[0] == "p" and b[1] == "break" for b in blocks)}


def _unproven(state: State) -> int:
    return sum(1 for c in state.live.values() if not c.rec.get("placed"))


def _layout_of(settings: dict) -> dict:
    return {k: settings.get(k) for k in ("group", "split", "keep")}


def _for_form(layout: dict, form: str) -> dict:
    """A light novel's units are volumes, and each is a book whatever was chosen."""
    return {"group": "volume", "split": None, "keep": False} if form == LIGHT else dict(layout)


def _written(state: State) -> dict:
    """The app's own metadata in the newest book."""
    books = [b for b in state.files.values() if not b.converted and b.written]
    return dict(max(books, key=lambda b: b.gen).written) if books else {}


def _read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _describe(s: dict) -> str:
    group = {"book": "one growing book", "chapter": "one book per chapter", "volume": "one book per volume",
             "split": "split books"}[s.get("group") or "book"]
    if s.get("split"):
        how, n = s["split"]
        group += f" of {n} chapters" if how == "ch" else f" of about {n / 1048576:.1f} MB"
    return group + (", plus one file per chapter" if s.get("keep") else "")


def _volumes(rows: List[dict], synced: identity.Synced, known: Dict[str, dict]) -> None:
    """A volume's name is the name of its book, so it is given once: a known unit keeps
    the one it has, and two rows called "Volume 3" must not become one book, also when
    the site no longer lists the first. Changes `rows` and `synced.records`."""
    taken = {(r.get("info") or {}).get("volume") for r in known.values()}
    for uid, row in zip(synced.order, rows):
        info = synced.records[uid]["info"]
        had = (known.get(uid, {}).get("info") or {}).get("volume")
        if row["volume"] and not had:
            had, n = row["volume"], 1
            while had in taken:
                n += 1
                had = f"{row['volume']} ({n})"
            taken.add(had)
        row["volume"] = info["volume"] = had or ""


def claim(folder: str, settings: Optional[dict], state: Optional[State] = None, anew: bool = False) -> None:
    """Marks the folder as this novel's before anything is in it. Without it, a comic
    of the same title would take the still empty folder. `anew`: a first run left its
    mark but no text, and this one is of another translation. `state`: what the folder
    held. Books need no mark, and an index made up here would overrule what they say of
    their own layout (novels/store.py _load)."""
    path = os.path.join(folder, INDEX)
    if settings and not (state and state.live) and (anew or not os.path.exists(path)):
        atomic_io.write_json(path, {"schema": SCHEMA, "gen": 1, "settings": {**DEFAULT_SETTINGS, **settings, "rev": 1},
                                    "units": {}, "dead": {}, "notes": {}, "files": {}})


def main(host: Host, source: Optional[Source], args: Any, url: str) -> None:
    """`source` None: a local job, which needs no site."""
    Run(host, source, args, url).go()
