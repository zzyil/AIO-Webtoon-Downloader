"""The download log: every line the renderer's LogPanel shows, kept by the core.

Download log lines are in no snapshot (the queue view holds progress, not
lines), so a page that reloads (desktop Ctrl+R, Android's WebView rebuilt after
its renderer died) or comes back from the background with lines dropped used to
start with an empty log. The core now sees every line on both platforms and
keeps the newest LOG_TAIL of them (plan sync-temp/plans/android-shared-ui.md
§16.1, `core.runs.logTail`):

  desktop  electron/core/runs-host.js batches each run's filtered lines into
           `core.runs.lines`, a call that waits out a core restart; only when
           it rejects (the core died with it in flight, failed or stopped)
           does it send them straight to the renderer, without (epoch, seq);
  Android  the engine executor's log callback (transport_inproc.py) calls add()
           in-process;
  both     the core's own lines (downloads.py "log" effects) and each run's end
           divider (downloads.py "complete" effect).

Every entry leaves as a `runs.log` event with (epoch, seq): seq counts up from
1 per core instance and epoch is the instance's start time, the same order
the downloads view uses (a restarted desktop core starts again at 1). The
renderer keeps the newest (epoch, seq) it holds and joins a tail read with what
arrived meanwhile by that pair (UI-source/src/lib/downloadsView.js joinLogTail),
so a line is never shown twice.

Entry: {downloadId, line, level, t (ms), seq, epoch}; a run's end divider is
{downloadId, level:"divider", status, title, duration (ms or null), line,
t, seq, epoch} and closes that run's lines (useDownloader.js shows it).

Thread-safe: add() runs on rpc.Peer's reader thread (desktop lines), the
downloads actor (effects) and the engine executor (Android). The event is sent
inside the lock so the wire order is the seq order.
"""

from __future__ import annotations

import collections
import threading
import time
from typing import Any, Callable, Optional

# Twin of the renderer's LOG_CAP (lib/downloadsView.js): a tail never holds
# more than the panel would keep.
LOG_TAIL = 5000


class RunLog:
    def __init__(self, notify: Callable[[str, Any], None], *, cap: int = LOG_TAIL,
                 now_ms: Callable[[], int] = lambda: int(time.time() * 1000)):
        self._notify = notify
        self._now = now_ms
        self._lock = threading.Lock()
        self._ring: collections.deque = collections.deque(maxlen=cap)
        self._seq = 0
        self.epoch = now_ms()

    def add(self, run_id: Optional[str], line: str, level: str, **extra: Any) -> dict:
        """Keep one line and send it as `runs.log`. run_id None = a core line
        about no run (a start given up)."""
        with self._lock:
            self._seq += 1
            entry = {"downloadId": run_id, "line": line, "level": level, **extra,
                     "t": self._now(), "seq": self._seq, "epoch": self.epoch}
            self._ring.append(entry)
            self._notify("runs.log", entry)
            return entry

    def add_many(self, lines: Any) -> None:
        """A host's batch [{downloadId, line, level}, ...] (core.runs.lines).
        Malformed entries are skipped: the batch comes over the wire."""
        for e in lines if isinstance(lines, list) else []:
            if isinstance(e, dict) and isinstance(e.get("line"), str):
                rid = e.get("downloadId")
                self.add(rid if isinstance(rid, str) else None, e["line"], str(e.get("level") or "info"))

    def end(self, run_id: str, title: str, status: str, duration: Any) -> dict:
        """The divider that closes a run's lines (shown as "title · status · 3m 2s")."""
        return self.add(run_id, f"{title} · {status}", "divider", status=status, title=title,
                        duration=duration if isinstance(duration, (int, float)) else None)

    def tail(self) -> dict:
        """{epoch, seq, lines}: the kept lines, oldest first; seq = the newest given out."""
        with self._lock:
            return {"epoch": self.epoch, "seq": self._seq, "lines": list(self._ring)}

    def clear(self) -> dict:
        """The LogPanel's Clear: a reload must not bring the lines back."""
        with self._lock:
            self._ring.clear()
            return {"ok": True, "epoch": self.epoch, "seq": self._seq}
