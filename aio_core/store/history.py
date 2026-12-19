"""Download history store: the single writer of download_history.json.

Shape (unchanged from the old electron/history.js, which the renderer and
scan-resumable read): a list, newest first, of
  {downloadId, timestamp: ISO-8601 UTC with ms and "Z", ...result fields}
capped at MAX_ENTRIES. Written when a run finishes, by aio_core/downloads.py
(grep _history.update). Only tests call the core.history.update RPC.
"""

from __future__ import annotations

import copy
import os
import threading
from datetime import datetime, timezone
from typing import Any

from . import jsonfile

FILE_NAME = "download_history.json"
MAX_ENTRIES = 200


def _now_iso() -> str:
    # Same text as JS `new Date().toISOString()`: 2026-12-03T19:32:02.088Z
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class HistoryStore:
    def __init__(self, data_dir: str):
        os.makedirs(data_dir, exist_ok=True)
        self._path = os.path.join(data_dir, FILE_NAME)
        self._lock = threading.Lock()
        entries, problem = jsonfile.load(self._path, [])
        if problem or not isinstance(entries, list):
            jsonfile.quarantine(self._path)
            entries = []
        self._entries: list[dict[str, Any]] = [e for e in entries if isinstance(e, dict)]

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._entries)

    def update(self, download_id: str, result: dict[str, Any]) -> dict[str, Any]:
        """Add or merge the entry for `download_id` (merge keeps fields the new
        result lacks, e.g. a title known only at start). New entries go first.
        Returns the stored entry. Raises OSError if the write failed (memory is
        rolled back)."""
        if not isinstance(result, dict):
            raise TypeError("history result must be an object")
        entry = {"downloadId": download_id, "timestamp": _now_iso(), **copy.deepcopy(result)}
        with self._lock:
            before = self._entries
            entries = list(before)
            idx = next((i for i, e in enumerate(entries) if e.get("downloadId") == download_id), -1)
            if idx >= 0:
                entries[idx] = {**entries[idx], **entry}
                stored = entries[idx]
            else:
                entries.insert(0, entry)
                stored = entry
            del entries[MAX_ENTRIES:]
            self._entries = entries
            try:
                jsonfile.save(self._path, self._entries)
            except OSError:
                self._entries = before
                raise
            return copy.deepcopy(stored)
