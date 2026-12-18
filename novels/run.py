"""One novel run: --list-chapters, or download and bring the books up to date.

Entered from aio-dl.py main() (grep _run_novel there) when a handler that has a
`novel_source` says the link is a novel. `Host` carries what this package may not
import from aio-dl.py. Nothing of the comic run's resume block is shared: that one
wipes its tmp folder on a changed setting, and ours can hold the only copy of text.

Order of a run: read the site -> find the series' folder -> compare -> claim the
folder -> fetch each chapter into tmp -> put everything waiting there into the
books -> clean up. Locks: run, then book, then the ledger's.

What decides the file layout: the series' own stored settings. Flags count only
when a series is new, or with --regroup: the app sends today's defaults with every
update, and those must not merge a split series or scatter a single book.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import sys
import time
import zlib
from dataclasses import dataclass
from html import escape
from typing import Any, Callable, Dict, List, Optional, Tuple

import atomic_io
import series_ledger
from item_kinds import NOVEL_TMP_PREFIX
from novels import clean, epub, identity, locks
from novels.pending import Pending
from novels.sources import LIGHT, BadBody, Gone, Net, Series, Source, SourceError
from novels.store import DEFAULT_SETTINGS, INDEX, SCHEMA, Busy, State, Store
from novels.text import Body, canon, words, xml_safe

# Starts every novel's hid. "~" turns up in no site's slug, so a novel can never be
# taken for a comic of that name (aio-dl.py _series_identity_matches, grep is_novel_hid).
HID = "novel~"
NOTHING_NEW = "No chapters selected: everything asked for is already in the book."
# Chapters failing in a row: the site is down, not the chapter. An answer that says
# something about the one chapter (BadBody, Gone) counts a fifth of that: a site that
# changed its addresses must not be asked for 3,000 of them.
_GIVE_UP = 5
# Store notes are by uid; this one is about the list itself: {"listed": rows}.
_LIST = "*"
_ODD = (ValueError, TypeError, KeyError, IndexError, AttributeError)  # an answer of a shape the source does not expect


@dataclass
class Host:
    """The parts of aio-dl.py a run uses."""
    request: Callable[[str], Any]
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

def pick(spec: str, n: int) -> List[int]:
    """--chapters as positions in the site's list (0-based). A novel's numbers repeat
    across books and some rows have none, so a row is named by its place."""
    spec = (spec or "all").strip().lower()
    if spec in ("", "all"):
        return list(range(n))
    if re.fullmatch(r"-\d+", spec):
        return list(range(n))[int(spec):] if int(spec) else []
    out = set()
    for part in filter(None, (p.strip() for p in spec.split(","))):
        m = re.fullmatch(r"(\d+)(?:\.0)?(?:\s*(-)\s*(\d+)?(?:\.0)?)?", part)
        if not m:
            raise Stop(f"--chapters '{part}': use places in the chapter list, such as 1-10,15 or 20-")
        a = int(m[1])
        b = int(m[3]) if m[3] else n if m[2] else a
        out.update(range(max(a, 1) - 1, min(b, n)))
    return sorted(out)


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


def choose_edition(series: Series, stored: Optional[str], wanted: List[str]) -> str:
    """`stored` None: the series has none yet ("" is a real id). `wanted`: --group,
    which aio-dl.py has split at its commas."""
    if not series.editions:
        raise Stop(f"{series.title} has no chapters on this site.")
    listing = "; ".join(f"{e.name} ({e.count}, id {e.id})" for e in series.editions)

    def same(name: str) -> str:
        return re.sub(r"\s*,\s*", ",", name.strip()).casefold()
    asked = next((e for w in [",".join(wanted or []), *(wanted or [])] for e in series.editions
                  if w and (w == e.id or same(w) == same(e.name))), None)
    if wanted and asked is None:
        raise Stop(f"No translation named {', '.join(wanted)} here. There are: {listing}")
    if stored is not None:
        if asked and asked.id != stored:
            raise Stop("This novel is already being saved in another translation, and the two are never mixed. "
                       "Move its folder out of the library first to start over.")
        if not any(e.id == stored for e in series.editions):
            raise Stop(f"The translation this novel was saved in is no longer on the site. There are: {listing}. "
                       "Nothing was changed.")
        return stored
    return (asked or max(series.editions, key=lambda e: e.count)).id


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

def list_json(series: Series, hid: str, site: str, edition: str, rows: List[dict]) -> dict:
    """`chapters` stays empty: today's checker compares chapter NUMBERS (P1b reads
    `units`). The unit ids are the site's; the engine is given no folder here."""
    return {"hid": hid, "title": series.title, "url": series.url, "site": site, "status": series.status,
            "authors": series.authors, "cover": series.cover, "genres": series.tags, "kind": "novel", "form": series.form,
            "total": 0, "chapters": [], "units_total": len(rows),
            "units": [{"id": r["sid"], "label": r["label"], "state": r["state"]} for r in rows],
            "edition": edition, "editions": [{"id": e.id, "name": e.name, "count": e.count} for e in series.editions]}


class Run:
    def __init__(self, host: Host, source: Source, args: Any, url: str) -> None:
        self.h, self.source, self.args, self.url = host, source, args, url
        self.site = source.site
        self.net = Net(host.request)
        self.missed: Dict[str, str] = {}

    def go(self) -> None:
        try:
            self.series = s = self.source.series(self.url, self.net)
        except (SourceError, *_ODD) as e:
            raise Stop(f"The novel's page could not be read: {e}") from e
        s.title = " ".join(xml_safe(s.title).split()) or "novel"
        self.hid = hid_for(self.site, s.id)
        if getattr(self.args, "list_chapters", False):
            edition = choose_edition(s, None, self.args.group)
            rows = self._units(edition)
            print(json.dumps(list_json(s, self.hid, self.site, edition, rows)))
            return
        print(f"{s.title} (hid={self.hid})")
        try:
            with locks.run_lock(self.site, self.hid):
                self._download()
        except locks.Locked as e:
            raise Stop(f"Nothing was changed: {e}.", "novel_busy") from e
        except Busy as e:
            raise Stop(f"{e}. Nothing is lost; run this again in a moment.", "novel_busy") from e
        except OSError as e:
            raise Stop(f"The books could not be read or written: {e}. Downloaded chapters are kept; run this again.") from e
        except identity.ListingShrank as e:
            raise Stop(f"Nothing was changed: {e}. That looks like a fault of the site.") from e

    def _units(self, edition: str) -> List[dict]:
        try:
            rows = self.source.units(self.series, edition, self.net)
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

    def _download(self) -> None:
        a, h, s = self.args, self.h, self.series
        tmp = os.path.abspath(os.path.join(getattr(a, "temp_dir", None) or "", f"{NOVEL_TMP_PREFIX}{self.hid}"))
        if getattr(a, "restore_parameters", False) and not h.restore_params(os.path.join(tmp, "run_params.json")):
            raise Stop("There is nothing to resume for this novel. Start it as a normal download.")
        # Every run leaves its own selection for a resume, and before the app learns
        # the hid (the "series" event): stopped a moment later, it looks for this
        # folder, and an older run's settings there would be replayed as this one's.
        if os.path.exists(os.path.join(tmp, "run_params.json")):
            self._leave_params(tmp)
        h.emit("series", title=s.title, hid=self.hid, url=self.url, item_kind="novel")
        if "format" in getattr(a, "_user_set_dests", ()) and a.format != "epub":
            print("[i] Novels are saved as EPUB; --format is for comics.")
        root = os.path.abspath(a.output_dir)
        where = dict(hid=self.hid, site=self.site, url=s.url, series_dir=getattr(a, "series_dir", None))
        folder = h.find_folder(s.title, root=root, **where)
        state: Optional[State] = None
        if folder:
            with locks.book_lock(folder):
                state = self._store(folder, {}).load()
        known = state.recs if state else {}
        stored = state.settings if state else {}
        notes = state.notes if state else {}
        # A first run that saved nothing decided nothing.
        empty = not any(r.get("hash") for r in known.values())
        had = stored.get("edition")
        waits = had is not None and bool(Pending(tmp, f"{self.site}:{s.id}:{had}").left())
        edition = choose_edition(s, None if empty and not waits else had, a.group)
        if edition != had:
            known = {}
        rows = self._units(edition)
        pending = Pending(tmp, f"{self.site}:{s.id}:{edition}")
        waiting = pending.left()
        # Waiting chapters are known ones too: their place and their match with the
        # list are found anew, or an inserted chapter would break the order for good.
        known = {**waiting, **known, **{u: {**waiting[u], **known[u]} for u in waiting if u in known}}
        synced = identity.sync(known, rows, self.site, (notes.get(_LIST) or {}).get("listed") or 0)
        _volumes(rows, synced, known)
        if synced.moved:
            print(f"[i] The site now lists {synced.moved} known chapters in another place. They stay where they are in the book.")

        settings = None
        if had is None or empty or getattr(a, "regroup", False):
            settings = {**layout_from(a, s.form, h.parse_size), "edition": edition, "site": self.site, "hid": self.hid,
                        "title": stored.get("title") or s.title}
            print(f"  Files: {_describe({**stored, **settings})}")
        elif ("split" in getattr(a, "_user_set_dests", ()) or getattr(a, "komikku", False)) and any(
                stored[k] != v for k, v in layout_from(a, s.form, h.parse_size).items()):
            print(f"[i] This novel keeps its file layout ({_describe(stored)}). Add --regroup to change it.")

        if waiting:
            h.emit("phase", phase="resuming")
            print(f"  {len(waiting)} chapters from an earlier run are waiting and will be used.")
        live = state.live if state else {}
        wanted = [synced.order[i] for i in pick(a.chapters, len(rows))]
        if not wanted:
            if live and re.search(r"\d\s*-\s*$", a.chapters or ""):
                print(f"The list has {len(rows)} chapters, nothing from there on yet.")
            else:
                raise Stop(f"--chapters {a.chapters}: the list has {len(rows)} chapters. Nothing was changed.")
        row_of = dict(zip(synced.order, rows))

        def open_(u: str) -> bool:
            return row_of[u]["state"] != "locked" and not (notes.get(u) or {}).get("ignored")
        todo = [u for u in wanted if u not in live and open_(u) and not known.get(u, {}).get("retired")]
        # Asked for last, so that a few dead ones cannot use up _GIVE_UP on every run.
        todo.sort(key=lambda u: (notes.get(u) or {}).get("state") == "missing")
        redo = set()
        if (a.chapters or "all").strip().lower() != "all":  # named: try its lost pictures again
            redo = {u for u in wanted if u in live and live[u].rec.get("nopic") and not live[u].rec.get("edited") and open_(u)}
            todo += [u for u in wanted if u in redo]
        lost = [u for u in (state.missing() if state else ()) if u in todo]
        if lost:
            print(f"[i] {len(lost)} chapters were saved before but their file is gone; they are downloaded again.")
        if not todo and not waiting and (settings is None or not folder):
            print(NOTHING_NEW)
            left = sum(u not in live and row_of[u]["state"] == "locked" for u in wanted)
            if left:
                print(f"[i] {left} chapters are locked on the site.")
            if not folder:
                return h.emit("done", ok=True, aborted=False, output_dir=root)
            # Still settles the folder: a book edited, renamed or left half done.
            return self._finish(folder, tmp, pending, self._settle(folder, pending, None, synced, {}))
        print(f"  Selected {len(todo)} of {len(rows)} chapters"
              + (f": {row_of[todo[0]]['label']} ... {row_of[todo[-1]]['label']}." if todo else "."))
        h.emit("chapters_selected", total=len(todo))

        folder = h.claim_folder(s.title, root=root, on_claim=lambda f: claim(f, settings, had != edition), **where)
        self._leave_params(tmp)

        states = self._fetch(todo, row_of, synced, waiting, pending, redo)
        h.emit("phase", phase="building_final")
        res = self._settle(folder, pending, settings, synced, states)
        self._finish(folder, tmp, pending, res)
        if todo and len(self.missed) == len(todo):
            raise Stop(f"None of the {len(todo)} chapters could be downloaded. First reason: {next(iter(self.missed.values()))}")

    def _leave_params(self, tmp: str) -> None:
        """What aio_core/resumable.py reads, and --restore-parameters replays."""
        os.makedirs(tmp, exist_ok=True)
        atomic_io.write_json(os.path.join(tmp, "run_meta.json"), {
            "url": self.url, "format": "epub", "title": self.series.title, "hid": self.hid, "kind": "novel"}, indent=4)
        self.h.save_params(os.path.join(tmp, "run_params.json"), os.path.abspath(self.args.output_dir))

    def _fetch(self, todo: List[str], row_of: Dict[str, dict], synced: identity.Synced, waiting: Dict[str, dict],
               pending: Pending, redo: set) -> Dict[str, dict]:
        states: Dict[str, dict] = {}
        bad = 0.0
        for n, uid in enumerate(todo, 1):
            row = row_of[uid]
            self.h.beat("chapter", row["label"])
            self.h.emit("chapter_start", chapter=n, label=row["label"], resumed=uid in waiting)
            if uid in waiting:
                continue
            try:
                body, flags, nopic = self._chapter(row)
            except SourceError as e:
                # Never "gone": the site has just listed it.
                if uid not in redo:
                    states[uid] = {"state": "missing"}
                self.missed[uid] = str(e)
                print(f"  [!] {row['label']}: {e}", file=sys.stderr)
                bad += 0.2 if isinstance(e, (BadBody, Gone)) else 1
                if bad >= _GIVE_UP - 0.01:
                    print("[!] Too many chapters in a row failed, so this run stops asking. What it has is saved.", file=sys.stderr)
                    for rest in todo[n:]:
                        if rest not in waiting:
                            self.missed[rest] = "not asked for: the site stopped answering"
                    break
                continue
            bad = 0.0
            for f in flags:
                print(f"  [i] {row['label']}: {f}")
            hash_ = epub.seal(body)
            rec = {**synced.records[uid], "uid": uid, "trans": "own", "placed": True,
                   "size": sum(len(b[2].encode("utf-8")) for b in body.blocks if b[0] != "img") + sum(map(len, body.assets.values()))}
            if nopic:
                rec["nopic"] = nopic
            if uid in redo:
                rec["redo"] = True  # novels/pending.py ops
            pending.save(rec, hash_, body)
            states[uid] = {"state": "have"}
            print(f"  [{n}/{len(todo)}] {row['label']}")
            self.h.emit("chapter_saved", chapter=n, label=row["label"], format="text")
        return states

    def _chapter(self, row: dict) -> Tuple[Body, List[str], int]:
        """(text, remarks for the user, pictures the site does not have any more)."""
        if clean.is_junk_title(row["label"]):
            raise BadBody("the site saved an error page instead of this chapter")
        for attempt in (0, 1):
            try:
                try:
                    blocks = canon(self.source.text(self.series, row, self.net))
                except _ODD as e:
                    raise BadBody(f"its answer could not be read ({type(e).__name__}: {e})") from e
                if not blocks:
                    raise BadBody("the site's page for it is empty")
                break
            except BadBody:
                if attempt:
                    raise
                time.sleep(2)
        blocks, removed, flags = clean.clean(blocks, row["label"], site=self.site, volume=bool(row["volume"]))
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
        if not blocks:
            raise BadBody("nothing of it was text")
        nopic = sum(not n for n in names.values())
        if nopic:
            flags.append(f"{nopic} of its pictures could not be had from the site. Name this chapter with --chapters to try again")
        if not assets and words(blocks) < 5:
            flags.append(f"it has only {words(blocks)} words")
        return Body(blocks, assets, removed), flags, nopic

    def _picture(self, url: str) -> Tuple[Optional[bytes], str]:
        """None for one that is gone or damaged on the site itself. A site that does
        not answer is an error: placeholders must not fill a book for that."""
        for attempt in (0, 1):
            try:
                return _book_picture(self.net.picture(url))
            except Gone:
                break
            except BadBody:
                if not attempt:
                    time.sleep(2)
        return None, ""

    def _settle(self, folder: Optional[str], pending: Pending, settings: Optional[dict], synced: identity.Synced,
                states: Dict[str, dict]) -> Any:
        s = self.series
        store = self._store(folder, settings or {})
        with locks.book_lock(folder):
            now = store.load()
            self.codec.title = (settings or now.settings).get("title") or s.title
            # The cover is fetched once per series; `late_cover` is for the rare book
            # that needs it again when no file here has it any more.
            had = next((b.written.get("cover") for b in now.files.values() if b.written.get("cover")), None)
            self.codec.late_cover = lambda: _cover(s.cover, self.net)
            meta = {k: epub._text(v) for k, v in {"title": s.title, "authors": s.authors, "description": s.description,
                                                  "tags": s.tags, "publisher": ""}.items()}
            if not had:
                picture = _cover(s.cover, self.net)
                had = self.codec.add_cover(picture) if picture else None
            if had:
                meta["cover"] = had
            self._room(folder, now, pending)
            self.h.beat("building", folder)
            notes = self._notes(now, synced, states)
            return store.converge(pending.ops(), meta=meta, settings=settings, records=synced.records, notes=notes)

    @staticmethod
    def _notes(now: State, synced: identity.Synced, states: Dict[str, dict]) -> Dict[str, dict]:
        """What this run learned about each chapter (novels/store.py notes)."""
        notes: Dict[str, dict] = {_LIST: {"listed": len(synced.order)}}
        for uid in synced.gone:
            if uid in now.recs:
                notes[uid] = {"state": "gone"}
        for uid in synced.order:
            was = (now.notes.get(uid) or {}).get("state")
            if uid in synced.locked and uid not in now.live:
                notes[uid] = {"state": "locked"}
            elif was in ("gone", "locked"):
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

    def _finish(self, folder: str, tmp: str, pending: Pending, res: Any) -> None:
        h = self.h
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
        if res.held:
            names = ", ".join(f"'{f}'" for f in res.held)
            print(f"[!] Downloaded, but {names} is open in another program. Close it and run this again to finish; "
                  "nothing will be downloaded twice.")
            h.emit("pending_finish", files=res.held)
            h.emit("done", ok=True, aborted=False, output_dir=folder, temp_dir=tmp)
            return
        if pending.empty() and not getattr(self.args, "no_cleanup", False):
            h.rm_tree(tmp)
        print("\nDone.")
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
            "unproven": sum(1 for c in state.live.values() if not c.rec.get("placed")),
            # listed: every chapter the site had at the last run. missing: wanted, but
            # the download failed or the file holding it is gone.
            "listed": sum(1 for r in state.recs.values() if not r.get("retired")),
            "missing": len({*state.missing(), *(u for u, n in state.notes.items() if n.get("state") == "missing")} - set(state.live)),
            "edition": state.settings.get("edition"), "group": state.settings["group"], "form": s.form,
            "language": getattr(self.args, "language", None) or "en", "format": "epub",
            "index": list(Store(folder, self.codec).disk.stamp(os.path.join(folder, INDEX)) or ()),
        }
        shared = {"url": s.url, "hid": self.hid, "title": s.title, "site": self.site, "status": s.status,
                  "authors": s.authors, "cover": s.cover, "genres": s.tags}
        try:
            series_ledger.update_series_meta(folder, lambda old: series_ledger.merge_novel_run(old, shared=shared, block=block))
        except Exception as e:  # a cache of the books (novels/store.py); the next run writes it again
            print(f"[i] The library entry could not be updated: {e}", file=sys.stderr)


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


def claim(folder: str, settings: Optional[dict], anew: bool = False) -> None:
    """Marks the folder as this novel's before anything is in it. Without it, a comic
    of the same title would take the still empty folder. `anew`: a first run left its
    mark but no text, and this one is of another translation."""
    path = os.path.join(folder, INDEX)
    if settings and (anew or not os.path.exists(path)):
        atomic_io.write_json(path, {"schema": SCHEMA, "gen": 1, "settings": {**DEFAULT_SETTINGS, **settings, "rev": 1},
                                    "units": {}, "dead": {}, "notes": {}, "files": {}})


def main(host: Host, source: Source, args: Any, url: str) -> None:
    Run(host, source, args, url).go()
