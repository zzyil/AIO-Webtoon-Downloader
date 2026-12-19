"""The renderer's rules for the core's downloads view (UI-source/src/lib/
downloadsView.js, used by hooks/useDownloader.js), run under Node.

Pins the ordering that keeps the Queue tab live across a core restart: views
and progress pushes are ordered by (epoch, seq|rev), and a restarted core
counts from 0 under a newer epoch (aio_core/queue.py self.epoch). Also the
card merge (a push wins only when strictly newer than the view's copy), the
per-run log lists, and the download log's join of a tail read with live lines
(aio_core/run_log.py: each line once, in the core's (epoch, seq) order).
Skipped without node.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE = (ROOT / "UI-source" / "src" / "lib" / "downloadsView.js").as_uri()

SCRIPT = """
const V = await import(%s);
const out = {};
const run = (rev, phase) => ({ status: "running", rev, progress: { phase } });

// views
let v = V.EMPTY_VIEW;
v = V.nextView(v, { epoch: 100, seq: 5, runs: {} });
out.firstView = v.seq;
out.staleRejected = V.nextView(v, { epoch: 100, seq: 4, runs: {} }).seq;
out.sameSeqAccepted = V.nextView(v, { epoch: 100, seq: 5, tag: "x", runs: {} }).tag || null;
v = V.nextView(v, { epoch: 100, seq: 57, runs: {} });
out.afterRestart = V.nextView(v, { epoch: 200, seq: 1, runs: {} }).epoch;
out.oldEpochRejected = V.nextView({ epoch: 200, seq: 1 }, { epoch: 100, seq: 99 }).epoch;
out.garbageIgnored = V.nextView(v, null) === v;

// progress overlay
let o = {};
o = V.nextOverlay(o, { downloadId: "a", progress: { phase: "p3" }, rev: 3, epoch: 100 });
o = V.nextOverlay(o, { downloadId: "a", progress: { phase: "p2" }, rev: 2, epoch: 100 });
out.olderPushIgnored = o.a.progress.phase;
const same = V.nextOverlay(o, { downloadId: "a", progress: { phase: "dup" }, rev: 3, epoch: 100 });
out.equalRevIgnored = same === o;
o = V.nextOverlay(o, { downloadId: "a", progress: { phase: "new-core" }, rev: 1, epoch: 200 });
out.newEpochPushAccepted = o.a.progress.phase;

// merge
const view = { epoch: 100, seq: 9, runs: { a: run(4, "view4"), b: run(2, "view2") } };
const ov = {
  a: { progress: { phase: "push3" }, rev: 3, epoch: 100 },   // older than the view's rev 4
  b: { progress: { phase: "push5" }, rev: 5, epoch: 100 },   // newer
};
const m = V.mergeActive(view, ov, { b: [{ line: "x" }] });
out.merge = { a: m.a.progress.phase, b: m.b.progress.phase, bLogs: m.b.logs.length, aLogs: m.a.logs.length };
const restarted = { epoch: 200, seq: 1, runs: { a: run(0, "adopted") } };
out.mergeAfterRestart = V.mergeActive(restarted, { a: { progress: { phase: "old-core" }, rev: 40, epoch: 100 } }, {}).a.progress.phase;
out.mergeEqualRev = V.mergeActive(view, { a: { progress: { phase: "eq" }, rev: 4, epoch: 100 } }, {}).a.progress.phase;

// logs
const L = (seq, line, extra = {}) => ({ downloadId: "a", line, level: "info", seq, epoch: 100, ...extra });
const byRun = V.runLogsOf([L(1, "1"), { downloadId: null, line: "orphan" }, L(2, "2"),
  L(3, "a · completed", { level: "divider" }), { downloadId: "b", line: "b1" }]);
out.appended = byRun.a.map((e) => e.line);
out.runs = Object.keys(byRun).sort();
// mount: the page holds lines that raced the tail read (2..4), the tail has 1..3
let held = [L(2, "2"), L(3, "3"), L(4, "4")];
out.joinMount = V.joinLogTail(held, [L(1, "1"), L(2, "2"), L(3, "3")]).map((e) => e.seq);
// resync: a gap the hidden page lost (5..6) comes back in place; a loose line goes last
held = [L(1, "1"), L(4, "4"), L(7, "7"), { downloadId: "a", line: "core down" }];
out.joinGap = V.joinLogTail(held, [L(4, "4"), L(5, "5"), L(6, "6"), L(7, "7")]).map((e) => e.seq ?? e.line);
// a restarted core (newer epoch, seq from 1) orders after the old one
out.joinEpoch = V.joinLogTail([L(9, "old")], [{ ...L(1, "new"), epoch: 200 }]).map((e) => e.line);
out.newest = V.newestLog(L(3, "x"), [L(2, "y"), L(5, "z"), { line: "loose" }]).seq;
out.newestKeeps = V.newestLog(L(9, "x"), [L(2, "y")]).seq;
out.before = [V.logBefore(L(1), L(2)), V.logBefore(L(2), L(2)), V.logBefore({ ...L(50), epoch: 100 }, { ...L(1), epoch: 200 })];
const many = Array.from({ length: V.LOG_CAP + 10 }, (_, i) => L(i, String(i)));
const capped = V.joinLogTail([], many);
out.cap = [capped.length, capped[0].line];
const keep = { a: 1 };
out.pruneSame = V.pruneTo({ a: 1 }, keep) !== null && Object.keys(V.pruneTo({ a: 1, gone: 2 }, keep));
const untouched = { a: 1 };
out.pruneIdentity = V.pruneTo(untouched, keep) === untouched;
process.stdout.write(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_downloads_view_rules():
    r = subprocess.run(["node", "--input-type=module", "-e", SCRIPT % json.dumps(MODULE)],
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["firstView"] == 5
    assert out["staleRejected"] == 5
    assert out["sameSeqAccepted"] == "x"
    assert out["afterRestart"] == 200, "a restarted core's first view must replace the old core's"
    assert out["oldEpochRejected"] == 200
    assert out["garbageIgnored"] is True
    assert out["olderPushIgnored"] == "p3"
    assert out["equalRevIgnored"] is True
    assert out["newEpochPushAccepted"] == "new-core"
    assert out["merge"] == {"a": "view4", "b": "push5", "bLogs": 1, "aLogs": 0}
    assert out["mergeAfterRestart"] == "adopted", "an old core's push must not mask the new core's view"
    assert out["mergeEqualRev"] == "view4"
    assert out["appended"] == ["1", "2"], "a card's log leaves out its divider and lines about no run"
    assert out["runs"] == ["a", "b"]
    assert out["joinMount"] == [1, 2, 3, 4]
    assert out["joinGap"] == [1, 4, 5, 6, 7, "core down"]
    assert out["joinEpoch"] == ["old", "new"]
    assert out["newest"] == 5 and out["newestKeeps"] == 9
    assert out["before"] == [True, False, True]
    assert out["cap"] == [5000, "10"]
    assert out["pruneSame"] == ["a"]
    assert out["pruneIdentity"] is True
