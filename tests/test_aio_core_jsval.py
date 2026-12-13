"""aio_core/jsval.py: each helper against the value JavaScript gives.

The golden argv fixtures only exercise the values the UI really stores, so the
corners of String()/Number()/parseInt() are pinned here. Expected values are
what node prints for the same expression (checked by hand when written; the
node cross-check below re-derives them when node is available).
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess

import pytest

from aio_core import jsval as js

STRING_CASES = [
    (1.0, "1"), (0.0, "0"), (-0.0, "0"), (0.65, "0.65"), (2.5, "2.5"), (1e21, "1e+21"),
    (1.5e21, "1.5e+21"), (1e-7, "1e-7"), (1.5e-7, "1.5e-7"), (0.000001, "0.000001"),
    (0.0001, "0.0001"), (123456789012345680000.0, "123456789012345680000"), (True, "true"),
    (False, "false"), (None, "null"), ([1, None, "a"], "1,,a"), ({"a": 1}, "[object Object]"),
    (float("nan"), "NaN"), (float("inf"), "Infinity"), (5, "5"), ("x", "x"),
]


@pytest.mark.parametrize("value,want", STRING_CASES)
def test_string(value, want):
    assert js.string(value) == want


NUMBER_CASES = [
    ("90", 90.0), ("", 0.0), ("  12 ", 12.0), ("abc", math.nan), ("0x10", 16.0), (None, 0.0),
    (True, 1.0), ([], 0.0), (["7"], 7.0), ([1, 2], math.nan), ("inf", math.nan), ("Infinity", math.inf),
]


@pytest.mark.parametrize("value,want", NUMBER_CASES)
def test_number(value, want):
    got = js.number(value)
    assert (math.isnan(got) and math.isnan(want)) or got == want


@pytest.mark.parametrize("value,want", [("800", 800.0), ("12px", 12.0), ("  -3x", -3.0), ("px", math.nan), (1200, 1200.0)])
def test_parse_int(value, want):
    got = js.parse_int(value)
    assert (math.isnan(got) and math.isnan(want)) or got == want


def test_truthiness_and_strict_eq():
    assert js.truthy([]) and js.truthy({}) and js.falsy("") and js.falsy(0) and js.falsy(math.nan)
    assert js.strict_eq(1, 1.0) and not js.strict_eq(True, 1) and not js.strict_eq("85", 85)
    assert js.nullish(None) and js.nullish(js.UNDEFINED) and not js.nullish(0)


def test_string_matches_node():
    if not shutil.which("node"):
        pytest.skip("node not on PATH")
    values = [v for v, _ in STRING_CASES if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)]
    out = subprocess.run(["node", "-e", "process.stdout.write(JSON.stringify(JSON.parse(process.argv[1]).map(String)))",
                          json.dumps(values)], capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [js.string(v) for v in values]


# ── Library-port helpers (parseFloat, stat dates, path.join, JSON.parse) ──

PARSE_FLOAT_CASES = ["12abc", " 5~5", "1e5x", ".5", "abc", "-Infinityx", "5.", "-.5e-2z", "",
                     "\u00a05", "0x10", "1_0", "+3", "Infinity", "1e", "Chapter_1"]


def _node(expr_js, payload):
    if not shutil.which("node"):
        pytest.skip("node not on PATH")
    out = subprocess.run(["node", "-e", f"const a=JSON.parse(process.argv[1]);process.stdout.write(JSON.stringify({expr_js}))",
                          json.dumps(payload)], capture_output=True, text=True, encoding="utf-8", check=True)
    return json.loads(out.stdout)


def _num_json(v):
    return None if v != v or v in (math.inf, -math.inf) else v  # JSON.stringify writes NaN/Inf as null


def test_parse_float_matches_node():
    want = _node("a.map(parseFloat)", PARSE_FLOAT_CASES)
    assert [_num_json(js.parse_float(s)) for s in PARSE_FLOAT_CASES] == want
    assert js.parse_float("-Infinityx") == -math.inf


STAT_NS = [1700000000212905800, 1700000000212500000, 1700000000212499900, 1700000000999999900,
           1700000000000000000, 946684799999500000, 1700000000000499999]


def test_stat_iso_matches_node(tmp_path):
    f = tmp_path / "f"
    f.write_text("x")
    want, got = [], []
    for ns in STAT_NS:
        import os
        os.utime(f, ns=(ns, ns))
        got.append(js.stat_iso(os.stat(f).st_mtime_ns))
        want.append(_node("require('fs').statSync(a).mtime.toISOString()", str(f)))
    assert got == want
    assert js.stat_iso(1700000000212905800) == "2023-11-14T22:13:20.213Z"


JOIN_CASES = [["D:/AIO/manga", "X", "a.pdf"], [r"D:\AIO" + "\\", "manga"], [r"D:\AIO", "x" + "\\"],
              ["rel", "..", "b"], [r"D:\AIO\manga", ".", "Ch 1.cbz"], ["", "a"], [r"C:\a\\b", "c"],
              [r"D:\AIO\manga", "Solo Leveling", "Solo Leveling Ch 1-50.pdf"]]


@pytest.mark.parametrize("win", [True, False])
def test_path_join_matches_node(win):
    api = "require('path').win32" if win else "require('path').posix"
    want = _node(f"a.map(p => {api}.join(...p))", JOIN_CASES)
    assert [js.path_join(*p, win=win) for p in JOIN_CASES] == want


ABS_CASES = [r"D:\AIO", "D:/AIO", r"\AIO", "/AIO", "D:AIO", "manga", "", r"\\server\share", "1:/x", "C:"]


@pytest.mark.parametrize("win", [True, False])
def test_is_absolute_matches_node(win):
    api = "require('path').win32" if win else "require('path').posix"
    assert [js.is_absolute(p, win=win) for p in ABS_CASES] == _node(f"a.map(p => {api}.isAbsolute(p))", ABS_CASES)


def test_extname_matches_node():
    names = [".hidden", "a.b.CBZ", "noext", "a.", "Ch.005.5 - Title.cbz", "..x"]
    assert [js.extname(n) for n in names] == _node("a.map(n => require('path').extname(n))", names)


@pytest.mark.parametrize("raw,ok", [
    (b'{"a": 1}', True), (b'\xef\xbb\xbf{"a": 1}', False), (b'{"a": NaN}', False),
    (b'{"a": Infinity}', False), (b'{"t": "caf\xe9"}', True), (b"", False), (b"[1,]", False),
])
def test_json_parse_file_matches_node(tmp_path, raw, ok):
    f = tmp_path / "m.json"
    f.write_bytes(raw)
    node = _node("(() => { try { return [true, JSON.parse(require('fs').readFileSync(a, 'utf8'))] } "
                 "catch { return [false, null] } })()", str(f))
    try:
        got = [True, js.json_parse_file(str(f))]
    except ValueError:
        got = [False, None]
    assert got == node and got[0] is ok


def test_scrub_text_lone_surrogate():
    assert js.scrub_text("abc") == "abc"
    s = js.scrub_text("a\ud800b")
    s.encode("utf-8")
    assert s == "a\ufffd\ufffd\ufffdb"
