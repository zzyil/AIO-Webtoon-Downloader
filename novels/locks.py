"""The two locks of the prose engine. Order when both are held: run, book, then
the ledger's own (series_ledger._lock_for).

- `run_lock(site, hid)`: one downloading run per series. Keyed by the series, not
  by its tmp folder: the app and a command line use different working folders.
- `book_lock(folder)`: around every read-decide-write of a novel's books and
  index (novels/run.py, metadata_editor.py).

Both are strict, unlike the ledger's: when the lock cannot be had, nothing is
written and Locked is raised. file_lock's OS lock lets a second THREAD of the
holder in, so each is paired with a thread lock. The lock files live in the system
temp folder: never in the library (other programs mirror it), never in the tmp
folder (a finishing run deletes that).
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import tempfile
import threading
from typing import Dict, Iterator

import file_lock


class Locked(Exception):
    """Someone else holds it. Nothing was written."""


_THREADS: Dict[str, "threading.RLock"] = {}
_GUARD = threading.Lock()


def _folder() -> str:  # its own function so that tests can have locks of their own
    return os.path.join(tempfile.gettempdir(), "aio-novel-locks")


@contextlib.contextmanager
def _hold(key: str, timeout: float, busy: str) -> Iterator[None]:
    name = hashlib.sha1(key.encode("utf-8", "surrogatepass")).hexdigest()[:24]
    with _GUARD:
        mine = _THREADS.setdefault(name, threading.RLock())
    if not mine.acquire(timeout=max(0.0, timeout)):
        raise Locked(busy)
    try:
        lock = file_lock.get(os.path.join(_folder(), name))
        if not lock.acquire(timeout, strict=True):
            raise Locked(busy)
        try:
            yield
        finally:
            lock.release()
    finally:
        mine.release()


def run_lock(site: str, hid: str, timeout: float = 0.0):
    return _hold(f"run\0{site}\0{hid}", timeout, "another download of this novel is running")


def book_lock(folder: str, timeout: float = 120.0):
    return _hold("book\0" + os.path.normcase(os.path.realpath(folder)), timeout,
                 "this novel's books are being written by something else")
