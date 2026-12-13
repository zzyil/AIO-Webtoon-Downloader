"""aio_core/progress.py vs the regex progress parser it replaced.

tests/fixtures/aio_core_progress_golden.json holds scripted engine runs (the
line each step prints + the event it emits + an arrival time) and the progress
the OLD downloader.js parser (at 1d8e8b5) reached after every step; see
tools/_gen_aio_core_progress_golden.js. The new reducer, fed only the events at
the same times, must match after every step, except the fields nothing reads.
Real-run parity is checked separately from recorded stdout tapes (plan §14.4).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aio_core import progress as P

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = json.loads((ROOT / "tests" / "fixtures" / "aio_core_progress_golden.json").read_text(encoding="utf-8"))
UNREAD = {"imagesInChapter", "chapterSaved", "hasError", "chapterTick"}


def _old(state):
    return {k: v for k, v in state.items() if k not in UNREAD}


@pytest.mark.parametrize("sc", GOLDEN["scenarios"], ids=lambda sc: sc["name"])
def test_reducer_matches_old_parser_after_every_step(sc):
    r = P.Reducer(sc["kind"])
    for i, (step, want) in enumerate(zip(sc["steps"], sc["states"])):
        r.apply(step["ev"], now_ms=step["t"])
        assert r.state == _old(want), (i, step["line"])


def test_unreadable_label_still_counts_but_keeps_current_chapter():
    """D-P2-9: the old regex gave a non-numeric label no tick at all."""
    r = P.Reducer()
    r.apply({"kind": "chapter_start", "chapter": 7, "resumed": False}, now_ms=0)
    r.apply({"kind": "chapter_start", "chapter": "Prologue", "resumed": False}, now_ms=10)
    assert r.state["processedChapters"] == 2 and r.state["currentChapter"] == 7.0


def test_js_round_halves_up():
    assert [P.js_round(x) for x in (0.5, 1.5, 2.5, -0.5)] == [1, 2, 3, 0]


def test_merge_batch_reads_children_as_one_stream():
    """Two children interleaved: fields overwrite in arrival order, processed sums,
    and a child's first record does not blank the other's title."""
    merged = P.initial_state()
    prev, counts = {}, {}
    a, b = P.Reducer(), P.Reducer()
    feed = [("a", a, {"kind": "series", "title": "A", "hid": "ha"}),
            ("a", a, {"kind": "chapter_start", "chapter": 1}),
            ("b", b, {"kind": "chapters_selected", "total": 9}),
            ("b", b, {"kind": "chapter_start", "chapter": 5}),
            ("a", a, {"kind": "chapter_start", "chapter": 2})]
    for t, (wid, red, ev) in enumerate(feed):
        red.apply(ev, now_ms=t * 1000)
        P.merge_batch(merged, prev.get(wid), dict(red.state), counts, wid)
        prev[wid] = dict(red.state)
    assert merged["title"] == "A" and merged["totalChapters"] == 9
    assert merged["processedChapters"] == 3 and merged["currentChapter"] == 2.0
