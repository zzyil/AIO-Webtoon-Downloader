"""Download progress: the ONE reducer from engine events to the Queue tab's progress.

Owns the progress dict the renderer reads for a running download (QueueTab.jsx,
App.jsx, useDownloader.js) and that lands in the history entry. It replaces
the old downloader.js's regex parser (parseProgressLine) and ETA (applyChapterEta),
whose behaviour users already see; each mapping below names the regex it
copies, quirks included, so a reader can check it against the JS at 1d8e8b5.

Where it runs (plan §14.1): inside the ENGINE process, in the --events-jsonl
sink (aio-dl.py _install_jsonl_sink), so every record carries cumulative state
and the ETA is measured on the engine's clock at emit time. The core keeps only
the latest state per run (aio_core/queue.py QueueModel.records) and falls back to running this same
reducer over the raw events when a record has no state (an engine without
aio_core on its path).

Batch runs (--jobs): every child process has its own Reducer; QueueModel.records
merges children with `merge_batch`. stdlib only.
"""

from __future__ import annotations

import math
import os
import re
import time
from typing import Any, Callable, Dict, Optional

# The old downloader.js ETA_EMA_ALPHA / ETA_MIN_SAMPLES.
ETA_EMA_ALPHA = 0.3
ETA_MIN_SAMPLES = 2

# The Queue tab's sentence for an engine run that ended with an `error` event of
# this code (aio-dl.py _volumes_unavailable, and grep novel_unsupported there).
FAILURE_TEXT = {
    "no_volumes": "This series has no volumes in the selected language on this site.",
    "volumes_unsupported": "This site doesn't offer volume downloads.",
    "novel_unsupported": "This is a novel. Novels from this site can't be downloaded yet.",
}

# The old chapter regex read the label as /\d+(?:[.~]\d+)?/ followed by " (",
# so a label it could not read produced NO tick at all. This reducer counts
# every chapter_start (the bar no longer stalls on a non-numeric label) and
# sets currentChapter only for a readable one; that difference is named in
# plan §14 (D-P2-9).
_LABEL_RE = re.compile(r"\d+(?:[.~]\d+)?")

_PHASE_EVENTS = {"resuming": "resuming", "building_final": "building", "finishing": "finishing"}


def js_round(x: float) -> int:
    """Math.round: halves go up (Python's round() goes to even)."""
    return int(math.floor(x + 0.5))


def initial_state(item_kind: str = "chapter") -> Dict[str, Any]:
    """The old downloader.js _spawn's initial entry.progress."""
    return {"phase": "starting", "title": "", "totalChapters": 0, "currentChapter": 0, "itemKind": item_kind}


class Reducer:
    """Folds engine events into progress. `apply` returns the changed fields
    (the old parser's per-line update) and updates `state` in place."""

    def __init__(self, item_kind: str = "chapter", clock: Callable[[], float] = time.monotonic):
        self.state: Dict[str, Any] = initial_state(item_kind)
        self._clock = clock
        self._processed = 0
        self._last_tick_at: Optional[float] = None  # ms
        self._last_tick_cached = False
        self._ema = 0.0
        self._samples = 0

    def apply(self, ev: Dict[str, Any], now_ms: Optional[float] = None) -> Dict[str, Any]:
        kind = ev.get("kind")
        u: Dict[str, Any] = {}
        if kind == "series":
            # /^(.+?)\s+\(hid=([^)]+)\)\s*$/
            u["title"] = str(ev.get("title") or "").strip()
            u["hid"] = str(ev.get("hid") or "")
            if ev.get("item_kind") == "novel":
                # Only the engine learns it: the link looked like any other.
                u["itemKind"] = "novel"
        elif kind == "chapters_selected":
            u["totalChapters"] = int(ev.get("total") or 0)
        elif kind == "chapter_start":
            label = str(ev.get("chapter"))
            if _LABEL_RE.fullmatch(label):
                u["currentChapter"] = float(label.replace("~", "."))
            u["phase"] = "downloading"
            if self.state.get("itemKind") == "novel":
                # `chapter` is its place in the run: a novel's own numbers repeat.
                u["chapterLabel"] = str(ev.get("label") or "")
            u["chapterCached"] = bool(ev.get("resumed"))
            self._processed += 1
            u["processedChapters"] = self._processed
            self._eta(u, self._now(now_ms))
        elif kind == "phase":
            mapped = _PHASE_EVENTS.get(ev.get("phase"))
            if mapped:
                u["phase"] = mapped
        elif kind == "file_saved" or (kind == "chapter_saved" and ev.get("format") == "cbz"):
            # /(?:PDF|EPUB|CBZ) saved\s*→/ : a per-chapter "CBZ saved →" matched
            # too, a per-chapter "PDF Chapter saved →" did not. The line shows
            # the basename.
            u["phase"] = "saving"
            if ev.get("path"):
                u["savedFile"] = os.path.basename(str(ev["path"]))
        elif kind == "missed":
            u["phase"] = "retrying"
            u["missedCount"] = int(ev.get("count") or 0)
        elif kind == "recovered":
            u["recovered"] = True
        elif kind == "still_missed":
            # "Still missed N chapter(s)" ALSO matched /Missed\s+(\d+)\s+chapter/i.
            n = int(ev.get("count") or 0)
            u["phase"] = "retrying"
            u["missedCount"] = n
            u["stillMissed"] = n
        elif kind == "novel_result":
            # What the finished card says: exit code 0 alone reads as "all of it".
            # Twin: UI-source/src/lib/novel.js runNotes.
            u["novel"] = {k: int(ev.get(k) or 0) for k in (
                "saved", "missed", "vanished", "waiting", "locked", "empty", "unasked", "asks")}
        elif kind == "pending_finish":
            u["openFiles"] = [str(f) for f in ev.get("files") or []]
        elif kind == "done":
            # /^Done\./ — an aborted run prints "ABORTED." and keeps its phase.
            if ev.get("ok") is True:
                u["phase"] = "done"
        elif kind == "batch_progress":
            u["batchCurrent"] = int(ev.get("completed") or 0)
            u["batchTotal"] = int(ev.get("total") or 0)
        elif kind == "error":
            # novels/run.py's messages are written for the user and name the cause.
            reason = FAILURE_TEXT.get(ev.get("code")) or (
                ev.get("message") if str(ev.get("code") or "").startswith("novel_") else None)
            if reason:
                u["failureReason"] = reason
        self.state.update(u)
        return u

    def _now(self, now_ms: Optional[float]) -> float:
        return now_ms if now_ms is not None else self._clock() * 1000.0

    def _eta(self, u: Dict[str, Any], now: float) -> None:
        """The old applyChapterEta: sample only intervals whose OPENING chapter was
        downloaded (a cached resume prefix takes ~0 ms and would make the ETA
        wildly optimistic); explicit etaMs null when the total is unknown."""
        if self._last_tick_at is not None and not self._last_tick_cached:
            sample = now - self._last_tick_at
            self._ema = self._ema + ETA_EMA_ALPHA * (sample - self._ema) if self._samples else sample
            self._samples += 1
        self._last_tick_at = now
        self._last_tick_cached = u.get("chapterCached") is True
        if self._samples < ETA_MIN_SAMPLES:
            return
        total = self.state.get("totalChapters") or 0
        remaining = max(0, total - self._processed)
        u["chapterMsEma"] = js_round(self._ema)
        u["etaSamples"] = self._samples
        u["etaMs"] = js_round(remaining * self._ema) if total > 0 else None


def merge_batch(merged: Dict[str, Any], prev_child: Optional[Dict[str, Any]], child: Dict[str, Any],
                processed_by_wid: Dict[str, int], wid: str) -> None:
    """Fold one child's new cumulative state into a batch run's merged progress.

    The old parser read every child's lines on the parent's shared stdout as one
    stream: each line overwrote the fields it named, and processedChapters
    counted ticks across all children. So the merge assigns only the fields
    this child CHANGED since its previous state, and sums processed counts.
    """
    base = prev_child if prev_child is not None else initial_state(child.get("itemKind", "chapter"))
    for k, v in child.items():
        if k == "processedChapters":
            continue
        if base.get(k, _MISSING) != v:
            merged[k] = v
    processed_by_wid[wid] = int(child.get("processedChapters") or 0)
    if any(processed_by_wid.values()) or "processedChapters" in merged:
        merged["processedChapters"] = sum(processed_by_wid.values())


_MISSING = object()
