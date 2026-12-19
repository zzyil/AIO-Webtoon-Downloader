"""Library writes the renderer asks for (were main.js handlers until P3 S3):
cross-outs (set-chapters-ignored; a novel's go to its own index), save-meta (save-series-meta), delete
(delete-series) and merge (merge-series-folders → merge.py).

Every write runs on the library service's ONE writer thread, in call order.
Ledger writes go through series_ledger.update_series_meta, which takes the
per-ledger thread lock and the OS lock every aio-dl.py run takes, re-reads
the ledger under them and writes atomically, so a cross-out can no longer
erase what a download wrote a moment earlier (main.js wrote the whole file
from its own read). The file's bytes are now Python's json (aio-dl.py's own
format: 2-space indent, ASCII escapes); Device Sync skips dot-files when it
hashes, so the rewrite causes no re-sync (plan D-P3-3).

Delete and merge take a folder LEASE from the downloads actor before
touching anything (queue.py acquire_lease): the same step refuses when a live
download targets the folder, and while the lease is held a download for it
waits instead of starting. The lease is released in a finally.

Read by: aio_core/library/service.py. Depends on: series_ledger.py (repo
root), root.py, ledger_view.py, merge.py, and a `downloads` object with
acquire_lease/release_lease (aio_core/downloads.py).
"""

from __future__ import annotations

import contextlib
import os
import shutil
import stat as _stat
from typing import Any, Callable, Optional

import series_ledger

from .. import jsval
from .ledger_view import CHAPTER, NOVEL, VOLUME, apply_ignored
from .merge import merge_series_folders
from .root import inside
from .scan import _kind

SERIES_META_FILE = ".aio_series.json"
HID_MARKERS = (".series_hid", ".mangafire_hid")


def _ledger_url(folder: str) -> Any:
    # Lenient: a corrupt ledger only means "no URL to match runs against".
    return series_ledger.load_series_meta(folder).get("url")


def read_hid_marker(folder: str) -> Optional[str]:
    """main.js readHidMarker: the first non-blank `.series_hid` / `.mangafire_hid`."""
    for marker in HID_MARKERS:
        p = jsval.path_join(folder, marker)
        if not os.path.exists(p):
            continue
        try:
            with open(p, "rb") as f:
                value = jsval.trim(f.read().decode("utf-8", "replace"))
        except OSError:
            continue
        if value:
            return value
    return None


def _rmtree(path: str) -> list:
    """shutil.rmtree that clears read-only bits (Windows refuses to delete a
    read-only file; Node's rmSync force did not care). Returns the errors."""
    errors: list = []

    def onexc(func, p, exc):
        try:
            os.chmod(p, _stat.S_IWRITE)
            func(p)
        except OSError as e:
            errors.append(f"{p}: {e.strerror or e}")

    shutil.rmtree(path, onexc=onexc)
    return errors


class LibraryWrites:
    def __init__(self, root: Callable[[], str], downloads: Any, notify: Callable[[str, Any], None],
                 collate: Optional[Callable[[list], list]] = None):
        self._root = root
        self._downloads = downloads
        self._notify = notify
        self._collate = collate

    def _in_library(self, folder: Any) -> Optional[str]:
        """The error for a folder that is not a series folder of the library, or None."""
        if not isinstance(folder, str) or not folder.strip():
            return "no folder given"
        if not jsval.is_absolute(folder, os.name == "nt"):
            return f"not an absolute path: {folder}"
        root = self._root()
        if not inside(root, folder):
            return f"not inside the library folder ({root}): {folder}"
        return None

    # ── cross-outs ──
    def set_ignored(self, p: dict) -> dict:
        folder, kind = p.get("folderPath"), p.get("kind") or CHAPTER
        refused = self._in_library(folder)
        if refused:
            return {"ok": False, "error": refused}
        if kind == NOVEL:
            return self._set_ignored_novel(folder, p.get("chapters"), jsval.truthy(p.get("ignored")))
        if kind not in (CHAPTER, VOLUME):
            return {"ok": False, "error": "bad_kind"}
        out: dict = {}

        def mutate(meta: dict) -> dict:
            nxt, lst = apply_ignored(meta, kind, p.get("chapters"), p.get("ignored"))
            out["list"] = lst
            return nxt

        try:
            series_ledger.update_series_meta(folder, mutate, strict=True)
        except series_ledger.LedgerError as e:
            return {"ok": False, "error": e.code}
        self._notify("library.changed", {"reason": "cross-out"})
        res = {"ok": True, "kind": kind, "ignoredItems": out["list"]}
        if kind == CHAPTER:
            res["chaptersIgnored"] = out["list"]
        return res

    def _set_ignored_novel(self, folder: str, uids: Any, on: bool) -> dict:
        """By the engine's chapter ids, in the novel's own index: its numbers repeat."""
        from novels.locks import Locked, book_lock  # noqa: PLC0415 - only novels need the package
        from novels.store import IndexUnusable, Store  # noqa: PLC0415
        uids = [u for u in (uids if isinstance(uids, list) else [uids]) if isinstance(u, str) and u]
        try:
            with book_lock(folder, timeout=3.0):
                Store(folder, None).set_ignored(uids, on)
        except Locked:
            return {"ok": False, "error": "This novel is being written right now. Try again in a moment."}
        except IndexUnusable:
            return {"ok": False, "error": "The chapter list of this folder is missing or cannot be read. "
                                          "Download the novel once more; its books are kept."}
        except OSError as e:
            return {"ok": False, "error": f"The chapter list could not be saved: {e.strerror or e}"}
        self._notify("library.changed", {"reason": "cross-out"})
        return {"ok": True, "kind": NOVEL, "ignoredItems": uids}

    # ── save-meta (adopt a folder: manual URL) ──
    def save_meta(self, p: dict) -> dict:
        folder, data = p.get("folderPath"), p.get("metaData")
        refused = self._in_library(folder)
        if refused:
            return {"ok": False, "error": refused}
        if not os.path.isdir(folder):
            return {"ok": False, "error": f"no such folder: {folder}"}
        data = data if isinstance(data, dict) else {}
        marker = read_hid_marker(folder)

        def mutate(existing: dict) -> dict:
            hid = jsval.or_(jsval.or_(existing.get("hid"), data.get("hid")), None)
            if jsval.falsy(hid):
                hid = marker
            hid = jsval.or_(jsval.or_(jsval.or_(hid, data.get("hid")), existing.get("hid")), None)
            return {**existing, **data, "hid": hid}

        path = jsval.path_join(folder, SERIES_META_FILE)
        try:
            # Missing → created (the adopt case). A CORRUPT ledger is refused now:
            # main.js replaced it with {url, title, hid}, losing its chapter lists.
            if os.path.exists(path):
                merged = series_ledger.update_series_meta(folder, mutate, strict=True)
            else:
                merged = series_ledger.update_series_meta(folder, mutate)
        except series_ledger.LedgerError as e:
            return {"ok": False, "error": f"the existing {SERIES_META_FILE} cannot be read ({e.code})"}
        self._notify("library.changed", {"reason": "series-meta"})
        return {"ok": True, "meta": merged}

    # ── merge ──
    def merge(self, p: dict) -> dict:
        """merge.py merge_series_folders with the busy check as a LEASE: the
        same downloads-actor step that finds no live run on these folders
        leases them, so no download can start into them until the merge is
        done (a dry run releases at once: it only needed the check)."""
        opts = p.get("opts") if isinstance(p.get("opts"), dict) else {}
        held: list = []

        def busy(folders: list, metas: list) -> Optional[str]:
            lease = self._downloads.acquire_lease(folders, [jsval.get(m, "url") for m in metas], "merging")
            if not lease.get("ok"):
                return lease.get("title") or "another library operation"
            held.append(lease["lease"])
            return None

        dry = opts.get("dryRun") is not False
        try:
            r = merge_series_folders(opts.get("targetFolder"), opts.get("sourceFolders"),
                                     dry_run=dry, library_root=self._root(), busy=busy, collate=self._collate)
        except Exception as e:  # noqa: BLE001 - main.js's wrapper answered this shape, the dialog shows it
            # A real merge can fail after some files moved (a locked file): the
            # library changed either way, so Device Sync re-plans.
            if not dry:
                self._notify("library.changed", {"reason": "merge"})
            return {"ok": False, "error": "merge_failed", "message": str(e) or type(e).__name__}
        finally:
            for lid in held:
                self._downloads.release_lease(lid)
        if r.get("ok") and r.get("dryRun") is False:
            self._notify("library.changed", {"reason": "merge"})
        return r

    # ── delete ──
    def delete(self, p: dict) -> dict:
        # Order matters for the message only: a junction resolves outside the
        # library, so the link and root checks come before containment.
        folder = p.get("folderPath")
        if not isinstance(folder, str) or not jsval.is_absolute(folder, os.name == "nt"):
            return {"ok": False, "error": self._in_library(folder)}
        if os.path.normcase(os.path.realpath(folder)) == os.path.normcase(os.path.realpath(self._root())):
            return {"ok": False, "error": "refusing to delete the library folder itself"}
        if os.path.lexists(folder):
            kind = _kind_of(folder)
            if kind != "dir":
                return {"ok": False, "error": f"not a plain folder ({kind}): {folder}"}
        refused = self._in_library(folder)
        if refused:
            return {"ok": False, "error": refused}
        if not os.path.lexists(folder):
            return {"ok": True}  # already gone (main.js answered ok too)
        lease = self._downloads.acquire_lease([folder], [_ledger_url(folder)], "deleting")
        if not lease.get("ok"):
            return {"ok": False, "error": _busy_text(lease)}
        try:
            with _novel_lock(folder):
                errors = _rmtree(folder)
        except _NovelRunning:
            return {"ok": False, "error": "this novel is being downloaded; stop it first"}
        finally:
            self._downloads.release_lease(lease["lease"])
        self._notify("library.changed", {"reason": "delete"})
        if errors:
            return {"ok": False, "error": f"{len(errors)} item(s) could not be deleted; first: {errors[0]}"}
        return {"ok": True}


class _NovelRunning(Exception):
    pass


@contextlib.contextmanager
def _novel_lock(folder: str) -> Any:
    """Held while a novel's folder is deleted. The lease knows a download by its folder
    or link, and a novel started from another link of the same series has neither yet."""
    # The ledger comes with the first book; until then the folder has only its marker.
    hid = jsval.string(series_ledger.load_series_meta(folder).get("hid") or read_hid_marker(folder) or "")
    if not hid.startswith("novel~"):
        yield
        return
    from novels.locks import Locked, run_lock  # noqa: PLC0415 - only novels need the package
    lock = run_lock(hid.split("~")[1], hid)
    try:
        lock.__enter__()
    except Locked as e:
        raise _NovelRunning from e
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def _kind_of(path: str) -> str:
    """'dir' | 'file' | 'link' | 'other' for one path, typed like scan._kind
    (any reparse point is a link: deleting through a junction would delete
    the junction's target folder's contents)."""
    parent, name = os.path.split(path.rstrip("\\/"))
    try:
        with os.scandir(parent or ".") as it:
            for e in it:
                if os.path.normcase(e.name) == os.path.normcase(name):
                    return _kind(e)
    except OSError:
        pass
    return "other"


def _busy_text(lease: dict) -> str:
    if lease.get("error") == "download_running":
        return f"a download is writing to this series ({lease.get('title') or 'running'}); stop it first"
    return f"this folder is busy ({lease.get('title') or 'another library operation'})"
