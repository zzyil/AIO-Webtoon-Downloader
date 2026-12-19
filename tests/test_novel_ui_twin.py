"""UI-source/src/lib/novel.js run under Node and held against the core: the default
file layout, every queue recipe the novel screens make (parsed by aio_core/recipe.py,
as the queue does), what a check row's button does, what the ticks of a whole list ask
for (novels/plan.py todo), and the search results as novels/search.py orders and probes
them. Also keeps the library entry's `files` (novels/run.py _ledger) readable by those
screens. Skipped without node."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import asdict
from pathlib import Path

import pytest

from aio_core import recipe as R
from aio_core.library import update_check
from novels import plan, search
from novels import run as novel_run
from novels.sources import LIGHT, Page, Source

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


def js(expr, *args):
    """lib/novel.js as N in bare node, `a` is the list of arguments."""
    if shutil.which("node") is None:
        pytest.skip("node not on PATH")
    code = f"const N = await import({json.dumps(MODULE)}); const a = {json.dumps(args)}; process.stdout.write(JSON.stringify({expr}) ?? 'null');"
    r = subprocess.run(["node", "--input-type=module", "-"], input=code, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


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
    assert jobs["some"]["units"] == [{"uid": "d", "sid": "sd", "label": "same"}, {"uid": "f", "sid": "sf", "label": "same"}]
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
    assert out["plans"]["restored"]["units"] == [{"uid": "b", "sid": "sb", "label": "same"}] and out["plans"]["restored"]["count"] == 1


# -- chapters that are asked for only when they are named ------------------------------

def unit(uid, cls, **more):
    return {"uid": uid, "sid": "s" + uid, "label": "same", "is": cls, **more}


LEFT = [unit("held", "held"), unit("met", "locked", met=1797768000), unit("empty", "empty"), unit("locked", "locked")]
LIST = [*LEFT, unit("new", "new"), unit("again", "new", why="again"), unit("crossed", "new", ignored=True),
        unit("crossed empty", "empty", ignored=True)]


def test_the_ticks_of_a_list_ask_for_what_the_engine_then_takes():
    """Every box ticked is todo(named); none touched is todo without a list."""
    units = {u["uid"]: plan.Unit(u["is"], ignored=u.get("ignored", False), met=u.get("met", 0)) for u in LIST}
    ticked, untouched = js("[N.jobUnits(a[0], new Set(), new Set(a[1])), N.listPlan({ units: a[0] }, new Set(), new Set())]", LIST, list(units))
    assert {u["uid"] for u in ticked} == set(plan.todo(units, list(units), True)) == {"met", "empty", "new", "again"}
    assert untouched == {"named": True, "count": len(plan.todo(units, list(units))), "finish": False}, "no list: late chapters come too"


def test_what_a_list_s_button_does():
    def button(units, off=(), on=(), **more):
        p = js("N.listPlan(a[0], new Set(a[1]), new Set(a[2]))", {"units": units, **more}, list(off), list(on))
        return p["count"], [u["uid"] for u in p["units"]] if "units" in p else None, p["finish"]
    assert button(LIST, on=["met"]) == (3, ["met", "new", "again"], False)
    assert button(LIST, off=["new", "again"], on=["empty"]) == (1, ["empty"], False)
    assert button(LIST, off=["new", "again"]) == (0, [], False)
    assert button(LIST, on=["locked", "crossed", "crossed empty", "held", "gone"]) == (2, None, False), "none of these can be had"
    assert button(LEFT) == (0, None, False)
    assert button(LEFT, on=["met"]) == (1, ["met"], False)
    waits = [*LEFT, unit("w", "waiting")]
    assert button(waits) == (0, None, True) and button(LEFT, unfinished=True) == (0, None, True)
    assert button(waits, busy=True) == (0, None, False)
    assert button(waits, on=["met"]) == (1, ["met"], False), "the download also puts the waiting one into the book"
    assert js("N.listPlan(null, new Set(), new Set())") == {"named": True, "count": 0, "finish": False}


def test_a_range_whose_first_row_is_gone_unticks_nothing():
    """The list can change under a half-chosen range (another translation, a new check)."""
    def only(a, b):
        return js("((r) => r && [[...r.off], [...r.on]])(N.onlyBetween(a[0], a[1], a[2]))", LIST, a, b)
    assert only("gone", "new") is None
    assert only("again", "new") == only("new", "again") == [[], []]
    assert only("met", "new") == only("new", "met") == [["again"], ["met"]], "an end was pressed by hand, what lies inside was not"
    assert only("empty", "empty") == [["new", "again"], ["empty"]]


def test_shift_from_a_row_that_a_search_hides_ticks_the_pressed_one():
    assert js("[N.between(a[0], 'hidden', 'new'), N.between(a[0], 'hidden', 'met'), N.between(a[0], 'new', 'hidden')]", LIST) == [["new"], [], []]


def test_a_partial_row_lists_also_what_was_named_there():
    row = {"new": 1, "recheck": 0, "waiting": 0, "partial": True, "items": [unit("b", "new"), unit("e", "empty")]}
    assert [u["uid"] for u in js("N.rowPlan(a[0], new Set(), new Set(['e']))", row)["units"]] == ["b", "e"]
    assert [u["uid"] for u in js("N.rowPlan(a[0])", row)["units"]] == ["b"]


def test_a_list_never_claims_to_be_complete_while_something_is_out_of_reach():
    def notes(units):
        n = js("N.listNotes({ units: a[0] })", units)
        return n["none"], n["facts"]
    facts = ["1 locked on the site", "1 looked locked when last read", "1 without text on the site"]
    assert notes(LEFT) == ("Nothing else can be downloaded now", facts)
    assert notes(LEFT[1:]) == ("Nothing can be downloaded now", facts)
    assert notes([unit(str(n), "locked") for n in range(1200)]) == ("Nothing can be downloaded now", ["1,200 locked on the site"])
    assert notes([unit("a", "held")]) == ("Everything the site offers is in your book", [])
    assert notes([unit("a", "held"), unit("b", "waiting")]) == ("Nothing new on the site", [])
    assert notes([unit("a", "held"), unit("b", "new", ignored=True)]) == ("Nothing else can be downloaded now", ["1 crossed out"])
    assert notes([unit("a", "new"), unit("b", "empty")]) == (None, ["1 without text on the site"])


# -- search results ----------------------------------------------------------------------

def site(name, *keeps):
    s = Source()
    s.site, s.keeps = name, frozenset(keeps)
    return s


def test_rows_are_the_engine_s_in_the_engine_s_order():
    def hit(where, title, count, **more):
        return search.Hit(site=where, url=f"https://{where}.test/{title}/{count}", title=title, count=count, **more)
    hits = search._arrange("lantern", [
        (site("one", "italics"), [hit("one", "Lantern", 90), hit("one", "Lantern", 500, ai=True), hit("one", "Nothing Alike", 5)]),
        (site("two"), [hit("two", "Unasked", 9), hit("two", "LANTERN", 100, locked=40), hit("two", "Lantern (WN)", 3, form=LIGHT),
                       hit("two", "The Lantern Book", 7, form=LIGHT)]),
    ])
    sent = [asdict(h) for h in hits]
    rows = js("N.novelRows(a[0])", sent)
    assert [h["url"] for r in (*rows["main"], *rows["loose"]) for h in r["hits"]] == [h["url"] for h in sent]
    first = next(r for r in rows["main"] if r["title"] == "Lantern")
    assert [(h["site"], h["ai"]) for h in first["hits"]] == [("one", False), ("two", False), ("one", True)]
    assert [r["title"] for r in rows["loose"]] == ["Nothing Alike"]
    assert {r["title"]: r["light"] for r in rows["main"]} == {"Lantern": False, "Lantern (WN)": False, "The Lantern Book": True, "Unasked": False}
    assert js("[N.sourcesText(a[0]), N.sourcesText(a[0].slice(0, 2)), N.sourcesText(a[0].slice(0, 1))]", first["hits"]) == [
        "3 entries from 2 sources", "2 sources", "1 source"]
    assert js("a[0].map(N.hitNotes)", first["hits"][:2]) == [
        {"why": ["most chapters", "keeps italics"], "lacks": ["no pictures"]}, {"why": [], "lacks": ["no italics or pictures", "40 locked"]}]


def test_a_pasted_link_and_an_old_result_are_rows_of_their_own():
    link = asdict(search.Hit(site="one", url="u", title="Lantern", count=300, locked=70, label="One"))
    rows = js("N.novelRows(a[0])", [link, {"site": "one", "url": "v", "title": "Lantern"}])
    assert [len(r["hits"]) for r in rows["main"]] == [1, 1] and rows["loose"] == []
    assert js("[N.hitNotes(a[0]), N.hitNotes({}), N.probeNote(a[0].probe), N.probeNote(undefined)]", link) == [
        {"why": [], "lacks": ["70 locked"]}, {"why": [], "lacks": []}, None, None]
    assert js("N.novelRows(undefined)") == {"main": [], "loose": []}


def test_the_text_probe_in_words():
    def note(*pages):
        n = js("N.probeNote(a[0])", search._measured([Page([], stated=s, counted=c) for s, c in pages]))
        return n and (n["text"], n["tone"])
    assert note() is None, "nothing was reached in time"
    assert note((1000, 1000), (1000, 997)) == ("2 sampled chapters complete", "good")
    assert note((1000, 1000)) == ("1 sampled chapter complete", "good")
    assert note((1000, 1000), (1000, 959)) == ("4.1% of a sampled chapter is missing", "warning")
    assert note((1000, 980)) == ("2% of a sampled chapter is missing", "warning")
    assert note((1000, 981)) == ("1.9% of a sampled chapter is missing", "muted")
    assert note((1000, 366)) == ("63% of a sampled chapter is missing", "warning")
    assert note((None, 300)) == ("Sampled text: not checkable", "muted"), "read, but the site says no number"
    assert js("N.probeNote(a[0])", {"sampled": 0, "missing": None, "checkable": False})["text"] == "Sampled text: not checkable"
