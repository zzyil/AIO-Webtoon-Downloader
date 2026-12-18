"""aio_core/queue.py: the download queue state machine (plan §14.3).

Each test drives QueueModel through a scenario the old useDownloader.js handled
(names in the test docstrings), with a fake argv builder and a manual clock.
`Harness` plays the actor: it collects effects, fires advance timers on demand
and answers host starts. The fuzz test at the end checks the invariants over
random input sequences, with unlimited capacity (desktop) and capacity 1
(Android).
"""

from __future__ import annotations

import random

import pytest

from aio_core.queue import FINISHED_KEEP, START_ATTEMPTS, QueueModel, StartPlan


class Harness:
    def __init__(self, capacity=None, bad_recipe="BAD", tmp_for=lambda kind, hid: f"W/tmp_{hid}",
                 cached_for=lambda tmp: None):
        self.t = 1_000
        self.bad = bad_recipe
        self.m = QueueModel(self.build, self.display, now_ms=lambda: self.t, capacity=capacity, tmp_for=tmp_for,
                            cached_for=cached_for)
        self.timers: list[int] = []
        self.starts: list[str] = []
        self.cancels: list[str] = []
        self.history: list[str] = []
        self.snapshots: list[dict] = []
        self.m.mode = "active"

    def build(self, item, run_id):
        if item.get("recipe") == self.bad:
            raise ValueError("recipe unreadable")
        if item.get("type") == "resume":
            return StartPlan(["--restore-parameters", item["url"]], "chapter")
        args = {"format": "cbz"} if item.get("recipe") else dict(item.get("args") or {})
        return StartPlan(["--format", "cbz", str(item["url"])], "chapter", args=args, fmt="cbz")

    def display(self, item):
        if item.get("recipe") == self.bad:
            raise ValueError("recipe unreadable")
        return {"format": "cbz"}

    def drain(self):
        fx, self.m.effects = self.m.effects, []
        for e in fx:
            if e[0] == "advance":
                self.timers.append(e[1])
            elif e[0] == "start":
                self.starts.append(e[1])
            elif e[0] == "cancel":
                self.cancels.append(e[1])
            elif e[0] == "history":
                self.history.append(e[1])
            elif e[0] in ("persist_now",):
                self.snapshots.append(self.m.snapshot())
        return fx

    def fire_timers(self):
        n = len(self.timers)
        self.timers.clear()
        for _ in range(n):
            self.m.advance()
        self.drain()

    def do(self, fn, *a, **k):
        out = fn(*a, **k)
        self.drain()
        return out


def rec(seq, ev, **state):
    return {"seq": seq, "ev": ev, "state": {"phase": "downloading", "title": "", "totalChapters": 0,
                                            "currentChapter": 0, "itemKind": "chapter", **state}}


def test_enqueue_starts_when_idle_then_queues():
    """queueDownload: the first starts as the anchor, the next waits."""
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={"k": 1})
    b = h.do(h.m.enqueue, "https://b", recipe={"k": 2})
    assert a["status"] == "started" and b["status"] == "queued"
    assert h.m.anchor == a["downloadId"] and h.starts == [a["downloadId"]]
    assert [q["url"] for q in h.m.items] == ["https://b"]
    with pytest.raises(ValueError):
        h.m.enqueue("https://c", recipe="BAD")  # display_args raises at enqueue (recipe.final_args in production), as the old finalArgsFor did


def test_persist_happens_before_the_host_hears_of_a_start():
    h = Harness()
    h.m.enqueue("https://a", recipe={})
    kinds = [e[0] for e in h.m.effects]
    assert kinds.index("persist_now") < kinds.index("start")


def test_anchor_end_starts_next_after_500ms():
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    h.do(h.m.enqueue, "https://b", recipe={})
    h.do(h.m.exited, a, 0)
    assert h.timers == [500] and h.m.anchor is None
    h.fire_timers()
    assert h.m.anchor and h.m.anchor != a and not h.m.items
    assert h.m.runs[a]["result"]["status"] == "completed" and h.history == [a]


def test_cancel_anchor_advances_and_ends_cancelled():
    """cancelDownload advanced the queue; D-P2-1: the card ends 'cancelled', not 'failed'."""
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    h.do(h.m.enqueue, "https://b", recipe={})
    h.do(h.m.cancel, a, from_host=True)
    assert h.cancels == []  # the host already killed it
    assert h.m.runs[a]["status"] == "cancelled" and h.timers == [500]
    h.fire_timers()
    h.do(h.m.exited, a, 1)
    assert h.m.runs[a]["result"]["status"] == "cancelled"
    assert all(r["downloadId"] != a for r in h.m.snapshot()["running"])  # not resumed at next launch


def test_resume_dedupes_queued_live_and_cancelled_but_alive():
    h = Harness()
    item = {"url": "u", "tmpDir": "W/tmp_x", "title": "X"}
    assert h.do(h.m.resume, item)["status"] == "started"
    assert h.do(h.m.resume, item)["status"] == "duplicate"
    rid = h.m.anchor
    h.do(h.m.cancel, rid, from_host=True)
    assert h.do(h.m.resume, item)["status"] == "duplicate"  # D-P2-4: process still alive
    h.do(h.m.exited, rid, 1)
    assert h.do(h.m.resume, item)["status"] == "queued" or h.m.anchor  # free again
    assert h.do(h.m.resume, {"tmpDir": "x"})["status"] == "noop"


def test_resume_view_shows_resuming_overlay_until_first_state():
    h = Harness()
    h.do(h.m.resume, {"url": "u", "tmpDir": "W/tmp_y", "title": "Y"})
    rid = h.m.anchor
    assert h.m.view()["runs"][rid]["progress"] == {"phase": "resuming", "title": "Y"}
    h.do(h.m.records, rid, [rec(1, {"kind": "series", "title": "Y2", "hid": "y"}, title="Y2", hid="y", phase="starting")])
    p = h.m.view()["runs"][rid]["progress"]
    assert p["title"] == "Y2" and p["phase"] == "starting"


def test_start_now_alongside_and_capacity_one():
    """startQueuedNow: an extra beside the anchor; with capacity 1 it moves to the head instead."""
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    q = h.do(h.m.enqueue, "https://b", recipe={})["id"]
    h.do(h.m.start_now, q)
    assert h.m.anchor == a and len(h.starts) == 2 and not h.m.items
    h1 = Harness(capacity=1)
    h1.do(h1.m.enqueue, "https://a", recipe={})
    h1.do(h1.m.enqueue, "https://b", recipe={})
    q2 = h1.do(h1.m.enqueue, "https://c", recipe={})["id"]
    h1.do(h1.m.start_now, q2)
    assert [i["url"] for i in h1.m.items] == ["https://c", "https://b"] and len(h1.starts) == 1


def test_bad_head_recipe_is_dropped_and_next_tried():
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    h.m.items.append({"id": "q9", "type": "download", "url": "x", "recipe": "BAD"})
    h.do(h.m.enqueue, "https://ok", recipe={})
    h.do(h.m.exited, a, 0)
    h.fire_timers()
    assert h.timers == [300] and [i["url"] for i in h.m.items] == ["https://ok"]
    h.fire_timers()
    assert h.m.runs[h.m.anchor]["url"] == "https://ok"


def test_start_failure_requeues_and_gives_up_after_attempts():
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    h.do(h.m.start_failed, a, "spawn EPERM")
    assert [i["url"] for i in h.m.items] == ["https://a"] and h.timers == [1000]  # direct → tail
    for _ in range(START_ATTEMPTS - 1):
        h.fire_timers()
        h.do(h.m.start_failed, h.m.anchor, "spawn EPERM")
    assert not h.m.items and h.m.anchor is None


def test_quit_keeps_running_runs_in_the_snapshot():
    """Every quit path: runs killed by the quit come back as resume jobs next launch."""
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    h.do(h.m.records, a, [rec(1, {"kind": "series", "title": "A", "hid": "ha"}, title="A", hid="ha")])
    h.do(h.m.quitting)
    h.do(h.m.exited, a, 1)
    snap = h.m.snapshot()
    assert [r["downloadId"] for r in snap["running"]] == [a] and snap["running"][0]["hid"] == "ha"
    assert h.history == [a]
    assert h.m.runs[a]["result"]["status"] == "cancelled"  # interrupted by the quit, not failed
    h.do(h.m.enqueue, "https://b", recipe={})
    assert len(h.starts) == 1  # nothing starts while quitting


def test_snapshot_keeps_the_old_fields():
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    h.do(h.m.enqueue, "https://b", recipe={"r": 1})
    snap = h.m.snapshot()
    assert set(snap) >= {"queue", "running", "savedAt"}
    assert set(snap["running"][0]) >= {"downloadId", "hid", "kind", "url", "displayUrl", "title", "type", "tmpDir", "args"}
    assert snap["running"][0]["downloadId"] == a and snap["queue"][0]["recipe"] == {"r": 1}
    assert "args" not in snap["queue"][0]  # display args are never persisted


def test_adopt_new_session_restores_running_as_resume_head():
    h = Harness()
    h.m.mode = "booting"
    snap = {"queue": [{"id": "q7", "type": "download", "url": "https://q", "recipe": {}}],
            "running": [{"downloadId": "dl_1_1", "hid": "h1", "kind": "chapter", "url": "https://r", "title": "R"}]}
    live = [{"hid": "h1", "kind": "chapter", "tmpDir": "W/tmp_h1", "url": "https://r", "title": "R", "cachedChapters": 3}]
    out = h.do(h.m.adopt, host_session="S2", quitting=False, live=[], finished=[], snap=snap, scan=lambda: live)
    assert out == {"restored": 2, "sameSession": False}
    assert [(i["type"], i.get("tmpDir")) for i in h.m.items] == [("resume", "W/tmp_h1"), ("download", None)]
    assert h.m.items[0]["id"] == "q8"  # minted past the restored q7
    assert h.timers == [0]


def test_adopt_same_session_adopts_live_and_requeues_unsent_start():
    h = Harness()
    h.m.host_session = "S"
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    b = h.do(h.m.start_now, h.do(h.m.enqueue, "https://b", recipe={})["id"])
    snap = h.m.snapshot()
    live_a = {**h.m.host_start_payload(a, "W"), "records": [rec(3, {"kind": "chapter_start"}, processedChapters=2)]}
    # The core crashed; a new model adopts. Run b's start never reached the host.
    h2 = Harness()
    h2.m.mode = "booting"
    out = h2.do(h2.m.adopt, host_session="S", quitting=False, live=[live_a], finished=[], snap=snap, scan=lambda: [])
    assert out["sameSession"] and h2.m.anchor == a
    assert h2.m.runs[a]["merged"]["processedChapters"] == 2
    assert [i["url"] for i in h2.m.items] == ["https://b"]


def test_finished_cards_survive_a_core_restart_but_not_a_new_session():
    """Found by tools/_smoke_p2_runs_dev.js in the real app: a core crash used
    to empty the Queue tab's Recent list (finished runs lived only in the dead
    core's memory). They ride the snapshot and come back on a same-session
    adopt, frozen as shown; Clear removes them from the snapshot too."""
    h = Harness()
    h.m.host_session = "S"
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    h.m.records(a, [rec(4, {"kind": "done", "ok": True}, title="Alpha", processedChapters=3)])
    h.do(h.m.exited, a, 0)
    b = h.do(h.m.enqueue, "https://b", recipe={})["downloadId"]
    h.do(h.m.exited, b, 3)
    shown = h.m.view()["runs"]
    snap = h.m.snapshot()
    assert [f["downloadId"] for f in snap["finished"]] == [a, b]

    h2 = Harness()
    h2.m.mode = "booting"
    h2.do(h2.m.adopt, host_session="S", quitting=False, live=[], finished=[a, b], snap=snap, scan=lambda: [])
    got = h2.m.view()["runs"]
    for k in (a, b):
        assert {f: got[k][f] for f in ("status", "progress", "result", "url")} == \
            {f: shown[k][f] for f in ("status", "progress", "result", "url")}
    assert (got[a]["status"], got[a]["progress"]["title"], got[b]["status"]) == ("completed", "Alpha", "failed")
    assert h2.m.anchor is None and not h2.starts  # nothing to run or report for them
    h2.do(h2.m.clear_finished)
    assert h2.m.view()["runs"] == {} and h2.m.snapshot()["finished"] == []

    h3 = Harness()
    h3.m.mode = "booting"
    h3.do(h3.m.adopt, host_session="S-next-launch", quitting=False, live=[], finished=[], snap=snap, scan=lambda: [])
    assert h3.m.view()["runs"] == {}


def test_records_ignore_stale_seq_and_write_ui_meta_once():
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    h.m.records(a, [rec(2, {"kind": "series", "hid": "h"}, title="T", hid="h"),
                    rec(1, {"kind": "series", "hid": "old"}, title="OLD", hid="old")])
    fx = h.drain()
    assert [e for e in fx if e[0] == "ui_meta"] == [("ui_meta", a)]
    assert h.m.runs[a]["merged"]["title"] == "T"
    h.m.records(a, [rec(3, {"kind": "series", "hid": "h"}, title="T", hid="h")])
    fx = h.drain()
    assert not [e for e in fx if e[0] == "ui_meta"]


def test_spawn_error_result_has_no_progress():
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    res = h.m.exited(a, None, spawn_error="ENOENT")
    assert set(res) == {"exitCode", "status", "error", "duration"} and res["status"] == "error"


# ── Pause queue (QueueModel.set_paused; user decision 2026-12-10: Pause stops
# the running download and puts it back first) ──

def _series(h, rid, hid, title="T"):
    h.do(h.m.records, rid, [rec(1, {"kind": "series", "title": title, "hid": hid}, title=title, hid=hid)])


def test_pause_stops_runs_and_requeues_them_first_as_resume_jobs():
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    q = h.do(h.m.enqueue, "https://b", recipe={})["id"]
    x = h.do(h.m.start_now, h.do(h.m.enqueue, "https://x", recipe={})["id"]) or h.starts[-1]
    _series(h, a, "ha", "Alpha")
    _series(h, x, "hx", "Xi")
    assert h.do(h.m.set_paused, True) == {"ok": True, "paused": True}
    assert sorted(h.cancels) == sorted([a, x])  # the core asks the host to stop both
    v = h.m.view()
    assert v["paused"] and v["pausedReason"] == "user" and v["runs"][a]["pausing"] and v["runs"][a]["status"] == "running"
    assert {r["downloadId"] for r in h.m.snapshot()["running"]} == {a, x}  # a crash now resumes them
    h.do(h.m.exited, x, 1)  # the extra exits first
    h.do(h.m.exited, a, None)  # the anchor: killed (no exit code)
    assert a not in h.m.runs and x not in h.m.runs and h.history == []  # no card, no history
    assert [(i["type"], i.get("tmpDir"), i.get("paused")) for i in h.m.items] == [
        ("resume", "W/tmp_ha", True), ("resume", "W/tmp_hx", True), ("download", None, None)]
    assert h.m.items[0]["title"] == "Alpha" and h.m.items[2]["id"] == q
    h.fire_timers()
    assert len(h.starts) == 2  # a and x only: nothing started while paused
    assert h.do(h.m.enqueue, "https://c", recipe={})["status"] == "queued"
    assert h.do(h.m.resume, {"url": "u", "tmpDir": "W/tmp_z"})["status"] == "queued"
    h.do(h.m.set_paused, False)
    assert h.timers == [0]
    h.fire_timers()
    assert h.m.runs[h.m.anchor]["tmpDir"] == "W/tmp_ha"  # the stopped anchor resumes first


def test_pause_requeues_the_original_item_when_no_tmp_folder_exists():
    h = Harness(tmp_for=lambda kind, hid: None)
    a = h.do(h.m.enqueue, "https://a", recipe={"r": 1})["downloadId"]
    h.do(h.m.set_paused, True)
    h.do(h.m.exited, a, 1)
    (item,) = h.m.items
    assert (item["type"], item["url"], item["recipe"], item["paused"]) == ("download", "https://a", {"r": 1}, True)


def test_pause_of_a_resume_run_reuses_its_tmp_folder():
    """...and counts its finished chapters anew: the run added some since the item was made."""
    h = Harness(tmp_for=lambda kind, hid: pytest.fail("not asked: the resume item names its folder"),
                cached_for=lambda tmp: 7 if tmp == "W/tmp_r" else None)
    h.do(h.m.resume, {"url": "u", "tmpDir": "W/tmp_r", "title": "R", "cachedChapters": 4})
    rid = h.m.anchor
    h.do(h.m.set_paused, True)
    h.do(h.m.exited, rid, 1)
    assert [(i["tmpDir"], i["cachedChapters"], i["paused"]) for i in h.m.items] == [("W/tmp_r", 7, True)]


def test_a_run_that_finishes_while_pausing_just_completed():
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    h.do(h.m.set_paused, True)
    h.do(h.m.exited, a, 0)
    assert h.m.runs[a]["result"]["status"] == "completed" and h.history == [a] and not h.m.items


def test_spawn_error_while_pausing_is_still_an_error():
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    h.do(h.m.set_paused, True)
    h.do(h.m.exited, a, None, spawn_error="ENOENT")
    assert h.m.runs[a]["result"]["status"] == "error" and not h.m.items


def test_quit_while_pausing_keeps_the_run_for_next_launch():
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    _series(h, a, "ha")
    h.do(h.m.set_paused, True)
    h.do(h.m.quitting)
    h.do(h.m.exited, a, 1)
    snap = h.m.snapshot()
    assert [r["downloadId"] for r in snap["running"]] == [a] and snap["paused"] is True
    assert h.m.runs[a]["result"]["status"] == "cancelled"  # the quit path, as without a pause


def test_paused_survives_a_new_session_and_nothing_starts():
    h = Harness()
    h.m.mode = "booting"
    snap = {"queue": [{"id": "q1", "type": "download", "url": "https://q", "recipe": {}}], "running": [],
            "paused": True, "pausedReason": "android-timeout"}
    h.do(h.m.adopt, host_session="S2", quitting=False, live=[], finished=[], snap=snap, scan=lambda: [])
    h.fire_timers()
    assert h.m.paused and h.m.paused_reason == "android-timeout" and not h.starts and len(h.m.items) == 1


def test_held_adopt_restores_but_starts_nothing_until_released():
    """Android's boot hold (plan §16.2): a process woken in the background
    restores its queue and waits; enqueue, resume and Start now all queue."""
    h = Harness(capacity=1)
    h.m.mode = "booting"
    snap = {"queue": [{"id": "q1", "type": "download", "url": "https://q", "recipe": {}}], "running": []}
    h.do(h.m.adopt, host_session="S2", quitting=False, live=[], finished=[], snap=snap, scan=lambda: [], held=True)
    h.fire_timers()
    assert h.m.held and not h.starts and len(h.m.items) == 1
    assert h.do(h.m.enqueue, "https://b", recipe={})["status"] == "queued"
    h.do(h.m.start_now, h.m.items[0]["id"])
    h.fire_timers()
    assert not h.starts and len(h.m.items) == 2
    assert "held" not in h.m.snapshot() and "held" not in h.m.view()  # never saved, never shown
    assert h.do(h.m.release_hold) == {"ok": True, "wasHeld": True}
    h.fire_timers()
    assert len(h.starts) == 1 and h.m.runs[h.starts[0]]["url"] == "https://q"
    assert h.do(h.m.release_hold) == {"ok": True, "wasHeld": False} and not h.timers


def test_releasing_the_hold_keeps_a_user_pause():
    h = Harness()
    h.m.mode = "booting"
    snap = {"queue": [{"id": "q1", "type": "download", "url": "https://q", "recipe": {}}], "running": [],
            "paused": True}
    h.do(h.m.adopt, host_session="S2", quitting=False, live=[], finished=[], snap=snap, scan=lambda: [], held=True)
    h.do(h.m.release_hold)
    h.fire_timers()
    assert h.m.paused and not h.starts


def test_same_session_adopt_keeps_a_pause_stop_a_pause_stop():
    """The host marks every kill cancelRequested, the pause's too; the snapshot's
    `pausing` list is what tells a restarted core it was a pause."""
    h = Harness()
    h.m.host_session = "S"
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    _series(h, a, "ha")
    h.do(h.m.set_paused, True)
    snap = h.m.snapshot()
    live_a = {**h.m.host_start_payload(a, "W"), "cancelRequested": True,
              "records": [rec(1, {"kind": "series", "hid": "ha"}, hid="ha", title="T")]}
    h2 = Harness()
    h2.m.mode = "booting"
    h2.do(h2.m.adopt, host_session="S", quitting=False, live=[live_a], finished=[], snap=snap, scan=lambda: [])
    assert h2.m.anchor == a and h2.m.view()["runs"][a]["pausing"]
    h2.do(h2.m.exited, a, 1)
    assert [i["tmpDir"] for i in h2.m.items] == ["W/tmp_ha"] and h2.history == []


def test_start_now_still_starts_while_paused():
    h = Harness()
    h.do(h.m.set_paused, True)
    q = h.do(h.m.enqueue, "https://a", recipe={})["id"]
    h.do(h.m.start_now, q)
    assert len(h.starts) == 1 and h.m.anchor


def test_resume_while_a_run_is_still_pausing_restarts_it_first():
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    _series(h, a, "ha")
    h.do(h.m.enqueue, "https://b", recipe={})
    h.do(h.m.set_paused, True)
    h.do(h.m.set_paused, False)
    h.fire_timers()
    assert len(h.starts) == 1  # the anchor is still winding down: b must not jump ahead
    h.do(h.m.exited, a, 1)
    h.fire_timers()
    assert h.m.runs[h.m.anchor]["tmpDir"] == "W/tmp_ha"


def alongside(h, url):
    h.do(h.m.start_now, h.do(h.m.enqueue, url, recipe={})["id"])
    return h.starts[-1]


def test_a_paused_extra_restarts_when_the_queue_was_resumed_before_it_died():
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    b = alongside(h, "https://b")
    _series(h, b, "hb")
    h.do(h.m.exited, a, 0)
    h.fire_timers()
    h.do(h.m.set_paused, True)
    h.do(h.m.set_paused, False)
    h.fire_timers()  # nothing queued yet: this start is spent
    h.do(h.m.exited, b, 1)
    h.fire_timers()
    assert h.m.anchor and h.m.runs[h.m.anchor]["tmpDir"] == "W/tmp_hb" and not h.m.items


def test_a_long_run_outliving_the_kept_ones_still_reports_its_end():
    h = Harness()
    h.do(h.m.enqueue, "https://anchor", recipe={})
    long = alongside(h, "https://long")
    for i in range(FINISHED_KEEP + 3):
        h.t += 10
        h.do(h.m.exited, alongside(h, f"https://s/{i}"), 0)
    h.t += 10
    h.do(h.m.exited, long, 0)
    assert h.history[-1] == long and long in h.m.runs  # its effects read the run
    assert sum(r["exited"] for r in h.m.runs.values()) == FINISHED_KEEP


def test_a_fresh_runs_folder_is_busy_once_its_hid_is_known():
    h = Harness()
    a = h.do(h.m.enqueue, "https://a", recipe={})["downloadId"]
    assert h.m.busy_tmp_dirs() == set()
    _series(h, a, "ha")
    assert h.m.busy_tmp_dirs() == {"W/tmp_ha"}
    assert h.do(h.m.resume, {"url": "https://a", "tmpDir": "W/tmp_ha"}) == {"status": "duplicate"}
    h.do(h.m.exited, a, 1)
    assert h.m.busy_tmp_dirs() == set()


def test_a_novels_folder_is_named_by_what_the_engine_found():
    """The link does not say that it is a novel; the engine's `series` event does."""
    from aio_core.progress import Reducer
    from aio_core.resumable import restore_items

    def tmp_for(kind, hid):
        return f"W/{kind}/{hid}"
    h = Harness(tmp_for=tmp_for)
    one = h.do(h.m.enqueue, "https://n", recipe={})["downloadId"]
    state = Reducer()
    state.apply({"kind": "series", "title": "N", "hid": "novel~x~1", "item_kind": "novel"})
    h.do(h.m.records, one, [{"seq": 1, "ev": {"kind": "series"}, "state": dict(state.state)}])
    assert h.m.busy_tmp_dirs() == {"W/novel/novel~x~1"} and h.m.runs[one]["merged"]["itemKind"] == "novel"
    live = [{"hid": "novel~x~1", "kind": "novel", "tmpDir": "T", "url": "https://n"}]
    assert [i["tmpDir"] for i in restore_items(h.m.snapshot(), live, lambda: "q1")] == ["T"]

    h = Harness(tmp_for=tmp_for)  # a batch can hold a comic and a novel
    many = h.do(h.m.enqueue, ["https://n", "https://c"], recipe={})["downloadId"]
    comic = Reducer()
    comic.apply({"kind": "series", "title": "C", "hid": "c", "item_kind": "chapter"})
    h.do(h.m.records, many, [{"wid": "1", "seq": 1, "ev": {"kind": "series"}, "state": dict(state.state)},
                             {"wid": "2", "seq": 1, "ev": {"kind": "series"}, "state": dict(comic.state)}])
    assert {"W/novel/novel~x~1", "W/chapter/c"} <= h.m.busy_tmp_dirs()


def test_a_new_session_puts_a_running_batch_back_whole():
    h = Harness()
    urls = ["https://1", "https://2", "https://3"]
    h.do(h.m.enqueue, urls, recipe={"r": 1})
    h2 = Harness()
    h2.m.mode = "booting"
    h2.do(h2.m.adopt, host_session="S2", quitting=False, live=[], finished=[], snap=h.m.snapshot(), scan=lambda: [])
    assert [(i["url"], i["recipe"]) for i in h2.m.items] == [(urls, {"r": 1})]


@pytest.mark.parametrize("capacity", [None, 1])
@pytest.mark.parametrize("seed", range(40))
def test_fuzz_invariants(seed, capacity):
    rnd = random.Random(seed)
    h = Harness(capacity=capacity)
    starts_seen = 0
    for _ in range(120):
        op = rnd.choice(["enq", "enq", "resume", "remove", "now", "cancel", "exit", "fail", "timer", "records", "clear",
                         "pause"])
        live = [k for k, r in h.m.runs.items() if not r["exited"]]
        if op == "enq":
            h.do(h.m.enqueue, f"https://s/{rnd.randint(0, 9)}", recipe=rnd.choice([{}, {"x": 1}]))
        elif op == "resume":
            h.do(h.m.resume, {"url": "u", "tmpDir": f"W/tmp_{rnd.randint(0, 3)}"})
        elif op == "remove" and h.m.items:
            h.do(h.m.remove, rnd.choice(h.m.items)["id"])
        elif op == "now" and h.m.items:
            h.do(h.m.start_now, rnd.choice(h.m.items)["id"])
        elif op == "cancel" and live:
            h.do(h.m.cancel, rnd.choice(live), from_host=rnd.random() < 0.5)
        elif op == "exit" and live:
            h.do(h.m.exited, rnd.choice(live), rnd.choice([0, 1]))
        elif op == "fail" and live:
            k = rnd.choice(live)
            if not h.m.runs[k]["merged"]:
                h.do(h.m.start_failed, k, "x")
        elif op == "timer":
            h.fire_timers()
        elif op == "records" and live:
            k = rnd.choice(live)
            h.do(h.m.records, k, [rec(rnd.randint(1, 50), {"kind": "chapter_start"}, processedChapters=1)])
        elif op == "clear":
            h.do(h.m.clear_finished)
        elif op == "pause":
            before = len(h.starts)
            h.do(h.m.set_paused, not h.m.paused)
            if h.m.paused:
                assert len(h.starts) == before
                h.fire_timers()
                assert len(h.starts) == before, "a queued item started while paused"
        # ── invariants ──
        runs = h.m.runs
        if h.m.anchor is not None:
            assert h.m.anchor in runs and not runs[h.m.anchor]["exited"] and not runs[h.m.anchor]["cancelRequested"]
        assert not any(r["pauseRequested"] and r["cancelRequested"] for r in runs.values())
        live = [r for r in runs.values() if not r["exited"]]
        dirs = [r["tmpDir"] for r in live if r["tmpDir"]] + [q["tmpDir"] for q in h.m.items if q.get("type") == "resume"]
        assert len(dirs) == len(set(dirs)), "two runs/resume jobs share a tmp folder"
        ids = [q["id"] for q in h.m.items]
        assert len(ids) == len(set(ids))
        if capacity == 1:
            assert len(live) <= 1, "Android: one live run at a time, cancelled ones included"
        assert len(h.history) == len(set(h.history)), "a run's history written twice"
        assert all(runs[k]["exited"] for k in h.history if k in runs)
        snap = h.m.snapshot()
        assert [q["id"] for q in snap["queue"]] == ids[:200]
        starts_seen = len(h.starts)
    assert starts_seen >= 0


def test_a_run_that_unwinds_after_resume_keeps_the_anchor_first():
    """Pause, then Resume before the stopped runs exit: the anchor's job still
    goes first and the extra's after it (the requeue marker outlives the pause;
    QueueTab shows its badge only while paused)."""
    h = Harness(capacity=None)
    for u in ("A", "B", "C"):
        h.do(h.m.enqueue, u, args={})
    qb = [q for q in h.m.items if q["url"] == "B"][0]["id"]
    h.do(h.m.start_now, qb)
    a, b = h.starts
    h.do(h.m.set_paused, True)
    h.do(h.m.set_paused, False)  # resumed before either unwound
    h.do(h.m.exited, a, 130, [])
    h.do(h.m.exited, b, 130, [])
    assert [q["url"] for q in h.m.items] == ["A", "B", "C"]


def test_a_started_item_drops_its_requeue_marker():
    h = Harness(capacity=None)
    h.do(h.m.enqueue, "u1", args={})
    h.do(h.m.set_paused, True)
    h.do(h.m.exited, h.starts[0], 130, [])
    assert h.m.items[0].get("paused")
    h.do(h.m.set_paused, False)
    h.fire_timers()
    run = h.m.runs[h.starts[-1]]
    assert run["url"] == "u1" and "paused" not in run["item"]


def test_move_to_front_only_reorders_while_an_android_queue_is_paused():
    h = Harness(capacity=1)
    h.do(h.m.enqueue, "u1", args={})
    h.do(h.m.enqueue, "u2", args={})
    h.do(h.m.set_paused, True)
    h.do(h.m.exited, h.starts[0], 130, [])
    n = len(h.starts)
    q2 = [q for q in h.m.items if q["url"] == "u2"][0]["id"]
    h.do(h.m.start_now, q2)
    assert len(h.starts) == n and h.m.items[0]["url"] == "u2"
