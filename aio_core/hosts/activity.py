"""What the host shows OUTSIDE the page: is the engine working, and one line about it.

On Android a download has to outlive the screen, so the Kotlin host keeps a
foreground service up exactly while this says `active`, and shows `title` /
`text` / `done` / `total` in its notification (android/.../web/RunService.kt).
The service is a VIEW of this state and decides nothing (plan
sync-temp/plans/android-shared-ui.md §16.5).

`active` = engine work is going on or may start without the user doing anything
more: a run that has not exited, or (not paused, not held) queued items the
queue will start by itself, or an engine op (a search, an update check, a
site-details read: `set_ops`, fed from the core's engine scheduler; plan §16.5
"a live engine entry of any kind"). A metadata edit is not an engine op on
Android (ops.py) and does not count. The queued half matters: between one run's
exit and the next one's start nothing is live, and a service that stopped in
that gap could not be started again from the background (Android 12+). Ops
have the same gap (a sweep submits its next series when one ends), which the
transport covers with a short grace before it reports 0 ops
(transport_inproc.py, grep OPS_GRACE_S).

Fed with the core's own events (transport_inproc.Connection._core_event), so
it sees exactly what the Queue tab sees. The wording follows the Queue tab's
(QueueTab.jsx phaseLabel / TimingRow, lib/utils.js formatEta); one formatter
for both is plan decision D-N1, still open.

Pure and synchronous: `feed_*` return the new state when it CHANGED, else
None. Tests: tests/test_aio_core_inproc.py.
"""

from __future__ import annotations

import math
from typing import Any, Optional

# QueueTab.jsx phaseLabel.
_PHASE = {
    "starting": "Starting…",
    "downloading": "Downloading chapters…",
    "resuming": "Resuming download…",
    "retrying": "Retrying missed chapters…",
    "building": "Building final file…",
    "saving": "Saving output…",
    "finishing": "Finishing up…",
    "done": "Complete",
}


def format_eta(ms: Any) -> str:
    """lib/utils.js formatEta ("45s", "12m", "1h 5m"); "" for no estimate."""
    if not isinstance(ms, (int, float)) or isinstance(ms, bool) or not math.isfinite(ms) or ms < 0:
        return ""
    total_sec = math.floor(ms / 1000 + 0.5)
    if total_sec < 60:
        return f"{max(1, total_sec)}s"
    total_min = math.floor(total_sec / 60 + 0.5)
    if total_min < 60:
        return f"{total_min}m"
    h, m = divmod(total_min, 60)
    return f"{h}h {m}m" if m else f"{h}h"


def _run_line(run: dict) -> tuple[str, int, int]:
    """(text, done, total) for one live run's card."""
    p = run.get("progress") or {}
    if run.get("pausing"):
        return "Pausing…", 0, 0
    if run.get("status") == "cancelled":
        return "Stopping…", 0, 0
    total = int(p.get("totalChapters") or 0)
    done = int(p.get("processedChapters") or 0)
    phase = p.get("phase")
    if phase == "downloading" and total > 0:
        # A novel's parts are chapters on one site and volumes on another.
        noun = {"volume": "Volume ", "novel": ""}.get(p.get("itemKind"), "Chapter ")
        text = f"{noun}{min(done, total)}/{total}"
        eta = format_eta(p.get("etaMs")) if (p.get("etaSamples") or 0) >= 2 and (p.get("etaMs") or 0) > 0 else ""
        if eta:
            text += f" · ~{eta} left"
        elif p.get("chapterCached") is True:
            text += " · resuming cached chapters"
        return text, min(done, total), total
    return _PHASE.get(phase) or "Preparing…", (min(done, total) if total else 0), total


class Activity:
    def __init__(self) -> None:
        # Its own small copy of the last view: the event objects fed in belong
        # to the transport (rpc.Peer send_obj: "must not keep or change it").
        self._live: dict[str, dict] = {}  # run id → {status, pausing, progress, displayUrl, url}, start order
        self._queued = 0
        self._paused = False
        self._anchor: Any = None
        self._held = True  # the boot hold (queue.py `held`): the view does not carry it
        self._ops = 0  # engine ops (not downloads) running or queued
        self._ops_label = ""
        self._last: Optional[dict] = None

    def feed_view(self, view: Any) -> Optional[dict]:
        """A `downloads.changed` view."""
        if not isinstance(view, dict):
            return None
        runs = view.get("runs") if isinstance(view.get("runs"), dict) else {}
        self._live = {
            k: {"status": r.get("status"), "pausing": bool(r.get("pausing")),
                "progress": dict(r.get("progress") or {}), "displayUrl": r.get("displayUrl"), "url": r.get("url")}
            for k, r in runs.items() if isinstance(r, dict) and "result" not in r}  # a result = it exited
        self._queued = len(view.get("queue") or [])
        self._paused = bool(view.get("paused"))
        self._anchor = view.get("anchorId")
        return self._changed()

    def feed_progress(self, p: Any) -> Optional[dict]:
        """A `runs.progress` push: newer than the view's card for that run (one
        thread emits both, in order)."""
        if not isinstance(p, dict) or not isinstance(p.get("progress"), dict):
            return None
        run = self._live.get(p.get("downloadId"))
        if run is None:
            return None
        run["progress"] = dict(p["progress"])
        return self._changed()

    def set_held(self, held: bool) -> Optional[dict]:
        self._held = bool(held)
        return self._changed()

    def set_ops(self, count: int, label: str = "") -> Optional[dict]:
        """How many engine ops are in flight and what the oldest is doing
        ("Searching…"). An op alone keeps the service up with no Stop action
        (runId None): it ends by itself or from the page."""
        self._ops = max(0, int(count))
        self._ops_label = label if self._ops else ""
        return self._changed()

    def state(self) -> dict:
        live = list(self._live.items())
        queued, paused = self._queued, self._paused
        will_start = queued > 0 and not paused and not self._held
        if not live:
            if not will_start and self._ops:
                return {"active": True, "runId": None, "title": self._ops_label or "Working…",
                        "text": "", "done": 0, "total": 0, "stopping": False}
            return {"active": will_start, "runId": None, "title": "Downloads",
                    "text": f"{queued} queued" if will_start else "", "done": 0, "total": 0, "stopping": False}
        # The anchor's card when it is live, else the oldest live run.
        run_id, run = next(((k, r) for k, r in live if k == self._anchor), live[0])
        text, done, total = _run_line(run)
        if queued and not paused:
            text += f" · +{queued} queued"
        title = str((run.get("progress") or {}).get("title") or run.get("displayUrl") or run.get("url") or "Download")
        return {"active": True, "runId": run_id, "title": title, "text": text, "done": done, "total": total,
                "stopping": bool(run.get("pausing")) or run.get("status") == "cancelled"}

    def _changed(self) -> Optional[dict]:
        s = self.state()
        if s == self._last:
            return None
        self._last = s
        return s


def finished_line(result: Any, title: str) -> Optional[dict]:
    """The one-off notice for a run that ended while nobody was looking:
    {title, text}, or None when there is nothing to say (the user's own Stop)."""
    if not isinstance(result, dict):
        return None
    status = result.get("status")
    name = str(result.get("title") or title or "Download")
    if status == "completed":
        asks = ((result.get("novel") if isinstance(result.get("novel"), dict) else {}) or {}).get("asks") or 0
        if asks:
            return {"title": "Your decision is needed",
                    "text": f"{name}: {asks} longer version{'' if asks == 1 else 's'} on the site. Open the app to choose."}
        return {"title": "Download complete", "text": name}
    if status in ("failed", "error"):
        why = result.get("failureReason") or result.get("error") or f"exit code {result.get('exitCode')}"
        return {"title": "Download failed", "text": f"{name}: {why}"}
    return None
