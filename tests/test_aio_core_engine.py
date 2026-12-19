"""aio_core/engine.py (scheduler) and aio_core/ops.py (its first users).

The model tests are spec tables: each drives EngineModel's inputs and checks
the effects it returns ("exec" / "cancel" / "done"). The actor and ops tests
use a fake host that records host.engine.exec calls and answers them when the
test says so.
"""

from __future__ import annotations

import sys
import threading
from concurrent.futures import Future

import pytest

from aio_core.engine import Engine, EngineModel, Op, last_json_line
from aio_core.ops import EngineOps


def op(i, lane="interactive", kind="list", owner="o", site=None):
    return Op(op_id=str(i), lane=lane, kind=kind, owner=owner, argv=[], site=site)


def execs(effects):
    return [e[1].op_id for e in effects if e[0] == "exec"]


def kinds(effects):
    return [(e[0], e[1].op_id) for e in effects]


OK = {"exitCode": 0}


def test_interactive_lane_runs_four_then_queues():
    m = EngineModel()
    started = []
    for i in range(5):
        started += execs(m.submit(op(i)))
    assert started == ["0", "1", "2", "3"]
    assert kinds(m.finished("1", OK)) == [("done", "1"), ("exec", "4")]


def test_search_tab_newest_wins_per_owner():
    m = EngineModel()
    assert execs(m.submit(op("a", lane="search-tab", kind="search", owner="tab"))) == ["a"]
    # b replaces a: a running → cancel; b waits for the lane (limit 1).
    assert kinds(m.submit(op("b", lane="search-tab", kind="search", owner="tab"))) == [("cancel", "a")]
    # c replaces the still-queued b at once (b never runs) and cancels nothing twice.
    eff = m.submit(op("c", lane="search-tab", kind="search", owner="tab"))
    assert kinds(eff) == [("done", "b")] and eff[0][2]["cancelled"] is True
    assert kinds(m.finished("a", {"exitCode": 1})) == [("done", "a"), ("exec", "c")]
    # Another owner's search is not touched.
    assert kinds(m.submit(op("d", lane="search-tab", kind="search", owner="other"))) == []


def test_profile_holds_serialize_login_and_comix_checks():
    m = EngineModel()
    assert execs(m.submit(op("login", lane="login", kind="login"))) == ["login"]
    assert execs(m.submit(op("cx", site="comix"))) == []  # waits on profile:comix
    assert execs(m.submit(op("mf", site="mangafire"))) == ["mf"]  # other profile: runs
    assert execs(m.submit(op("x", site="asura"))) == ["x"]
    assert m.waiting_for("cx") == "profile:comix"
    assert execs(m.finished("login", OK)) == ["cx"]
    # Searches take no hold.
    assert execs(m.submit(op("s", lane="search-tab", kind="search", site="comix"))) == ["s"]


def test_sweep_picker_spreads_sites_and_caps_profile_sites():
    m = EngineModel()
    m.set_limit("sweep", 4)
    jobs = [("1", "mangafire"), ("2", "mangafire"), ("3", "asura"), ("4", "asura"), ("5", "weeb")]
    started = []
    for i, site in jobs:
        started += execs(m.submit(op(i, lane="sweep", owner="sweep", site=site)))
    # Grants as jobs arrive: 1 (new site), 2 waits (mangafire: cap 1 + hold),
    # 3 (new site), 4 (asura under its cap, nothing fresher queued), 5 (4th slot).
    assert started == ["1", "3", "4", "5"]
    assert execs(m.submit(op("6", lane="sweep", owner="sweep", site="weeb"))) == []  # lane full
    m2 = EngineModel()
    m2.set_limit("sweep", 4)
    for i, site in jobs:  # all queued before any grant: the picker prefers unused sites
        m2.queued.append(op(i, lane="sweep", owner="sweep", site=site))
    assert execs(m2.pump()) == ["1", "3", "5", "4"]
    assert m2.waiting_for("2") == "profile:mangafire"
    assert execs(m2.finished("1", OK)) == ["2"]


def test_sync_search_waits_for_sweep_and_search_tab():
    m = EngineModel()
    m.set_flag("sweep_active", True)
    assert execs(m.submit(op("s", lane="sync-search", kind="search", owner="sync"))) == []
    assert m.waiting_for("s") == "sweep"
    assert execs(m.set_flag("sweep_active", False)) == ["s"]
    m.finished("s", OK)
    assert execs(m.submit(op("t", lane="search-tab", kind="search", owner="tab"))) == ["t"]
    assert execs(m.submit(op("s2", lane="sync-search", kind="search", owner="sync"))) == []
    assert m.waiting_for("s2") == "search"
    assert kinds(m.finished("t", OK)) == [("done", "t"), ("exec", "s2")]


def test_a_full_engine_grants_by_priority():
    m = EngineModel(capacity=1)
    assert execs(m.submit(op("busy"))) == ["busy"]
    m.submit(op("sw", lane="sweep", owner="sweep", site="a"))
    m.submit(op("sy", lane="sync-search", kind="search", owner="sync"))
    m.submit(op("ia"))
    assert m.waiting_for("ia") == "engine"
    order = []
    for prev in ("busy",):
        order += execs(m.finished(prev, OK))
    while m.running:
        order += execs(m.finished(next(iter(m.running)), OK))
    assert order == ["ia", "sw", "sy"]


def test_capacity_bounds_all_lanes_together_and_frees_on_the_processes_end():
    """Android runs two ops: a third waits whatever its lane, and a cancelled
    op keeps its place until its process is gone."""
    m = EngineModel(capacity=2)
    m.submit(op("sw1", lane="sweep", owner="sweep", site="a"))
    m.submit(op("sw2", lane="sweep", owner="sweep", site="b"))
    assert m.submit(op("tap")) == [] and m.waiting_for("tap") == "engine"
    assert kinds(m.cancel_owner("sweep")) == [("cancel", "sw1"), ("cancel", "sw2")]
    assert m.waiting_for("tap") == "engine"
    assert execs(m.finished("sw1", {"exitCode": None, "cancelled": True})) == ["tap"]


def test_cancel_queued_never_runs_and_cancel_owner_covers_both_states():
    m = EngineModel()
    m.set_limit("interactive", 1)
    m.submit(op("r", owner="sweep"))
    m.submit(op("q", owner="sweep"))
    m.submit(op("keep", owner="other"))
    eff = m.cancel_owner("sweep")
    assert ("done", "q") in kinds(eff) and ("cancel", "r") in kinds(eff)
    assert m.cancel("r") == []  # already requested: no second kill
    assert kinds(m.finished("r", {"exitCode": None, "cancelled": True})) == [("done", "r"), ("exec", "keep")]
    assert m.cancel("unknown") == []


# ── actor + ops with a fake host ──

class FakeHost:
    def __init__(self):
        self.calls = []  # (method, params, future)
        self.cv = threading.Condition()

    def request(self, method, params):
        f: Future = Future()
        with self.cv:
            self.calls.append((method, params, f))
            self.cv.notify_all()
        return f

    def wait_exec(self, n=1, timeout=5):
        with self.cv:
            assert self.cv.wait_for(lambda: len(self.execs()) >= n, timeout), self.calls
        return self.execs()

    def execs(self):
        return [(p, f) for m, p, f in self.calls if m == "host.engine.exec"]


class Events:
    def __init__(self):
        self.items = []
        self.cv = threading.Condition()

    def __call__(self, method, params):
        with self.cv:
            self.items.append((method, params))
            self.cv.notify_all()

    def wait(self, pred, timeout=5):
        with self.cv:
            assert self.cv.wait_for(lambda: pred(self.items), timeout), self.items
        return self.items


def test_actor_delivers_lines_before_completion_and_maps_host_refusal():
    host = FakeHost()
    eng = Engine(host.request)
    seen = []
    done = threading.Event()
    eng.submit(Op(op_id="s1", lane="search-tab", kind="search", owner="tab", argv=["--search", "x"], stream=True,
                  on_lines=lambda ls: seen.append(("lines", ls)),
                  on_done=lambda r: (seen.append(("done", r["exitCode"])), done.set())))
    (params, fut), = host.wait_exec()
    assert params["argv"] == ["--search", "x"] and params["stream"] is True
    eng.lines({"opId": "s1", "lines": [{"line": "a", "level": "info"}]})  # wire order: lines, then reply
    fut.set_result({"exitCode": 0, "stdout": "{}"})
    assert done.wait(5)
    assert seen == [("lines", [{"line": "a", "level": "info"}]), ("done", 0)]

    refused = threading.Event()
    got = {}
    eng.submit(Op(op_id="s2", lane="interactive", kind="caps", owner="x", argv=[],
                  on_done=lambda r: (got.update(r), refused.set())))
    host.wait_exec(2)[1][1].set_exception(RuntimeError("the app is quitting"))
    assert refused.wait(5) and got["spawnError"] == "the app is quitting" and got["stdout"] == ""
    eng.stop()


def test_site_capabilities_one_run_shared_then_cached_failures_retry():
    host, ev = FakeHost(), Events()
    eng = Engine(host.request)
    ops = EngineOps(eng, ev, lambda: "C:/nowhere", LeaseDownloads()).methods()
    assert ops["core.sites.capabilities"]({"opId": "a"}) == {"accepted": True}
    (_, fut), = host.wait_exec()
    ops["core.sites.capabilities"]({"opId": "b"})  # joins the running one
    fut.set_result({"exitCode": 1, "stdout": ""})
    items = ev.wait(lambda it: len(it) == 2)
    assert {p["opId"] for _, p in items} == {"a", "b"}
    assert all(p["ok"] and p["result"] == {"ok": False, "error": "site-capabilities exited 1"} for _, p in items)
    # Not cached: the next ask runs again, and its success is cached.
    ops["core.sites.capabilities"]({"opId": "c"})
    host.wait_exec(2)[1][1].set_result({"exitCode": 0, "stdout": 'log line\n[{"name": "x"}]\n'})
    ev.wait(lambda it: len(it) == 3)
    ops["core.sites.capabilities"]({"opId": "d"})
    items = ev.wait(lambda it: len(it) == 4)
    assert items[-1][1]["result"] == {"ok": True, "sites": [{"name": "x"}]}
    assert len(host.execs()) == 2
    eng.stop()


def test_comix_login_reports_like_main_did():
    host, ev = FakeHost(), Events()
    eng = Engine(host.request)
    ops = EngineOps(eng, ev, lambda: "C:/nowhere", LeaseDownloads()).methods()
    ops["core.comix.login"]({"opId": "l1"})
    (params, fut), = host.wait_exec()
    assert params["argv"] == ["--comix-login"] and params["timeoutMs"] == 330_000
    fut.set_result({"exitCode": None, "timedOut": True})
    items = ev.wait(lambda it: it)
    assert items[0][1] == {"opId": "l1", "ok": True, "result": {"ok": False, "reason": "Timed out after 330 seconds"}}
    eng.stop()


def test_metadata_refuses_files_outside_the_library(tmp_path, monkeypatch):
    monkeypatch.delenv("AIO_OUTPUT_DIR", raising=False)
    lib = tmp_path / "manga" / "S"
    lib.mkdir(parents=True)
    book = lib / "S Ch 1.cbz"
    book.write_bytes(b"x")
    outside = tmp_path / "other.cbz"
    outside.write_bytes(b"x")
    host, ev = FakeHost(), Events()
    eng = Engine(host.request)
    dl = LeaseDownloads()
    ops = EngineOps(eng, ev, lambda: str(tmp_path), dl).methods()
    with pytest.raises(ValueError, match="not inside the library"):
        ops["core.metadata.read"]({"opId": "m0", "filePath": str(outside)})
    with pytest.raises(ValueError, match="not inside the library"):
        ops["core.metadata.read"]({"opId": "m0", "filePath": str(lib / ".." / ".." / "other.cbz")})
    ops["core.metadata.update"]({"opId": "m1", "filePath": str(book), "data": {"title": "T"}, "coverPath": None})
    (params, fut), = host.wait_exec()
    assert params["script"] == "metadata" and params["argv"] == ["update", str(book)]
    assert params["stdin"] == '{"title": "T"}'
    fut.set_result({"exitCode": 1, "stderrTail": "Traceback: boom"})
    items = ev.wait(lambda it: len(it) == 2)
    assert items[0] == ("library.changed", {"reason": "metadata"})
    assert items[1][1] == {"opId": "m1", "ok": False, "error": "Traceback: boom"}
    assert dl.calls == [("acquire", [str(lib)], "editing metadata"), ("release", "lease1")]
    eng.stop()


def test_a_metadata_update_holds_the_folder_lease_until_just_before_its_answer(tmp_path, monkeypatch):
    """Desktop: the edit runs in its own process, so the core holds the lease
    across it. Released before ops.done: the renderer asks for the next file of
    the series on that answer (LibraryTab.jsx handleSave)."""
    monkeypatch.delenv("AIO_OUTPUT_DIR", raising=False)
    book = tmp_path / "manga" / "S" / "S Ch 1.cbz"
    book.parent.mkdir(parents=True)
    book.write_bytes(b"x")
    host, ev, dl = FakeHost(), Events(), LeaseDownloads()
    eng = Engine(host.request)
    ops = EngineOps(eng, lambda m, p: (dl.calls.append((m, p.get("ok"))), ev(m, p)), lambda: str(tmp_path), dl).methods()
    call = {"filePath": str(book), "data": {"title": "T"}, "coverPath": None}

    dl.busy = "Some Series"
    ops["core.metadata.update"]({"opId": "m1", **call})
    items = ev.wait(lambda it: it)
    assert items[0][1]["ok"] is False and "a download is writing to this series (Some Series)" in items[0][1]["error"]
    assert host.execs() == []

    dl.busy, dl.calls = None, []
    ops["core.metadata.update"]({"opId": "m2", **call})
    (_params, fut), = host.wait_exec()
    assert dl.calls == [("acquire", [str(book.parent)], "editing metadata")]
    fut.set_result({"exitCode": 0, "stdout": '{"ok": true}'})
    ev.wait(lambda it: len(it) == 3)
    names = [c[0] for c in dl.calls]
    assert names.index("release") < names.index("ops.done")
    eng.stop()


def test_last_json_line_takes_the_last_parseable_line():
    assert last_json_line("x\n{bad\n{\"a\": 1}\nlog") == {"a": 1}
    assert last_json_line("[1]\n[2", "[") == [1]
    assert last_json_line("") is None


def test_front_submission_and_start_hook():
    """A two-run check's second listing goes ahead of waiting ops (it holds the
    place one job had), and on_start fires when an op is granted, never for one
    cancelled while queued (aio_core/updates.py: the sweep's "checking" row)."""
    m = EngineModel(limits={"interactive": 1, "search-tab": 1, "login": 1, "sweep": 1, "sync-search": 1})
    a, b, c = (Op(op_id=x, lane="sweep", kind="list", owner="sweep", argv=[]) for x in "abc")
    assert [e[1].op_id for e in m.submit(a) if e[0] == "exec"] == ["a"]
    m.submit(b)
    m.submit(c, front=True)
    assert [o.op_id for o in m.queued] == ["c", "b"]
    assert [e[1].op_id for e in m.finished("a", {}) if e[0] == "exec"] == ["c"]

    started = []
    host = Future()
    eng = Engine(lambda method, p: host if method == "host.engine.exec" else Future())
    try:
        eng.set_limit("interactive", 1)
        ops = [Op(op_id=x, lane="interactive", kind="caps", owner="o", argv=[],
                  on_start=lambda x=x: started.append(x)) for x in ("p", "q")]
        done = threading.Event()
        ops[1].on_done = lambda r: done.set()
        for op in ops:
            eng.submit(op)
        eng.cancel("q")
        assert done.wait(5)
        assert started == ["p"]
    finally:
        eng.stop()


# ── on_wait (engine.py "Waiting is visible") ──

def test_on_wait_fires_once_and_only_for_a_full_engine():
    calls = []

    def request(method, params):
        return Future()
    e = Engine(request, capacity=1)
    e.submit(op("busy"))
    waiting = op("w")
    waiting.on_wait = calls.append
    e.submit(waiting)
    e.call(lambda: None).result(5)
    assert calls == ["engine"]
    d = Engine(request)  # desktop: a lane limit is not "the engine"
    d.set_limit("interactive", 1)
    d.submit(op("x"))
    lane_wait = op("y")
    lane_wait.on_wait = calls.append
    d.submit(lane_wait)
    d.call(lambda: None).result(5)
    assert calls == ["engine"]
    e.stop()
    d.stop()


# ── metadata in this interpreter (Android; ops.py module header) ──

class LeaseDownloads:
    """Downloads' lease surface: refuses while `busy` names a running download."""

    def __init__(self):
        self.busy = None
        self.calls = []

    def acquire_lease(self, folders, urls, reason):
        self.calls.append(("acquire", list(folders), reason))
        if self.busy:
            return {"ok": False, "error": "download_running", "title": self.busy}
        return {"ok": True, "lease": "lease1"}

    def release_lease(self, lid):
        self.calls.append(("release", lid))


@pytest.fixture
def inproc_meta(tmp_path, monkeypatch):
    import types
    monkeypatch.delenv("AIO_OUTPUT_DIR", raising=False)
    lib = tmp_path / "manga" / "S"
    lib.mkdir(parents=True)
    book = lib / "S Ch 1.cbz"
    book.write_bytes(b"x")
    fake = types.SimpleNamespace(calls=[], gate=None)

    def read_metadata(path):
        fake.calls.append(("read", path))
        if fake.gate is not None:
            fake.gate.wait(10)
        return {"title": "Ünïcode", "pages": (1, 2)}

    def update_metadata(path, data, cover):
        fake.calls.append(("update", path, data, cover))
        if data.get("boom"):
            raise ValueError("bad archive")
    fake.read_metadata, fake.update_metadata = read_metadata, update_metadata
    monkeypatch.setitem(sys.modules, "metadata_editor", fake)
    host, ev, dl = FakeHost(), Events(), LeaseDownloads()
    eng = Engine(host.request, capacity=1)
    ops = EngineOps(eng, ev, lambda: str(tmp_path), downloads=dl, inproc_metadata=True)
    yield ops, ev, dl, fake, book, host
    eng.stop()


def test_inproc_metadata_read_needs_no_engine_and_round_trips_json(inproc_meta):
    ops, ev, _dl, fake, book, host = inproc_meta
    m = ops.methods()
    assert m["core.metadata.read"]({"opId": "r1", "filePath": str(book)}) == {"accepted": True}
    items = ev.wait(lambda it: it)
    assert items[0] == ("ops.done", {"opId": "r1", "ok": True, "result": {"title": "Ünïcode", "pages": [1, 2]}})
    assert host.execs() == [] and fake.calls == [("read", str(book))]


def test_inproc_metadata_update_takes_the_folder_lease(inproc_meta):
    ops, ev, dl, fake, book, _host = inproc_meta
    m = ops.methods()
    m["core.metadata.update"]({"opId": "u1", "filePath": str(book), "data": {"title": "T"}, "coverPath": None})
    items = ev.wait(lambda it: len(it) == 2)
    assert items[0] == ("ops.done", {"opId": "u1", "ok": True, "result": {"ok": True}})
    assert items[1] == ("library.changed", {"reason": "metadata"})
    assert fake.calls[-1] == ("update", str(book), {"title": "T"}, None)
    assert dl.calls == [("acquire", [str(book.parent)], "editing metadata"), ("release", "lease1")]
    # A failed rewrite: the error text, the lease still given back, the library re-planned.
    m["core.metadata.update"]({"opId": "u2", "filePath": str(book), "data": {"boom": 1}})
    items = ev.wait(lambda it: len(it) == 4)
    assert items[2] == ("ops.done", {"opId": "u2", "ok": False, "error": "ValueError: bad archive"})
    assert dl.calls[-1] == ("release", "lease1")
    # Refused while a download writes into the folder: nothing is touched.
    dl.busy = "Some Series"
    n = len(fake.calls)
    m["core.metadata.update"]({"opId": "u3", "filePath": str(book), "data": {"title": "T"}})
    items = ev.wait(lambda it: len(it) == 6)
    assert items[4][1]["ok"] is False and "a download is writing to this series (Some Series)" in items[4][1]["error"]
    assert len(fake.calls) == n


def test_inproc_metadata_read_times_out_once(inproc_meta, monkeypatch):
    import aio_core.ops as ops_mod
    ops, ev, _dl, fake, book, _host = inproc_meta
    monkeypatch.setattr(ops_mod, "METADATA_READ_TIMEOUT_MS", 100)
    fake.gate = threading.Event()
    ops.methods()["core.metadata.read"]({"opId": "r1", "filePath": str(book)})
    items = ev.wait(lambda it: it)
    assert items[0][1] == {"opId": "r1", "ok": False, "error": "Timed out after 0 seconds"}
    fake.gate.set()
    import time as _t
    _t.sleep(0.1)
    assert len(ev.wait(lambda it: it)) == 1  # the late result is not a second answer


def test_inproc_metadata_refuses_new_calls_while_one_is_overdue(inproc_meta, monkeypatch):
    """One metadata thread: a call stuck past its timeout must not leave the
    next one (an update has no timeout) waiting behind it forever."""
    import aio_core.ops as ops_mod
    ops, ev, _dl, fake, book, _host = inproc_meta
    monkeypatch.setattr(ops_mod, "METADATA_READ_TIMEOUT_MS", 100)
    fake.gate = threading.Event()
    m = ops.methods()
    m["core.metadata.read"]({"opId": "r1", "filePath": str(book)})
    ev.wait(lambda it: it)
    m["core.metadata.update"]({"opId": "u1", "filePath": str(book), "data": {"title": "T"}, "coverPath": None})
    items = ev.wait(lambda it: len(it) >= 2)
    assert items[1][1]["opId"] == "u1" and items[1][1]["ok"] is False and "still busy" in items[1][1]["error"]
    fake.gate.set()
    import time as _t
    end = _t.monotonic() + 5
    while ops._meta_overdue and _t.monotonic() < end:  # the stuck call returns
        _t.sleep(0.01)
    m["core.metadata.read"]({"opId": "r2", "filePath": str(book)})  # unstuck: works again
    items = ev.wait(lambda it: any(i[1].get("opId") == "r2" for i in it))
    assert [i[1] for i in items if i[1].get("opId") == "r2"][0]["ok"] is True


def test_inproc_metadata_calls_waiting_behind_a_stuck_one_are_all_answered(inproc_meta, monkeypatch):
    """Submitted while the first call runs but before it is overdue: a read and
    an update wait behind it. When it goes overdue both are answered at once,
    and neither runs later (the file is never touched by a call the user was
    told failed)."""
    import aio_core.ops as ops_mod
    ops, ev, _dl, fake, book, _host = inproc_meta
    monkeypatch.setattr(ops_mod, "METADATA_READ_TIMEOUT_MS", 300)
    fake.gate = threading.Event()
    m = ops.methods()
    m["core.metadata.read"]({"opId": "r1", "filePath": str(book)})
    m["core.metadata.read"]({"opId": "r2", "filePath": str(book)})
    m["core.metadata.update"]({"opId": "u1", "filePath": str(book), "data": {"title": "T"}, "coverPath": None})
    items = ev.wait(lambda it: {i[1].get("opId") for i in it if i[0] == "ops.done"} >= {"r1", "r2", "u1"})
    done = {i[1]["opId"]: i[1] for i in items if i[0] == "ops.done"}
    assert done["r1"]["ok"] is False and "Timed out" in done["r1"]["error"]
    assert done["r2"]["ok"] is False and done["u1"]["ok"] is False
    assert "still busy" in done["u1"]["error"]
    n = len(fake.calls)
    fake.gate.set()
    import time as _t
    _t.sleep(0.3)
    assert len(fake.calls) == n  # the answered waiters were skipped, not run late
    assert len([i for i in ev.wait(lambda it: it) if i[0] == "ops.done"]) == 3  # one answer each
