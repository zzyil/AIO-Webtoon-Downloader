"""The library's core methods (was main.js's scan-library handler).

`core.library.scan` answers the renderer's scanLibrary with the entries the
old library.js gave (aio_core/library/scan.py), sweeps orphan covers BEFORE the reply (as
main.js did, so a cover download that follows never races the deletes), then
queues the missing covers (covers.py) and tells main the library was read
(`library.changed {reason:"scan"}`: Device Sync re-plans, as before).

Writes (cross-outs, save-meta, delete, merge: writes.py) run one at a time,
in call order, on a single writer thread.

One library thread runs every scan. A scan is never shared once it has
started: a call that arrives while one runs is answered by the NEXT scan, so
a refresh asked for after a delete never receives a listing that began before
the delete (plan D-P3-10). All calls waiting for that next scan share it.

The handler returns a Future (rpc.Peer replies when it resolves) and the
cover batch is queued only after set_result has sent the reply, so the scan
reply leaves the core before any of its cover events. The renderer still
keeps early covers (useDownloader.js, grep pendingThumbsRef): main may
forward an event before the invoke reply reaches the page.

Read by: aio_core/service.py. Depends on: scan.py, covers.py, root.py, and
the host's `host.collate` / `host.pdfThumb`.
"""

from __future__ import annotations

import sys
import threading
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Optional

from .. import jsval
from .covers import CoverWorker, cleanup_orphan_covers
from .questions import open_questions
from .root import library_root
from .scan import scan_library
from .writes import LibraryWrites

COLLATE_TIMEOUT_S = 20


class Library:
    def __init__(self, data_dir: str, notify: Callable[[str, Any], None],
                 request: Callable[[str, Any], Future], working_dir: Callable[[], str], downloads: Any = None,
                 prepare_images: Callable[[], None] = lambda: None):
        self._notify = notify
        self._request = request
        self._working_dir = working_dir
        self.thumb_cache_dir = jsval.path_join(data_dir, "thumb-cache")
        self.covers = CoverWorker(self.thumb_cache_dir, notify, request, prepare_images=prepare_images)
        self._lock = threading.Lock()
        self._running = False
        self._next: list[Future] = []
        self.writes = LibraryWrites(self.root, downloads, notify, self._collate)
        self._writer = ThreadPoolExecutor(1, thread_name_prefix="aio-core-library-write")
        # Set by CoreService: called (on the writer thread) after a cross-out was written.
        self.on_ignored: Optional[Callable[[dict, dict], None]] = None

    def methods(self) -> dict[str, Callable[[dict], Any]]:
        w = self.writes
        return {
            "core.library.scan": self._scan_call,
            "core.library.questions": lambda p: open_questions(self.root()),
            "core.library.setIgnored": lambda p: self._writer.submit(self._set_ignored, p),
            "core.library.saveMeta": lambda p: self._writer.submit(w.save_meta, p),
            "core.library.delete": lambda p: self._writer.submit(w.delete, p),
            "core.library.merge": lambda p: self._writer.submit(w.merge, p),
        }

    def _set_ignored(self, p: dict) -> dict:
        res = self.writes.set_ignored(p)
        if res.get("ok") and self.on_ignored is not None:
            self.on_ignored(p, res)  # aio_core/updates.py patches the sweep's row
        return res

    def root(self) -> str:
        return library_root(self._working_dir())

    def stop(self) -> None:
        self.covers.stop()
        self._writer.shutdown(wait=True)  # a write in progress finishes; queued ones too

    # ── scans ──
    def _scan_call(self, p: dict) -> Future:
        fut: Future = Future()
        with self._lock:
            self._next.append(fut)
            if self._running:
                return fut
            self._running = True
        threading.Thread(target=self._scan_loop, name="aio-core-library", daemon=True).start()
        return fut

    def _scan_loop(self) -> None:
        while True:
            with self._lock:
                waiters, self._next = self._next, []
                if not waiters:
                    self._running = False
                    return
            try:
                entries = self.scan()
            except Exception as e:  # noqa: BLE001 - every waiter gets the failure
                print(f"[library] scan failed:\n{traceback.format_exc()}", file=sys.stderr, flush=True)
                for w in waiters:
                    w.set_exception(e)
                continue
            try:
                removed = cleanup_orphan_covers(entries, self.thumb_cache_dir)
                if removed:
                    print(f"[library] cleaned up {removed} orphan cover file(s)", file=sys.stderr, flush=True)
            except Exception as e:  # noqa: BLE001 - main.js only warned
                print(f"[library] orphan-cover cleanup failed: {e}", file=sys.stderr, flush=True)
            for w in waiters:
                w.set_result(entries)  # the reply is written here, before any cover event
            self.covers.submit(entries)
            self._notify("library.changed", {"reason": "scan"})

    def scan(self) -> list:
        """One scan, no side effects (the update sweep reads it this way, S4)."""
        return scan_library(self.root(), self.thumb_cache_dir, self._collate)

    def collate(self, groups: list) -> list:
        """Dense ranks from the host's collator (the update sweep's grouping uses it too)."""
        return self._collate(groups)

    def _collate(self, groups: list) -> list:
        # The host's collator decides order; without it the scan fails rather
        # than guess (an order flip could change a series' primary folder).
        return self._request("host.collate", {"groups": groups}).result(COLLATE_TIMEOUT_S)
