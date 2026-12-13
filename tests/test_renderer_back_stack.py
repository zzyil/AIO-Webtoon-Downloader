"""The renderer's Back / Escape order and the long-press tip placement, run
under Node (plan sync-temp/plans/android-shared-ui.md §16.9, P4 S7).

UI-source/src/lib/backStack.js: every open surface pushes an entry, the newest
closes first; Escape acts only when the TOP entry takes Escape (a sub-page
pushed with {escape:false} keeps desktop Escape from discarding a form); with
nothing open Android's Back walks the tab trail, then New, then answers false
(WebUiActivity sends the app to the background). UI-source/src/lib/
longPressTitle.js placeTip: above the element when it fits, else below,
clamped to the viewport. Both modules guard their window/document use, so they
import in plain Node. Skipped without node.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "UI-source" / "src" / "lib"

SCRIPT = """
const B = await import(%s);
const T = await import(%s);
const out = {};
const log = [];

// Order: newest first; removing a middle entry keeps the rest in order.
const offA = B.pushBack(() => log.push("A"));
const offB = B.pushBack(() => log.push("B"));
const offC = B.pushBack(() => log.push("C"));
offB();
B.closeTop(); offC();
B.closeTop(); offA();
out.order = log.join("");
out.emptyClose = B.closeTop();
out.depth = B.backDepth();
offA(); // idempotent remover
out.depthAfterDoubleRemove = B.backDepth();

// Escape vs Back on a sub-page.
log.length = 0;
const offPage = B.pushBack(() => log.push("page"), { escape: false });
out.escapeOnSubPage = B.closeTop(true);
const offDlg = B.pushBack(() => log.push("dialog"));
out.escapeOnDialogAboveSubPage = B.closeTop(true);
offDlg();
out.backOnSubPage = B.goBack();
offPage();
out.subPageLog = log.join(",");

// A throwing handler still consumes Back (the app must not leave behind it).
const offBad = B.pushBack(() => { throw new Error("boom"); });
const errLog = console.error; console.error = () => {};
out.throwingConsumes = B.goBack();
console.error = errLog;
offBad();

// Fallback = the tab trail.
const trail = B.makeTabTrail("new");
let tab = "new";
const go = (to) => { trail.visit(tab); tab = to; };
go("search"); go("queue"); go("queue"); go("logs");
const open = new Set(["new", "search", "queue", "logs", "settings"]);
B.setBackFallback(() => {
  const to = trail.back(tab, (id) => open.has(id));
  if (!to) return false;
  tab = to;
  return true;
});
const walk = [];
while (B.goBack()) walk.push(tab);
out.walk = walk;
out.finalTab = tab;
// A tab that closed since (Sync turned off) is skipped; home comes last.
const t2 = B.makeTabTrail("new");
t2.visit("new"); t2.visit("sync"); t2.visit("settings");
out.skipsClosed = [t2.back("logs", (id) => id !== "sync"), t2.back("settings", (id) => id !== "sync"), t2.back("new", () => true)];
// From a non-home tab with an empty trail, Back goes home first.
out.homeFirst = B.makeTabTrail("new").back("settings");
// The trail is bounded.
const t3 = B.makeTabTrail("new");
for (let i = 0; i < 50; i++) t3.visit(i %% 2 ? "a" : "b");
out.trailBounded = t3.size() === B.TRAIL_MAX;
B.setBackFallback(null);
out.noFallback = B.goBack();

// Tip placement.
const view = { width: 800, height: 600 };
out.above = T.placeTip({ top: 300, bottom: 320, left: 390, width: 20 }, { width: 100, height: 30 }, view);
out.belowWhenNoRoom = T.placeTip({ top: 10, bottom: 30, left: 390, width: 20 }, { width: 100, height: 30 }, view);
out.clampedRight = T.placeTip({ top: 300, bottom: 320, left: 790, width: 10 }, { width: 100, height: 30 }, view);
out.clampedLeft = T.placeTip({ top: 300, bottom: 320, left: 0, width: 10 }, { width: 100, height: 30 }, view);
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_back_stack_and_tip_rules():
    script = SCRIPT % (json.dumps((LIB / "backStack.js").as_uri()), json.dumps((LIB / "longPressTitle.js").as_uri()))
    r = subprocess.run(["node", "--input-type=module", "-e", script],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)

    assert out["order"] == "CA"
    assert out["emptyClose"] is False
    assert out["depth"] == 0 and out["depthAfterDoubleRemove"] == 0

    assert out["escapeOnSubPage"] is False  # desktop Escape leaves a sub-page alone
    assert out["escapeOnDialogAboveSubPage"] is True
    assert out["backOnSubPage"] is True  # Android Back leaves it
    assert out["subPageLog"] == "dialog,page"
    assert out["throwingConsumes"] is True

    # search, queue (dup collapsed), logs visited; Back walks them newest first, ends home.
    assert out["walk"] == ["queue", "search", "new"]
    assert out["finalTab"] == "new"
    assert out["skipsClosed"] == ["settings", "new", None]
    assert out["homeFirst"] == "new"
    assert out["trailBounded"] is True
    assert out["noFallback"] is False

    assert out["above"] == {"top": 262, "left": 350}
    assert out["belowWhenNoRoom"] == {"top": 38, "left": 350}
    assert out["clampedRight"] == {"top": 262, "left": 692}
    assert out["clampedLeft"] == {"top": 262, "left": 8}
