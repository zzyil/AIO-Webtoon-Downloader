"""electron/shared/series-identity.js ↔ its Python twins ↔ the code it came from.

Device Sync keeps four small synchronous rules in JS (plan D-8): when two
ledgers are the same series (normalizeSeriesUrl, seriesIdentityKey), what a
Komikku chapter filename looks like (KOMIKKU_CH_RE) and chapter-label order
(compareChapterLabels). The library scan, merge and update check use the
Python twins in aio_core/library. If the two sides drift, Device Sync groups,
binds or labels series differently from the Library tab.

Three-way check on the same inputs:
  - the shared module as it is in the working tree;
  - the originals it was moved out of (library.js, series-ledger.js at git
    1d8e8b5, tests/old_electron.py), so the move changed nothing;
  - aio_core/library/scan.py, chapters.py, ledger_view.py.
"""

from __future__ import annotations

import json
import math
import os
import random
import shutil
import subprocess

import pytest

from aio_core.library.chapters import KOMIKKU_CH_RE
from aio_core.library.ledger_view import compare_item_labels
from aio_core.library.scan import normalize_series_url, series_identity_key
from tests import old_electron

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHARED = os.path.join(REPO, "UI-source", "electron", "shared", "series-identity.js")
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="node not on PATH")

# Each value is something a ledger, a device listing or a filename can hold.
URLS = [
    None, "", " ", "/", "https://example.com", "https://example.com/", "https://www.Example.COM/Series/ABC//",
    "HTTP://WWW.EXAMPLE.COM", "https://Example.com/Series/ABC", "HTTPS://A.b/X/", "http://www.", "ftp://Host/x", "example.com/Path", " https://a.b/c/ ",
    "https://a.b/c\n", "https://a.b/c d", "https://a.b/ x", "https://Kelvin.com/x", "https://a.b/ ",
    "﻿https://a.b/x", "https://www.www.a.b/", ["https://First.com/a/", "https://second.com"], [], [None],
    [""], 0, 1, True, False, 12.5, {"a": 1}, "　https://a.b/x　", "https://a.b/x​",
]
METAS = [
    None, {}, [], "str", 5, True, {"site": "mangadex", "hid": "abc"}, {"site": " mangadex ", "hid": " abc "},
    {"site": "mangadex", "hid": ""}, {"site": "", "hid": "abc", "url": "https://A.com/x/"},
    {"site": "s", "url": "https://www.A.com/X"}, {"url": "https://A.com/Case"}, {"hid": 0, "site": "s"}, {"hid": 7, "site": "s"},
    {"site": ["a"], "hid": ["b"]}, {"site": None, "hid": None, "url": ["https://q.com/"]},
    {"site": "s", "hid": " ", "url": ""}, {"site": True, "hid": False, "url": "x"}, [1, 2],
]
NAMES = [
    "Ch.005.cbz", "ch.5", "CH.005.5a - Title.cbz", "Vol.01 Ch.010.cbz", "Vol.X Ch.3", "Vol.1 Ch.2",
    "Vol.1  Ch.2", "Vol.1Ch.2", "Vol. 1 Ch.2", "Ch.5ab", "Ch.5K", "Ch.5ſ", "Ch.١٢",
    "Title Ch 5.pdf", " Ch.5", "Ch.", "Ch.5.", "Ch.5.5.5", "Vol.K Ch.4", "vOL.2 cH.007B", "Ch.0005\nx",
    "Vol.1\nCh.2", "Vol.1﻿Ch.2",
]
LABELS = ["1", "1.0", "02", "2.5", "10", "1e3", "-1", "-0", "0", "abc", "Abd", "", " 3", "3 ", "5a", "5b",
          "Infinity", "-Infinity", "NaN", "0x10", ".5", "5.", "1~5", "٣", " 7", "1e400", "-1e400", "z", "Z"]


def run_node(script: str, payload: dict, cwd: str) -> dict:
    out = subprocess.run([NODE, "-e", script], input=json.dumps(payload), capture_output=True, text=True,
                         encoding="utf-8", check=True, cwd=cwd)
    return json.loads(out.stdout)


def _sign(x) -> int:
    """A comparator result as the sort sees it (V8 reads NaN as 0)."""
    return 0 if x is None or (isinstance(x, float) and math.isnan(x)) or x == 0 else (1 if x > 0 else -1)


# compareChapterLabels returns fa - fb, which JSON cannot carry for NaN/±Infinity:
# each side reports the sign only.
JS_BODY = """
let s='';process.stdin.on('data',d=>s+=d);process.stdin.on('end',()=>{const a=JSON.parse(s);
const sg=(x)=>Number.isNaN(x)||x===0?0:(x>0?1:-1);
process.stdout.write(JSON.stringify({
  url: a.urls.map(M.normalizeSeriesUrl),
  key: a.metas.map(M.seriesIdentityKey),
  komikku: a.names.map(n=>{const m=n.match(M.KOMIKKU_CH_RE);return m?m[1]:null}),
  cmp: a.pairs.map(([x,y])=>sg(M.compareChapterLabels(x,y))),
}))})"""

NEW_JS = "const M=require(process.cwd()+'/series-identity.js');" + JS_BODY
OLD_JS = ("const L=require(process.cwd()+'/library.js');const S=require(process.cwd()+'/series-ledger.js');"
          "const M={normalizeSeriesUrl:L.normalizeSeriesUrl,seriesIdentityKey:L.seriesIdentityKey,"
          "KOMIKKU_CH_RE:L.KOMIKKU_CH_RE,compareChapterLabels:S.compareItemLabels};" + JS_BODY)


@pytest.fixture(scope="module")
def payload():
    rng = random.Random(9)
    pairs = [[a, b] for a in LABELS for b in LABELS]
    pairs += [[rng.choice(LABELS) + rng.choice(["", "5", ".1", "a"]), rng.choice(LABELS)] for _ in range(300)]
    return {"urls": URLS, "metas": METAS, "names": NAMES, "pairs": pairs}


def python_side(p: dict) -> dict:
    return {
        "url": [normalize_series_url(u) for u in p["urls"]],
        "key": [series_identity_key(m) for m in p["metas"]],
        "komikku": [(lambda m: m.group(1) if m else None)(KOMIKKU_CH_RE.match(n)) for n in p["names"]],
        "cmp": [_sign(compare_item_labels(a, b)) for a, b in p["pairs"]],
    }


def test_shared_module_equals_the_python_twins(payload):
    new = run_node(NEW_JS, payload, os.path.dirname(SHARED))
    py = python_side(payload)
    for k in ("url", "key", "komikku", "cmp"):
        assert new[k] == py[k], k


@pytest.mark.skipif(not old_electron.available(), reason=f"needs git {old_electron.REV}")
def test_shared_module_equals_the_code_it_was_moved_from(payload):
    new = run_node(NEW_JS, payload, os.path.dirname(SHARED))
    old = run_node(OLD_JS, payload, old_electron.old_electron_dir())
    assert new == old


def test_the_cases_reach_every_branch(payload):
    """The inputs are not all one shape: each rule sees both outcomes."""
    py = python_side(payload)
    assert "" in py["url"] and any(u.startswith("https://") for u in py["url"]) and "ftp://host/x" in py["url"]
    assert "https://example.com/Series/ABC" in py["url"]  # host folded, path kept
    assert None in py["key"] and any(k.startswith("hid:") for k in py["key"] if k) \
        and any(k.startswith("url:") for k in py["key"] if k)
    assert None in py["komikku"] and "005.5a" in py["komikku"]
    assert set(py["cmp"]) == {-1, 0, 1}
