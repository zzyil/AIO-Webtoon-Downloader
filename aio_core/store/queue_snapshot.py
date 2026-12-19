"""Queue snapshot store: download_queue.json, the queue as the core last
persisted it, replayed on the next launch.

Written by aio_core/downloads.py (_write_snapshot, from QueueModel.snapshot,
which defines every field). The old renderer queue's fields keep their meaning,
so a snapshot an older app wrote still restores:
  { queue: [...items verbatim], running: [{hid, url, displayUrl, title, type,
    tmpDir, args, ...}], savedAt: <epoch ms>, ... }
The core added the finished cards, the pause state, the host session and the id
counters (queue.py adopt reads them).
`running` is re-validated against a fresh resume scan (aio_core/resumable.py
restore_items, fed by scan), so
nothing here is trusted as proof that work is resumable. get() is None when
no snapshot was ever written ("nothing to restore", not "restore empty").
"""

from __future__ import annotations

import copy
import os
import threading
import time
from typing import Any

from . import jsonfile

FILE_NAME = "download_queue.json"


class QueueSnapshotStore:
    def __init__(self, data_dir: str):
        os.makedirs(data_dir, exist_ok=True)
        self._path = os.path.join(data_dir, FILE_NAME)
        self._lock = threading.Lock()
        snap, problem = jsonfile.load(self._path, None)
        if problem:
            jsonfile.quarantine(self._path)
            snap = None
        self._snap = snap

    def get(self) -> Any:
        with self._lock:
            return copy.deepcopy(self._snap)

    def save(self, snap: Any) -> None:
        # Old JS rule: `snap && typeof snap === "object"` (arrays included),
        # anything else becomes an empty snapshot.
        if not isinstance(snap, (dict, list)):
            snap = {"queue": [], "running": [], "savedAt": int(time.time() * 1000)}
        with self._lock:
            jsonfile.save(self._path, snap)
            self._snap = copy.deepcopy(snap)
