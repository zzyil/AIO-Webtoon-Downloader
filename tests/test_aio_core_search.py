"""P3 S5: cross-site search in the app core (aio_core/search.py).

Two kinds of proof:
- ORACLE: the original JavaScript at git 1d8e8b5 (tests/js/old_search.js runs
  searcher.js buildSearchArgs + its close handler, useSearch.js's option merge
  and foldSiteHealth, main.js's network cap, find-sources' _searchOptions) on
  the same cases as the Python port; argv, shown options, multi-source flag,
  health folds and error messages must be equal. Plus the line hygiene: what
  searcher.js logged vs what today's engine-host.js streams for the same bytes.
- SESSION: the Search tab's session and Device Sync's find op against the REAL
  engine scheduler (aio_core/engine.py) with a fake host whose processes end
  when the test says so: newest wins, cancel, lines, the done event and site
  health, persistence + interrupted restore, the sync lane's wait rule.
"""

from __future__ import annotations

import json
import random
import shutil
import subprocess
import threading
import time
from concurrent.futures import Future
from pathlib import Path

import pytest

from aio_core import search as S
from aio_core.engine import Engine

REPO = Path(__file__).resolve().parent.parent
HARNESS = REPO / "tests" / "js" / "old_search.js"
REV = "1d8e8b5"
NODE = shutil.which("node")


def _have_rev() -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"{REV}^{{commit}}"], cwd=REPO,
                          capture_output=True).returncode == 0


needs_oracle = pytest.mark.skipif(not NODE or not _have_rev(), reason=f"needs node and git {REV}")


def _num(v):
    """JSON numbers as one type: JS writes 1.2345678901234568e+20 as
    123456789012345680000, which Python reads back as an int."""
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, list):
        return [_num(x) for x in v]
    if isinstance(v, dict):
        return {k: _num(x) for k, x in v.items()}
    return v


def old_js(tmp, **payload) -> dict:
    out = subprocess.run([NODE, str(HARNESS)], input=json.dumps({"rev": REV, "tmp": str(tmp), **payload}),
                         capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert out.returncode == 0, out.stderr[-3000:]
    return json.loads(out.stdout)


# ── case generators (JSON values only: everything crosses IPC as JSON) ──

_VALUES = [None, True, False, 0, 1, 2, 2.5, -0.0, 1e21, 1.5e-7, 123456789012345680000.0, "", "en", "0", " x ",
           [], ["asura"], ["a", None, 3, True], {}, {"a": 1}]
_OPT_KEYS = ["searchLanguage", "searchTimeout", "searchMinMatch", "searchParallelism", "multiSourceQualityMin",
             "seededOnly", "multiSource", "collapseSplits", "disabledSites", "enableMlRating", "unknownKey"]
_LEVELS = ["high", "balanced", "low", "unlimited", "HIGH", "Low", None, 3, "weird", ""]


def _rand_opts(r: random.Random) -> dict:
    return {k: r.choice(_VALUES) for k in r.sample(_OPT_KEYS, r.randint(0, len(_OPT_KEYS)))}


def _rand_settings(r: random.Random) -> dict:
    s: dict = {}
    if r.random() < 0.7:
        s["collapseSplits"] = r.choice([True, False, None, 1, "true"])
    if r.random() < 0.7:
        s["disabledSites"] = r.choice([[], ["asura"], ["a", "b"], None, "asura", 0, ["x", None]])
    if r.random() < 0.8:
        s["networkLimit"] = r.choice(_LEVELS)
    if r.random() < 0.8:
        s["searchOpts"] = r.choice([None, "", 0, "str", [], [1, 2], {}, _rand_opts(r)])
    return s


HAND_TAB = [
    ({}, {}),
    ({"collapseSplits": True, "disabledSites": ["asura", "comix"], "networkLimit": "balanced"},
     {"searchLanguage": "en", "searchTimeout": 30, "seededOnly": True, "multiSource": True, "searchParallelism": 8}),
    ({"disabledSites": ["asura"]}, {"disabledSites": ["comix"]}),  # the callout's explicit list wins
    ({"networkLimit": "low"}, {"searchParallelism": None}),
    ({"networkLimit": "unlimited"}, {"searchParallelism": 0, "searchMinMatch": 0.8}),
    ({"collapseSplits": "true"}, {"collapseSplits": True}),  # the tab's own value wins
    ({}, {"enableMlRating": True, "multiSourceQualityMin": 0.55}),  # no ML flag any more
]


@needs_oracle
def test_tab_and_sync_argv_match_old_js(tmp_path):
    r = random.Random(5)
    tab = [{"query": "Frieren", "settings": s, "opts": o} for s, o in HAND_TAB]
    tab += [{"query": r.choice(["One Piece", "  spaced  ", "Ébc ～"]), "settings": _rand_settings(r),
             "opts": _rand_opts(r)} for _ in range(500)]
    sync = [{"query": "Bungo Stray Dogs", "settings": {}},
            {"query": "q", "settings": {"searchOpts": {"seededOnly": False, "searchTimeout": 30}, "collapseSplits": True,
                                        "disabledSites": ["asura"], "networkLimit": "high"}},
            {"query": "q", "settings": {"searchOpts": {"multiSource": True}}}]
    sync += [{"query": "x", "settings": _rand_settings(r)} for _ in range(500)]
    old = old_js(tmp_path, tab=tab, sync=sync)
    for c, want in zip(tab, old["tab"]):
        shown = S.tab_options(c["settings"], c["opts"])
        assert _num(shown) == _num(want["shown"]), c
        assert S.build_search_args(c["query"], S.tab_argv_options(c["settings"], shown)) == want["argv"], c
    for c, want in zip(sync, old["sync"]):
        opts = S.sync_options(c["settings"])
        assert S.build_search_args(c["query"], opts) == want["argv"], c
        assert (opts.get("multiSource") is True) == want["multiSource"], c


def _rand_health(r: random.Random) -> dict:
    sites = ["asura", "comix", "mangafire", "weebcentral", "mangapill"]
    health = []
    for site in r.sample(sites, r.randint(0, 3)):
        h = {"site": site, "status": r.choice(["slow", "down", "busy", None])}
        for k, pool in (("reason", ["timeout", "", None]), ("fanout_s", [1.5, 0, None]), ("probe_s", [2, None]),
                        ("display_name", ["Asura", "", None]), ("host", ["x.example", None])):
            if r.random() < 0.6:
                h[k] = r.choice(pool)
        health.append(h)
    if r.random() < 0.1:
        health.append({"status": "down"})  # no site: skipped
    res: dict = {"site_health": health} if r.random() < 0.9 else {}
    if r.random() < 0.8:
        res["tested_sites"] = r.sample(sites, r.randint(0, len(sites)))
    return res


def test_a_needed_check_is_no_strike():
    prev = {"a": {"strikes": 1}}
    got = S.fold_site_health(prev, {"site_health": [{"site": "a", "status": "needs_check"}], "tested_sites": []}, 5)
    assert got == prev


@needs_oracle
def test_site_health_fold_matches_old_js(tmp_path):
    r = random.Random(7)
    cases, chains = [], []
    for _ in range(60):  # chains of folds, each step fed the previous OLD output
        chains.append([_rand_health(r) for _ in range(r.randint(1, 8))])
    # One oracle call per step depth: prev comes from the old JS itself.
    prevs = [{} for _ in chains]
    for depth in range(max(len(c) for c in chains)):
        idx = [i for i, c in enumerate(chains) if depth < len(c)]
        cases = [{"prev": prevs[i], "result": chains[i][depth], "now": 1000 + depth} for i in idx]
        old = old_js(tmp_path, health=cases)["health"]
        for i, c, want in zip(idx, cases, old):
            got = S.fold_site_health(c["prev"], c["result"], c["now"])
            assert _num(got) == _num(want), (c, got, want)
            prevs[i] = want
    assert S.fold_site_health({"a": {"strikes": 1}}, {}, 5) == {"a": {"strikes": 1}}  # prev itself


CLOSE_CASES = [
    {"exitCode": 0, "signal": None, "stdout": '{"candidates": [{"title": "x"}]}'},
    {"exitCode": 0, "signal": None, "stdout": '﻿ {"candidates": []}\n'},
    {"exitCode": 0, "signal": None, "stdout": "[1, 2]"},
    {"exitCode": 0, "signal": None, "stdout": ""},
    {"exitCode": 0, "signal": None, "stdout": "  \n\t "},
    {"exitCode": 0, "signal": None, "stdout": "Traceback (most recent call last): " + "x" * 300},
    {"exitCode": 0, "signal": None, "stdout": "not json 🙂 " + "é" * 250},
    {"exitCode": 0, "signal": None, "stdout": '{"a": NaN}'},
    {"exitCode": 0, "signal": None, "stdout": '{"a": 1} trailing'},
    {"exitCode": 1, "signal": None, "stdout": '{"candidates": []}'},
    {"exitCode": 2, "signal": None, "stdout": ""},
    {"exitCode": None, "signal": "SIGTERM", "stdout": ""},
    {"exitCode": None, "signal": "SIGKILL", "stdout": ""},
    {"exitCode": 1, "signal": None, "stdout": "", "cancel": True},  # taskkill /f: code 1, no signal
]


@needs_oracle
def test_result_reading_matches_old_searcher(tmp_path):
    old = old_js(tmp_path, close=CLOSE_CASES)["close"]
    for c, want in zip(CLOSE_CASES, old):
        reply = {"exitCode": c["exitCode"], "signal": c["signal"], "cancelled": bool(c.get("cancel")),
                 "stdout": c["stdout"], "spawnError": None}
        status, result, error = S.read_result(reply)
        if want["ok"]:
            assert (status, result) == ("done", want["value"]), c
        else:
            assert error == want["error"], c
            assert (status == "cancelled") == want["cancelled"], c


@needs_oracle
def test_streamed_lines_match_old_searcher(tmp_path):
    cases = [
        {"query": "Frieren", "opts": {"seededOnly": True, "disabledSites": ["a", "b"]},
         "chunks": ["[*] Searching 22 sites for 'Frieren'...\n[*] Probing", " image quality\n",
                    "\x1b[33mwarn\x1b[39m colour\r\n", "\n\n", "[*] --auto-pick selected x\n",
                    "[!] Error: boom\n", "Playwright noise: Target page, context or browser has been closed\n",
                    "tail without newline"]},
        {"query": "한국어 query", "opts": {"searchTimeout": 2.5}, "chunks": ["ok line\n", "chapter alignment 3/4\n"]},
    ]
    for c in cases:
        c["argv"] = S.build_search_args(c["query"], c["opts"])
    old = old_js(tmp_path, lines=cases)["lines"]
    for c, pair in zip(cases, old):
        assert pair["old"][0]["line"].startswith("$ python -u aio-dl.py --search "), pair
        assert pair["now"] == pair["old"], c


def test_capped_parallelism_uses_the_shared_presets():
    from aio_core.argv import NETWORK_PRESETS
    assert S.capped_parallelism(9, "unlimited") == 9
    assert S.capped_parallelism(None, None) is None
    for lvl, p in NETWORK_PRESETS.items():
        assert S.capped_parallelism(9, lvl.upper()) == p["searchParallelism"]


# ── the session against the real scheduler ──

class FakeHost:
    """host.engine.exec / cancel: an exec stays open until finish() or a cancel."""

    def __init__(self):
        self.execs: dict = {}  # opId → (params, Future)
        self.lock = threading.Lock()
        self.cv = threading.Condition(self.lock)

    def request(self, method, params):
        f: Future = Future()
        if method == "host.engine.exec":
            with self.cv:
                self.execs[params["opId"]] = (params, f)
                self.cv.notify_all()
            return f
        if method == "host.engine.cancel":
            with self.lock:
                entry = self.execs.get(params["opId"])
            if entry and not entry[1].done():
                entry[1].set_result({"exitCode": 1, "signal": None, "cancelled": True, "stdout": ""})
            f.set_result({"ok": True})
            return f
        f.set_exception(RuntimeError(method))
        return f

    def wait_exec(self, n, timeout=5):
        end = time.time() + timeout
        with self.cv:
            while len(self.execs) < n:
                left = end - time.time()
                assert left > 0, f"only {len(self.execs)} execs"
                self.cv.wait(left)
        return list(self.execs.values())[n - 1][0]

    def finish(self, op_id, reply):
        self.execs[op_id][1].set_result({"exitCode": 0, "signal": None, "cancelled": False, **reply})


class Events:
    def __init__(self):
        self.items: list = []
        self.cv = threading.Condition()

    def __call__(self, method, params):
        with self.cv:
            self.items.append((method, json.loads(json.dumps(params))))
            self.cv.notify_all()

    def of(self, method, kind=None):
        with self.cv:
            return [p for m, p in self.items if m == method and (kind is None or p.get("kind") == kind)]

    def wait(self, pred, timeout=5):
        end = time.time() + timeout
        with self.cv:
            while not pred(self):
                left = end - time.time()
                if left <= 0:
                    raise AssertionError(f"timed out; events: {self.items}")
                self.cv.wait(left)


@pytest.fixture
def rig(tmp_path):
    host, ev = FakeHost(), Events()
    engine = Engine(host.request)
    stored = {"collapseSplits": True, "disabledSites": ["asura"], "networkLimit": "low",
              "searchOpts": {"multiSource": True, "searchTimeout": 30}}
    svc = S.Search(str(tmp_path), engine, lambda: stored, ev)
    svc.adopted("session-1")
    svc.methods()["core.search.state"]({}).result(5)  # adopt has run
    yield host, ev, svc, engine, stored
    svc.stop()
    engine.stop()


def call(svc, method, **p):
    r = svc.methods()[method](p)
    return r.result(5) if isinstance(r, Future) else r


def test_search_runs_streams_and_finishes(rig, tmp_path):
    host, ev, svc, engine, _ = rig
    sid = call(svc, "core.search.start", query="Frieren", opts={"seededOnly": True})["searchId"]
    params = host.wait_exec(1)
    assert params["kind"] == "search" and params["owner"] == "search-tab" and params["stream"] is True
    assert params["argv"] == ["--search", "Frieren", "--search-json", "--search-parallelism", "2", "--seeded-only",
                              "--collapse-splits", "--disable-sites", "asura"]
    started = ev.of("search.progress", "started")[0]
    assert started["opts"] == {"collapseSplits": True, "disabledSites": ["asura"], "seededOnly": True}
    engine.lines({"opId": params["opId"], "lines": [{"line": "$ python …", "level": "info"},
                                                    {"line": "[*] Searching", "level": "info"}]})
    ev.wait(lambda e: e.of("search.progress", "lines"))
    result = {"candidates": [{"title": "F"}], "site_health": [{"site": "comix", "status": "down"}],
              "tested_sites": ["comix", "mangafire"]}
    host.finish(params["opId"], {"stdout": json.dumps(result)})
    ev.wait(lambda e: e.of("search.progress", "done"))
    done = ev.of("search.progress", "done")[0]
    assert done["searchId"] == sid and done["status"] == "done" and done["results"] == result
    assert done["siteHealth"]["comix"]["strikes"] == 2
    snap = call(svc, "core.search.state")
    assert snap["search"]["status"] == "done" and [l["line"] for l in snap["logs"]] == ["$ python …", "[*] Searching"]
    seqs = [p["seq"] for m, p in ev.items if m == "search.progress"]
    assert seqs == sorted(seqs) and snap["seq"] == seqs[-1]


def test_non_json_stdout_is_an_error(rig):
    host, ev, svc, _, _ = rig
    call(svc, "core.search.start", query="q", opts={})
    params = host.wait_exec(1)
    host.finish(params["opId"], {"stdout": "log\n{\"candidates\": []}"})
    ev.wait(lambda e: e.of("search.progress", "done"))
    done = ev.of("search.progress", "done")[0]
    assert done["status"] == "error" and done["error"].startswith("Search produced non-JSON stdout (")


def test_newest_search_wins(rig):
    host, ev, svc, _, _ = rig
    a = call(svc, "core.search.start", query="old", opts={})["searchId"]
    pa = host.wait_exec(1)
    b = call(svc, "core.search.start", query="new", opts={})["searchId"]
    pb = host.wait_exec(2)  # granted once the old one's cancel reply lands
    assert host.execs[pa["opId"]][1].result(5)["cancelled"] is True
    ev.wait(lambda e: e.of("search.progress", "started")[-1]["searchId"] == b)
    host.finish(pb["opId"], {"stdout": '{"candidates": []}'})
    ev.wait(lambda e: e.of("search.progress", "done"))
    dones = ev.of("search.progress", "done")
    assert [d["searchId"] for d in dones] == [b], "the replaced search reports nothing"
    assert a != b


def test_cancel_and_clear_logs(rig):
    host, ev, svc, _, _ = rig
    call(svc, "core.search.start", query="q", opts={})
    host.wait_exec(1)
    assert call(svc, "core.search.cancel") == {"ok": True, "wasRunning": True}
    ev.wait(lambda e: e.of("search.progress", "done"))
    assert ev.of("search.progress", "done")[0]["status"] == "cancelled"
    assert ev.of("search.progress", "done")[0]["error"] == "Search cancelled"
    assert call(svc, "core.search.cancel") == {"ok": True, "wasRunning": False}
    call(svc, "core.search.clearLogs")
    assert ev.of("search.progress", "logsCleared") and call(svc, "core.search.state")["logs"] == []


def test_restart_restores_an_interrupted_search(rig, tmp_path):
    host, ev, svc, _, _ = rig
    sid = call(svc, "core.search.start", query="q", opts={})["searchId"]
    host.wait_exec(1)
    svc._ex.submit(svc._write).result(5)  # what a debounced write would have left
    # A second core of the same app session (the first one's process died with it).
    host2, ev2 = FakeHost(), Events()
    eng2 = Engine(host2.request)
    svc2 = S.Search(str(tmp_path), eng2, lambda: {}, ev2)
    try:
        svc2.adopted("session-1")
        ev2.wait(lambda e: e.of("search.progress", "snapshot"))
        snap = ev2.of("search.progress", "snapshot")[0]["snapshot"]
        assert snap["search"]["searchId"] == sid and snap["search"]["status"] == "error"
        assert snap["search"]["interrupted"] is True and "interrupted" in snap["search"]["error"]
        nxt = call(svc2, "core.search.start", query="again", opts={})["searchId"]
        assert int(nxt.split("_")[1]) > int(sid.split("_")[1]), "ids never repeat in an app session"
    finally:
        svc2.stop()
        eng2.stop()
    # A new app session starts empty.
    svc3 = S.Search(str(tmp_path), eng2, lambda: {}, Events())
    svc3.adopted("session-2")
    assert call(svc3, "core.search.state")["search"]["status"] == "idle"
    svc3.stop()


def test_sync_find_waits_for_the_tab_search_and_reports(rig):
    host, ev, svc, engine, _ = rig
    call(svc, "core.search.start", query="tab", opts={})
    tab = host.wait_exec(1)
    assert call(svc, "core.search.find", opId="f1", query="Sync Q") == {"accepted": True}
    time.sleep(0.2)
    assert len(host.execs) == 1, "a Device Sync search waits while a Search-tab search exists"
    host.finish(tab["opId"], {"stdout": '{"candidates": []}'})
    find = host.wait_exec(2)
    assert find["owner"] == "sync" and find["stream"] is False
    assert find["argv"] == S.build_search_args("Sync Q", S.sync_options(rig[4]))
    host.finish(find["opId"], {"stdout": '{"candidates": [1]}'})
    ev.wait(lambda e: e.of("search.found"))
    assert ev.of("search.found")[0] == {"opId": "f1", "ok": True, "result": {"candidates": [1]}, "multiSource": True}


def test_sync_find_waits_for_a_sweep_and_cancels(rig):
    host, ev, svc, engine, _ = rig
    engine.set_flag("sweep_active", True)
    call(svc, "core.search.find", opId="f2", query="q")
    time.sleep(0.2)
    assert not host.execs
    call(svc, "core.search.cancelFind")
    ev.wait(lambda e: e.of("search.found"))
    assert ev.of("search.found")[0] == {"opId": "f2", "ok": False, "cancelled": True, "error": "Search cancelled"}


def test_sync_argv_is_find_sources_rule(rig):
    _, _, _, _, stored = rig
    assert S.build_search_args("Sync Q", S.sync_options(stored)) == [
        "--search", "Sync Q", "--search-json", "--search-timeout", "30", "--search-parallelism", "2",
        "--seeded-only", "--multi-source", "--collapse-splits", "--disable-sites", "asura"]


def test_bad_queries_are_refused(rig):
    _, _, svc, _, _ = rig
    for q in (None, "", "   ", 5):
        with pytest.raises(ValueError):
            call(svc, "core.search.start", query=q, opts={})
        with pytest.raises(ValueError):
            call(svc, "core.search.find", opId="x", query=q)
