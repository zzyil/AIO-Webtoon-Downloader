"""The Search tab's "Download settings" dialog has two baselines that must agree:
- the renderer's UI-source/src/lib/downloadArgs.js searchDialogInitial: what
  the dialog SHOWS and what its sparse edits are taken against;
- aio_core/recipe.py search_dialog_initial: what a queued "search" recipe
  STARTS from.
If they drift, the dialog shows one thing and the download does another, so
this runs both over the same settings under Node and compares the results,
and the Komikku-volumes refusal text both sides show. The args themselves are
built only in Python: the cases below pin them. Skipped without node.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from aio_core import jsval as js
from aio_core import recipe as R

ROOT = Path(__file__).resolve().parents[1]
MODULE = (ROOT / "UI-source" / "src" / "lib" / "downloadArgs.js").as_uri()

SETTINGS = [
    {},
    {"defaults": {"format": "epub", "epubLayout": "page", "group": "TeamA", "language": "fr", "quality": 85,
                  "keepChapters": True, "komikku": False}},
    {"defaults": {"komikku": True, "quality": 0, "format": ""}, "searchOpts": {"searchLanguage": "es"}},
    {"defaults": {"quality": None, "keepImages": 1, "noFinalFile": "yes"}},
    {"searchOpts": {"searchLanguage": "de"}},
]

JS = """
const m = await import(%s);
const settings = JSON.parse(process.argv[1]);
const initial = settings.map((s) => [true, false].map((ms) => m.searchDialogInitial(s, ms)));
process.stdout.write(JSON.stringify({ initial, message: m.KOMIKKU_VOLUMES_MESSAGE }));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_search_dialog_baselines_agree():
    r = subprocess.run(["node", "--input-type=module", "-e", JS % json.dumps(MODULE), json.dumps(SETTINGS)],
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout)
    want = [[R.search_dialog_initial(s, ms) for ms in (True, False)] for s in SETTINGS]
    assert json.loads(json.dumps(want)) == got["initial"]
    assert got["message"] == R.KOMIKKU_VOLUMES_MESSAGE


def _args(edits, search_args):
    form = {**R.search_dialog_initial({}, True), **edits}
    return js.without_undefined(R.confirm_search_args(search_args, R.search_dialog_args(form)))


ALTS = {"site": "mangafire", "multiSource": True, "prefetchedAlts": [{"site": "x"}]}


def test_dialog_args_keep_the_alternatives_only_with_multi_source():
    on = _args({"format": "cbz", "chapters": "  1-3 ", "group": " G "}, ALTS)
    assert (on["chapters"], on["group"], on["prefetchedAlts"]) == ("1-3", "G", [{"site": "x"}])
    assert "epubLayout" not in on
    off = _args({"multiSource": False}, ALTS)
    assert off["multiSource"] is False and "prefetchedAlts" not in off


def test_dialog_args_leave_out_an_empty_choice():
    out = _args({"format": "epub", "chapters": "ALL", "group": "   "}, ALTS)
    assert out["epubLayout"] == "vertical"
    assert "chapters" not in out and "group" not in out
    assert out["komikku"] is False  # sent when off, so it beats a Settings default


def test_dialog_volumes_drop_multi_source_and_refuse_komikku():
    out = _args({"downloadVolumes": True, "chapters": "2", "group": "ignored"}, ALTS)
    assert out["downloadVolumes"] is True and out["multiSource"] is False
    assert "prefetchedAlts" not in out and "group" not in out
    with pytest.raises(R.RecipeError):
        _args({"downloadVolumes": True, "komikku": True}, ALTS)
