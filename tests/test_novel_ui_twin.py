"""UI-source/src/lib/novel.js run under Node and held against the core: the default
file layout, every queue recipe the novel screens make (parsed by aio_core/recipe.py,
as the queue does), and what a check row's button does. Also keeps the library entry's
`files` (novels/run.py _ledger) readable by those screens. Skipped without node."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from aio_core import recipe as R
from aio_core.library import update_check
from novels import run as novel_run

MODULE = (Path(__file__).resolve().parents[1] / "UI-source" / "src" / "lib" / "novel.js").as_uri()

SCRIPT = """
const N = await import(%s);
const u = (uid, is, o = {}) => ({ uid, sid: "s" + uid, label: "same", is, ...o });
const units = [u("a", "held"), u("b", "new"), u("c", "new", { ignored: true }), u("d", "recheck"), u("e", "locked"), u("f", "new")];
const where = { site: "atsumaru", folderPath: "C:/lib/A", title: "T" };
const split = { group: "split", split: ["ch", 50], keep: true };
const row = (o) => ({ new: 0, recheck: 0, waiting: 0, form: "unknown", items: [], ...o });
const full = row({ new: 2, recheck: 1, items: units });
const out = {
  files: N.NOVEL_FILES,
  all: N.jobUnits(units, new Set()) ?? null,
  some: N.jobUnits(units, new Set(["b", "a"])),
  between: N.between(units, "f", "a"),
  recipes: {
    all: N.novelRecipe({ job: { units: N.jobUnits(units, new Set()), edition: "g1", layout: split }, ...where, editionName: "G" }),
    some: N.novelRecipe({ job: { units: N.jobUnits(units, new Set(["b"])) }, ...where }),
    start: N.novelRecipe({ site: "atsumaru", title: "T" }),
    finish: N.localRecipe({ hid: "novel~atsumaru~x", ...where }),
    regroup: N.localRecipe({ hid: "novel~atsumaru~x", layout: { group: "chapter", split: null, keep: false }, ...where }),
  },
  plans: {
    every: N.rowPlan(full, undefined),
    ticked: N.rowPlan(full, new Set(["b"])),
    none: N.rowPlan(full, new Set(["b", "d", "f"])),
    unnamed: N.rowPlan(row({ new: 400, items: units }), new Set(["b"])),
    waiting: N.rowPlan(row({ waiting: 3 }), undefined),
    busy: N.rowPlan(row({ waiting: 3, busy: true }), undefined),
    nothing: N.rowPlan(row({ locked: 2 }), undefined),
    restored: N.rowPlan(row({ new: 1, partial: true, items: [u("b", "new")] }), undefined),
  },
  size: [N.splitFrom("size", "5"), N.splitShown(["size", 5242880]), N.splitShown(["ch", 100]), N.splitFrom("ch", "x"),
         N.filesText({ group: "split", split: N.splitFrom("size", "5") })],
  same: [N.sameFiles({ keep: false, group: "book" }, N.NOVEL_FILES), N.sameFiles(split, { ...split, split: ["ch", 51] }),
         N.sameFiles({ group: "chapter", keep: true }, { group: "chapter", split: null })],
  fallback: [N.novelFiles(null), N.novelFiles({ novelFiles: "x" }), N.novelFiles({ novelFiles: { group: "chapter" } }).group],
};
process.stdout.write(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def out():
    if shutil.which("node") is None:
        pytest.skip("node not on PATH")
    r = subprocess.run(["node", "--input-type=module", "-e", SCRIPT % json.dumps(MODULE)],
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_default_files_are_the_core_s(out):
    assert out["files"] == R.NOVEL_FILES
    assert out["fallback"] == [R.NOVEL_FILES, R.NOVEL_FILES, "chapter"]
    assert out["same"] == [True, False, True]


def test_only_what_a_download_can_fetch_is_chosen(out):
    assert out["all"] is None, "everything ticked is no list, so late chapters come too"
    assert [u["uid"] for u in out["some"]] == ["d", "f"]
    assert out["between"] == ["b", "d", "f"]


def test_the_core_accepts_every_recipe(out):
    jobs = {k: R.novel_args(r["input"], {})["novelJob"] for k, r in out["recipes"].items()}
    assert all(R.is_novel(r) for r in out["recipes"].values())
    assert jobs["all"]["edition"] == "g1" and jobs["all"]["layout"]["split"] == ["ch", 50] and "units" not in jobs["all"]
    assert jobs["some"]["units"] == [{"uid": "d", "sid": "sd"}, {"uid": "f", "sid": "sf"}]
    assert jobs["start"] == {"v": 1, "default_layout": R.NOVEL_FILES}
    assert jobs["finish"]["local"] is True and "layout" not in jobs["finish"]
    assert jobs["regroup"]["layout"]["group"] == "chapter"
    assert R.novel_display_args(out["recipes"]["all"]["input"], {})["novel"]["edition"] == "G"


def test_the_button_of_a_check_row(out):
    p = out["plans"]
    assert p["every"] == {"named": True, "count": 3, "finish": False}
    assert p["ticked"]["count"] == 2 and [u["uid"] for u in p["ticked"]["units"]] == ["d", "f"]
    assert p["none"]["count"] == 0 and p["none"]["finish"] is False
    assert p["unnamed"] == {"named": False, "count": 400, "finish": False}, "ticks cannot be obeyed without every name"
    assert p["waiting"]["finish"] is True
    assert p["busy"]["finish"] is False and p["nothing"] == {"named": True, "count": 0, "finish": False}


def test_a_size_is_bytes_on_the_way_to_the_engine_and_mb_on_the_screen(out):
    """Read as bytes, "5 MB" once gave every chapter its own book."""
    assert out["size"] == [["size", 5 * 1048576], 5, 100, ["ch", 1], "A new book every 5 MB"]
    assert "about 5.0 MB" in novel_run._describe({"group": "split", "split": out["size"][0]})


def test_a_restored_chapter_does_not_bring_back_what_was_dismissed(out):
    """The row is resolve_row's; `partial` makes the button list what it counts."""
    row = {"state": "found", "novel": {"new": 30, "opened": 0, "recheck": 0, "waiting": 0, "ignored": 1, "unfinished": False,
                                       "busy": False, "items": [{"uid": "b", "sid": "sb", "is": "new", "ignored": True}]}}
    row = update_check.patch_novel_ignored(update_check.resolve_row(row), None, ["b"], False)
    assert row["state"] == "found" and row["novel"]["new"] == 1 and row["novel"]["partial"]
    assert out["plans"]["restored"]["units"] == [{"uid": "b", "sid": "sb"}] and out["plans"]["restored"]["count"] == 1
