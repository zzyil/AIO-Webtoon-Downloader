"""aio_core/transport_inproc.py: the Android transport (plan
sync-temp/plans/android-shared-ui.md §16.1-16.2), driven the way the Kotlin
host drives it, with a Python stand-in for the port.

Covers: the outbox's rules per page state (no page / shown / hidden) and per
channel policy; that a reply only reaches the page generation that asked; the
handshake and its held adopt; the renderer's core allow-list; a library scan
whose host.collate goes out through the port and comes back through
host_reply; the library folder setting; engine jobs through hosts/proc_engine.py
with scripted engine processes: progress and the end reaching the page, the
host's Stop, a search beside a download and two ops at most, the
foreground-service state (hosts/activity.py) and the 6-hour-limit pause and its
lift. The real Android spawner behind the same port:
tests/test_aio_core_android_spawner.py.
"""

from __future__ import annotations

import json
import os
import threading
import time

import pytest

from aio_core import PROTOCOL_VERSION, contract
from aio_core import transport_inproc as T
from aio_core.hosts.proc_engine import EVENT_MARK
from tests.test_aio_core_proc_engine import FakeSpawner


# ── outbox ──

def _outbox():
    sent: list[dict] = []
    return T.Outbox(lambda gen, line: sent.append({**json.loads(line), "_gen": gen})), sent


def _strip(sent):
    return [{k: v for k, v in m.items() if k != "_gen"} for m in sent]


def _chan(sent):
    return [m["channel"] if m["t"] == "event" else f"reply:{m['id']}" for m in sent]


def test_no_page_drops_events_and_a_new_page_starts_clean():
    ob, sent = _outbox()
    ob.set_visible(True)
    ob.event("downloads-changed", [{"seq": 1}])
    assert sent == [] and ob.queued() == 0
    ob.page_opened(3)
    ob.event("downloads-changed", [{"seq": 2}])
    assert sent == [{"t": "event", "channel": "downloads-changed", "args": [{"seq": 2}], "_gen": 3}]
    with pytest.raises(ValueError):
        ob.page_opened(0)


def test_hidden_page_coalesces_by_policy_and_flushes_in_order():
    ob, sent = _outbox()
    ob.page_opened(1)
    for i in range(5):
        ob.event("downloads-changed", [{"seq": i}])
        ob.event("download-progress", [{"downloadId": "a", "rev": i}])
    ob.event("download-progress", [{"downloadId": "b", "rev": 0}])
    ob.event("aio:op-done", [{"opId": "x", "ok": True}])
    ob.event("update-check-progress", [{"kind": "completed", "n": 1}])
    ob.event("download-complete", [{"downloadId": "a"}])
    ob.event("downloads-changed", [{"seq": 9}])
    assert sent == []
    ob.set_visible(True)
    # One per coalesced key, each at the position of its NEWEST update; nothing else lost.
    assert _chan(sent) == ["download-progress", "download-progress", "aio:op-done", "update-check-progress",
                           "download-complete", "downloads-changed"]
    assert sent[0]["args"] == [{"downloadId": "a", "rev": 4}] and sent[-1]["args"] == [{"seq": 9}]
    assert ob.queued() == 0
    ob.event("download-log", [{"line": "live"}])
    assert sent[-1]["channel"] == "download-log"  # shown again: straight through


def test_hidden_log_lines_keep_the_newest_and_a_resync_brings_back_the_rest():
    ob, sent = _outbox()
    ob.page_opened(1)
    n = T.RING_CHANNELS["download-log"]
    for i in range(n):
        ob.event("download-log", [{"line": i}])
    ob.set_visible(True)
    # All fit: delivered, nothing to re-read.
    assert [m["args"][0]["line"] for m in sent] == list(range(n)) and "aio:resync" not in _chan(sent)
    sent.clear()
    ob.set_visible(False)
    for i in range(n + 50):
        ob.event("download-log", [{"line": i}])
    ob.set_visible(True)
    assert [m["args"][0]["line"] for m in sent if m["channel"] == "download-log"] == list(range(50, n + 50))
    # The 50 that went are in the core's log (core.runs.logTail): the page re-reads it.
    assert _chan(sent)[-1] == "aio:resync"


def test_delta_overflow_asks_the_page_to_resync_and_never_drops_a_waiter():
    ob, sent = _outbox()
    ob.page_opened(1)
    ob.event("aio:op-done", [{"opId": "first"}])
    for i in range(T.DELTA_CAP + 10):
        ob.event("search-progress", [{"i": i}])
    ob.event("download-complete", [{"downloadId": "z"}])
    ob.set_visible(True)
    kinds = _chan(sent)
    assert kinds[0] == "aio:op-done" and kinds[-2:] == ["download-complete", "aio:resync"]
    assert kinds.count("search-progress") == T.DELTA_CAP and sent[1]["args"] == [{"i": 10}]
    assert _strip(sent)[-1] == {"t": "event", "channel": "aio:resync", "args": []}
    sent.clear()
    ob.set_visible(False)
    ob.event("search-progress", [{"i": 1}])
    ob.set_visible(True)
    assert _chan(sent) == ["search-progress"]  # the flag does not outlive its flush


def test_reply_only_reaches_the_page_that_asked_even_while_hidden():
    ob, sent = _outbox()
    g1, g2 = 1, 2
    ob.page_opened(g1)
    ob.reply(g1, 7, True, {"v": 1})
    ob.event("downloads-changed", [{"seq": 1}])
    ob.page_opened(g2)  # reload: what waited for the old page is gone
    ob.reply(g1, 8, True, "late")
    ob.reply(g2, 1, False, error="nope")
    ob.set_visible(True)
    assert sent == [{"t": "reply", "id": 7, "ok": True, "value": {"v": 1}, "_gen": 1},
                    {"t": "reply", "id": 1, "ok": False, "error": "nope", "_gen": 2}]
    ob.page_closed(g1)  # a stale close (the old WebView's death) leaves the new page alone
    assert ob.page == g2
    ob.page_closed()
    ob.reply(g2, 2, True, 1)
    assert len(sent) == 2


def test_every_android_event_channel_is_accepted_and_unknown_ones_are_refused():
    ob, _sent = _outbox()
    ob.page_opened(1)
    for e in contract.renderer_events("android"):
        ob.event(e.channel, [])
    with pytest.raises(ValueError):
        ob.event("sync-event", [{}])  # desktop only
    # A policy names only channels Android has (a renamed channel would silently fall to "delta").
    named = set(T.LATEST_CHANNELS) | set(T.RING_CHANNELS) | set(T.KEEP_CHANNELS) | {T.RESYNC_CHANNEL}
    assert named <= T._ANDROID_EVENT_CHANNELS, named - T._ANDROID_EVENT_CHANNELS


# ── connection ──

class Port:
    """The Kotlin port: every method only enqueues (CoreHost.Port)."""

    def __init__(self):
        self.page: list[dict] = []
        self.host: list[tuple] = []
        self.activities: list[dict] = []
        self.finished: list[dict] = []
        self.prepared = 0
        self.gen = 1  # the page generation these tests open
        self.cv = threading.Condition()

    def activity(self, state_json):
        with self.cv:
            self.activities.append(json.loads(state_json))
            self.cv.notify_all()

    def runFinished(self, notice_json):  # noqa: N802
        with self.cv:
            self.finished.append(json.loads(notice_json))
            self.cv.notify_all()

    def prepareImages(self):  # noqa: N802
        self.prepared += 1

    def toPage(self, gen, line):  # noqa: N802 - the Kotlin method's name
        with self.cv:
            assert gen == self.gen, (gen, self.gen)
            self.page.append(json.loads(line))
            self.cv.notify_all()

    def hostRequest(self, rid, method, params_json):  # noqa: N802
        with self.cv:
            self.host.append((rid, method, json.loads(params_json)))
            self.cv.notify_all()

    def wait(self, pred, timeout=20):
        with self.cv:
            assert self.cv.wait_for(lambda: pred(self), timeout), (self.page, self.host)


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.delenv("AIO_OUTPUT_DIR", raising=False)
    port = Port()
    cfg = {"dataDir": str(tmp_path / "core"), "workDir": str(tmp_path / "work"),
           "defaultLibraryDir": str(tmp_path / "ext" / "manga")}
    c = T.start(json.dumps(cfg), port)
    yield c, port, tmp_path
    c.service.methods["core.shutdown"]({})
    monkeypatch.delenv("AIO_OUTPUT_DIR", raising=False)


def _invoke(c, gen, pid, method, params=None, channel="aio:core"):
    c.page_invoke(gen, json.dumps({"t": "invoke", "id": pid, "channel": channel,
                                   "args": [{"method": method, "params": params or {}}]}))


def _reply(port, pid):
    port.wait(lambda p: any(m["t"] == "reply" and m["id"] == pid for m in p.page))
    return next(m for m in port.page if m["t"] == "reply" and m["id"] == pid)


def test_boot_refuses_another_contract_and_adopts_held(conn):
    c, port, tmp = conn
    with pytest.raises(ValueError, match="does not match"):
        c.boot("0000000000000000", PROTOCOL_VERSION)
    assert json.loads(c.boot(contract.contract_hash(), PROTOCOL_VERSION))["ok"] is True
    assert c.service.downloads.model.held and c.service.downloads.working_dir() == str(tmp / "work")
    assert os.path.isdir(tmp / "work") and os.path.isdir(tmp / "ext" / "manga")
    assert json.loads(c.activity_started()) == {"ok": True, "liftedTimeoutPause": False}
    assert not c.service.downloads.model.held and c.outbox.visible
    assert c.activity_started()  # again: the hold is not released twice


def test_page_calls_only_the_renderers_core_methods(conn):
    c, port, _tmp = conn
    c.boot(contract.contract_hash(), PROTOCOL_VERSION)
    gen = 1
    c.page_opened(gen)
    c.set_visible(True)
    _invoke(c, gen, 1, "core.history.list")
    assert _reply(port, 1) == {"t": "reply", "id": 1, "ok": True, "value": []}
    for pid, method, channel in ((2, "core.settings.save", "aio:core"), (3, "core.runs.adopt", "aio:core"),
                                 (4, "core.history.list", "get-settings"), (5, None, "aio:core")):
        _invoke(c, gen, pid, method, channel=channel)
        r = _reply(port, pid)
        assert r["ok"] is False and "may not call" in r["error"], r
    _invoke(c, gen, 6, "core.library.delete", {"folderPath": 5})  # the core's own refusal comes back as an error or {ok:false}
    r = _reply(port, 6)
    assert r["ok"] is False or r["value"].get("ok") is False
    c.page_invoke(gen, "not json")  # nothing to answer, nothing raised
    c.page_invoke(gen, "[1]")


def test_scan_asks_the_host_to_collate_and_answers_the_page(conn):
    c, port, tmp = conn
    lib = tmp / "ext" / "manga"
    for name in ("Beta", "alpha"):
        (lib / name).mkdir(parents=True)
        (lib / name / f"{name} Ch.1.cbz").write_bytes(b"PK\x05\x06" + b"\0" * 18)
    c.boot(contract.contract_hash(), PROTOCOL_VERSION)
    gen = 1
    c.page_opened(gen)
    c.set_visible(True)
    _invoke(c, gen, "scan-1", "core.library.scan")
    answered = 0
    for _ in range(50):  # every collate the scan needs, each answered the way Kotlin does
        port.wait(lambda p: len(p.host) > answered or any(m["t"] == "reply" for m in p.page))
        if any(m["t"] == "reply" for m in port.page):
            break
        rid, method, params = port.host[answered]
        answered += 1
        assert method == "host.collate"
        ranks = []
        for g in params["groups"]:
            order = {s: i for i, s in enumerate(sorted(set(g["strings"]), key=str.casefold))}
            ranks.append([order[s] for s in g["strings"]])
        c.host_reply(rid, True, json.dumps(ranks))
    r = _reply(port, "scan-1")
    assert r["ok"] is True and [e["title"] for e in r["value"]] == ["alpha", "Beta"], r
    assert answered >= 1


def test_a_failed_host_method_fails_the_call_not_the_core(conn):
    c, port, tmp = conn
    (tmp / "ext" / "manga" / "S").mkdir(parents=True)
    c.boot(contract.contract_hash(), PROTOCOL_VERSION)
    gen = 1
    c.page_opened(gen)
    _invoke(c, gen, 1, "core.library.scan")
    port.wait(lambda p: p.host)
    c.host_reply(port.host[0][0], False, "collator unavailable")
    r = _reply(port, 1)
    assert r["ok"] is False and "collator unavailable" in r["error"]
    _invoke(c, gen, 2, "core.history.list")
    assert _reply(port, 2)["ok"] is True


def test_engine_ops_reach_the_executor_and_metadata_never_does(conn):
    c, _port, _tmp = conn
    with pytest.raises(ValueError, match="bad host.engine.exec params"):
        c._request("host.engine.exec", {}).result(1)
    with pytest.raises(ValueError, match="not run by the engine executor"):
        c._request("host.engine.exec", {"opId": "m", "argv": [], "script": "metadata"}).result(1)
    assert c._request("host.engine.cancel", {"opId": "none"}).result(1) == {"ok": True, "known": False}


def test_library_folder_setting_moves_the_root_without_a_restart(conn):
    c, port, tmp = conn
    c.boot(contract.contract_hash(), PROTOCOL_VERSION)
    default = str(tmp / "ext" / "manga")
    assert json.loads(c.library_state()) == {
        "root": default, "configured": "", "defaultRoot": default,
        "thumbCache": c.service.library.thumb_cache_dir,
        # sites/madara.py's cache for Cloudflare-fetched search covers (grep search_covers)
        "searchCovers": os.path.join(os.path.expanduser("~"), ".aio-dl", "cache", "search_covers")}
    assert c.service.library.root() == default
    picked = str(tmp / "Documents" / "Manga")
    saved = json.loads(c.call("core.settings.save", json.dumps({"patch": {"libraryDir": picked}})))
    assert saved["stored"]["libraryDir"] == picked
    state = json.loads(c.library_state())
    assert state["root"] == picked and state["configured"] == picked and c.service.library.root() == picked
    # Not created, not replaced: a folder that cannot be read fails the scan loudly.
    assert not os.path.exists(picked)
    c.call("core.settings.save", json.dumps({"patch": {"libraryDir": "relative/dir"}}))
    assert json.loads(c.library_state())["root"] == default
    c.call("core.settings.save", json.dumps({"patch": {"libraryDir": ""}}))
    assert json.loads(c.library_state())["configured"] == ""


def test_core_events_reach_the_page_on_their_contract_channel(conn):
    c, port, _tmp = conn
    c.boot(contract.contract_hash(), PROTOCOL_VERSION)
    gen = 1
    c.page_opened(gen)
    c.set_visible(True)
    _invoke(c, gen, 1, "core.queue.setPaused", {"paused": True})
    _reply(port, 1)
    port.wait(lambda p: any(m["t"] == "event" and m["channel"] == "downloads-changed" for m in p.page))
    ev = next(m for m in port.page if m["t"] == "event")
    assert ev["args"][0]["view"]["paused"] is True
    c.page_event("theme-changed", json.dumps(["dark"]))
    assert port.page[-1] == {"t": "event", "channel": "theme-changed", "args": ["dark"]}
    # settings.changed has no renderer channel: it stays in the core/host.
    c.call("core.settings.save", json.dumps({"patch": {"x": 1}}))
    assert not any(m.get("channel") == "settings.changed" for m in port.page)


# ── engine jobs (hosts/proc_engine.py behind the transport) ──

class Engines(FakeSpawner):
    """Scripted engine processes, found by what they were asked to do."""

    def proc(self, word, nth=1, timeout=10):
        """The nth process whose command line has `word` in it."""
        with self.spawned:
            def hits():
                return [p for p, s in zip(self.procs, self.specs) if word in s["argv"]]
            assert self.spawned.wait_for(lambda: len(hits()) >= nth, timeout), [s["argv"] for s in self.specs]
            return hits()[nth - 1]


def _chapter(proc):
    """A download that is now in its first of two chapters."""
    prog = {"phase": "downloading", "title": "Fake Series", "hid": "h1", "totalChapters": 2, "processedChapters": 1}
    proc.out(EVENT_MARK + json.dumps({"seq": 1, "ev": {"kind": "chapter_start"}, "state": prog}) + "\n")


def _finish(proc):
    proc.out(EVENT_MARK + json.dumps({"seq": 2, "ev": {"kind": "done"}, "state": {
        "phase": "done", "title": "Fake Series", "hid": "h1", "totalChapters": 2, "processedChapters": 2}}) + "\n")
    proc.exit(0)


def _answer(proc, query):
    proc.out(json.dumps({"candidates": [{"title": query}], "site_health": {}, "tested_sites": []}))
    proc.exit(0)


@pytest.fixture
def engines(monkeypatch):
    sp = Engines()
    monkeypatch.setattr(T, "PortSpawner", lambda port: sp)
    return sp


def _booted(c, port):
    c.boot(contract.contract_hash(), PROTOCOL_VERSION)
    c.page_opened(port.gen)
    c.activity_started()


def _events(port, channel):
    return [m["args"][0] for m in port.page if m["t"] == "event" and m["channel"] == channel]


def test_a_download_reaches_the_page_and_the_service(engines, conn):
    c, port, tmp = conn
    _booted(c, port)
    _invoke(c, port.gen, 1, "core.queue.enqueue", {"url": "https://example.org/s/1", "args": {"format": "cbz"}})
    assert _reply(port, 1)["value"]["status"] == "started"
    proc = engines.proc("https://example.org/s/1")
    spec = engines.specs[0]
    assert spec["argv"][0] == "--events-jsonl" and spec["cwd"] == str(tmp / "work")
    assert spec["env"] == {"AIO_OUTPUT_DIR": str(tmp / "ext" / "manga")}
    _chapter(proc)
    port.wait(lambda p: any(a["text"] == "Chapter 1/2" for a in p.activities))
    _finish(proc)
    port.wait(lambda p: _events(p, "download-complete"))
    done = _events(port, "download-complete")[0]
    assert done["result"]["status"] == "completed" and done["result"]["title"] == "Fake Series"
    prog = _events(port, "download-progress")
    assert prog and prog[-1]["progress"]["totalChapters"] == 2
    logs = [e["line"] for e in _events(port, "download-log")]
    assert logs and logs[0].startswith("$ aio-dl.py ")
    # The foreground service's view: up while the run lived, down after.
    port.wait(lambda p: p.activities and p.activities[-1]["active"] is False)
    running = [a for a in port.activities if a["active"]]
    assert running and running[-1]["title"] == "Fake Series" and running[-1]["text"] == "Complete"
    assert any(a["text"] == "Chapter 1/2" and a["done"] == 1 and a["total"] == 2 for a in running), running
    assert port.finished == []  # the page was in front: no separate notice


def test_a_job_gets_the_library_folder_of_its_own_start(engines, conn):
    """A spare engine was started before the user moved the library."""
    c, port, tmp = conn
    _booted(c, port)
    picked = str(tmp / "Documents" / "Manga")
    c.call("core.settings.save", json.dumps({"patch": {"libraryDir": picked}}))
    _invoke(c, port.gen, 1, "core.queue.enqueue", {"url": "https://example.org/s/1", "args": {}})
    engines.proc("https://example.org/s/1")
    assert engines.specs[0]["env"] == {"AIO_OUTPUT_DIR": picked}


def test_the_hosts_stop_ends_the_run_cancelled_and_the_next_one_starts(engines, conn):
    c, port, _tmp = conn
    _booted(c, port)
    _invoke(c, port.gen, 1, "core.queue.enqueue", {"url": "https://example.org/s/2", "args": {}})
    rid = _reply(port, 1)["value"]["downloadId"]
    _invoke(c, port.gen, 2, "core.queue.enqueue", {"url": "https://example.org/s/3", "args": {}})
    assert _reply(port, 2)["value"]["status"] == "queued"  # one download at a time
    proc = engines.proc("https://example.org/s/2")
    _chapter(proc)
    port.wait(lambda p: _events(p, "download-progress"))
    assert json.loads(c.cancel_run(rid)) == {"ok": True, "known": True}
    assert proc.killed
    port.wait(lambda p: _events(p, "download-complete"))
    assert _events(port, "download-complete")[0]["result"]["status"] == "cancelled"
    assert json.loads(c.cancel_run(rid)) == {"ok": True, "known": False}
    _finish(engines.proc("https://example.org/s/3"))


def test_a_run_that_ends_out_of_sight_is_announced_once(engines, conn):
    c, port, _tmp = conn
    _booted(c, port)
    c.set_visible(False)
    _invoke(c, port.gen, 1, "core.queue.enqueue", {"url": "https://example.org/s/3", "args": {}})
    _finish(engines.proc("https://example.org/s/3"))
    port.wait(lambda p: p.finished)
    assert port.finished == [{"title": "Download complete", "text": "Fake Series"}]


def test_a_question_left_by_a_run_is_what_the_notice_says():
    from aio_core.hosts.activity import finished_line
    done = {"status": "completed", "title": "T"}
    assert finished_line({**done, "novel": {"asks": 2}}, "") == {
        "title": "Your decision is needed", "text": "T: 2 longer versions on the site. Open the app to choose."}
    assert finished_line({**done, "novel": {"asks": 0}}, "") == {"title": "Download complete", "text": "T"}


def test_the_time_limit_pauses_the_queue_and_the_next_start_lifts_it(engines, conn):
    c, port, _tmp = conn
    _booted(c, port)
    _invoke(c, port.gen, 1, "core.queue.enqueue", {"url": "https://example.org/s/4", "args": {}})
    _reply(port, 1)
    _chapter(engines.proc("https://example.org/s/4"))
    port.wait(lambda p: _events(p, "download-progress"))
    assert json.loads(c.timeout_pause())["paused"] is True
    m = c.service.downloads.model
    # The live run was stopped and waits at the head of the queue to resume.
    port.wait(lambda p: not any(not r["exited"] for r in m.runs.values()) and m.items)
    assert m.paused_reason == T.TIMEOUT_PAUSE_REASON and m.items[0].get("paused") is True
    assert _events(port, "download-complete") == []  # a pause-stop is not a finished download
    port.wait(lambda p: p.activities[-1]["active"] is False)  # paused: the service may stop
    assert json.loads(c.activity_started())["liftedTimeoutPause"] is True
    assert not m.paused
    _finish(engines.proc("https://example.org/s/4", nth=2))
    port.wait(lambda p: _events(p, "download-complete"))
    # A pause the USER set is not lifted by opening the app.
    c.call("core.queue.setPaused", json.dumps({"paused": True}))
    assert json.loads(c.timeout_pause())["paused"] is True and m.paused_reason == "user"
    assert json.loads(c.activity_started())["liftedTimeoutPause"] is False and m.paused


# ── engine ops on the Android transport ──

def _search_events(port, kind):
    return [e for e in _events(port, "search-progress") if e["kind"] == kind]


def _search_lines(port):
    return [l["line"] for e in _search_events(port, "lines") for l in e["lines"]]


def test_a_search_runs_beside_a_download(engines, conn):
    c, port, _tmp = conn
    _booted(c, port)
    _invoke(c, port.gen, 1, "core.queue.enqueue", {"url": "https://example.org/s/5", "args": {}})
    run = engines.proc("https://example.org/s/5")
    _chapter(run)
    _invoke(c, port.gen, 2, "core.search.start", {"query": "solo", "opts": {}})
    search = engines.proc("--search")
    search.err("[*] searching for solo\n")
    _answer(search, "solo")
    port.wait(lambda p: _search_events(p, "done"))
    done = _search_events(port, "done")[0]
    assert done["status"] == "done" and done["results"]["candidates"] == [{"title": "solo"}]
    assert _events(port, "download-complete") == []  # the download was never waited for
    lines = _search_lines(port)
    assert "$ aio-dl.py --search solo --search-json" in lines and "[*] searching for solo" in lines
    assert not any("Waiting" in line for line in lines)
    _finish(run)
    port.wait(lambda p: _events(p, "download-complete"))


def test_a_newer_search_kills_the_older_one(engines, conn):
    c, port, _tmp = conn
    _booted(c, port)
    _invoke(c, port.gen, 1, "core.search.start", {"query": "first", "opts": {}})
    first = engines.proc("first")
    _invoke(c, port.gen, 2, "core.search.start", {"query": "second", "opts": {}})
    _answer(engines.proc("second"), "second")
    port.wait(lambda p: _search_events(p, "done"))
    assert first.killed
    assert [d["results"]["candidates"][0]["title"] for d in _search_events(port, "done")] == ["second"]


def test_a_search_behind_two_running_ops_says_it_waits(engines, conn):
    from aio_core.engine import Op
    c, port, _tmp = conn
    _booted(c, port)
    for i in ("x1", "x2"):
        c.service.engine.submit(Op(op_id=i, lane="interactive", kind="list", owner="t", argv=[i]))
    x1, x2 = engines.proc("x1"), engines.proc("x2")
    _invoke(c, port.gen, 1, "core.search.start", {"query": "solo", "opts": {}})
    port.wait(lambda p: any("Waiting for a running update check" in line for line in _search_lines(p)))
    assert len(engines.specs) == T.OP_CAPACITY == 2
    x1.exit(0)
    _answer(engines.proc("--search"), "solo")
    port.wait(lambda p: _search_events(p, "done"))
    x2.exit(0)


def test_metadata_is_edited_in_process_on_android(engines, conn, monkeypatch):
    import sys
    import types
    c, port, _tmp = conn
    lib = c.default_library_dir + "/S"
    os.makedirs(lib)
    book = os.path.join(lib, "S Ch 1.cbz")
    with open(book, "wb") as f:
        f.write(b"x")
    fake = types.SimpleNamespace(read_metadata=lambda p: {"title": "From core"},
                                 update_metadata=lambda path, data, cover: None)
    monkeypatch.setitem(sys.modules, "metadata_editor", fake)
    _booted(c, port)
    _invoke(c, port.gen, 1, "core.metadata.read", {"opId": "m1", "filePath": book})
    port.wait(lambda p: _events(p, "aio:op-done"))
    assert _events(port, "aio:op-done")[0] == {"opId": "m1", "ok": True, "result": {"title": "From core"}}
    assert port.prepared == 0
    for i in (2, 3):  # the image codec goes in before the first edit, once
        _invoke(c, port.gen, i, "core.metadata.update", {"opId": f"m{i}", "filePath": book, "data": {"title": "T"}})
        port.wait(lambda p: len(_events(p, "aio:op-done")) == i)
        assert _events(port, "aio:op-done")[-1]["ok"] is True
    assert port.prepared == 1 and engines.specs == []


# ── S5: host channels' Python side ──

def test_hidden_page_gets_only_the_newest_permission_state():
    """permissions-changed is a state, not a delta: a page that was away gets
    the latest one only (HostPermissions pushes on every onStart)."""
    ob, sent = _outbox()
    ob.page_opened(1)
    for granted in (False, True, False):
        ob.event("permissions-changed", [{"storage": {"needed": True, "granted": granted}}])
    ob.set_visible(True)
    assert [m["args"][0]["storage"]["granted"] for m in sent if m["channel"] == "permissions-changed"] == [False]


def test_probe_library_answers_the_folder_picker(conn):
    """The picker's check (Kotlin HostFiles.folderPicked → probe_library):
    creates the folder, counts series, and names a refusal in a sentence."""
    conn, _port, tmp_path = conn
    lib = tmp_path / "Documents" / "Manga"
    (lib / "One").mkdir(parents=True)
    (lib / "One" / ".aio_series.json").write_text("{}", encoding="utf-8")
    ok = json.loads(conn.probe_library(str(lib)))
    assert ok["ok"] is True and ok["path"] == str(lib) and ok["seriesCount"] == 1
    assert list(lib.iterdir()) == [lib / "One"]  # the write probe left nothing behind
    afile = lib / "One" / ".aio_series.json"
    bad = json.loads(conn.probe_library(str(afile)))
    assert bad == {"ok": False, "code": "not_a_directory", "error": "That is a file, not a folder."}
    assert json.loads(conn.probe_library(""))["code"] == "empty_path"


def test_activity_stopped_writes_what_the_core_keeps_debounced(conn, monkeypatch):
    """Android never calls core.shutdown and may end a stopped app, so leaving
    the screen writes the debounced records at once (CoreService.flush)."""
    import aio_core.search as search_mod
    import aio_core.updates as updates_mod
    c, port, tmp = conn
    _booted(c, port)
    # A debounce long enough that only the flush can write inside this test.
    monkeypatch.setattr(search_mod, "PERSIST_DEBOUNCE_S", 120)
    monkeypatch.setattr(updates_mod, "PERSIST_DEBOUNCE_S", 120)
    data = tmp / "core"
    for name in (search_mod.STATE_FILE, updates_mod.STATE_FILE):
        (data / name).unlink(missing_ok=True)
    svc = c.service
    for owner in (svc.search, svc.updates):
        done = threading.Event()
        owner.post(lambda o=owner: (o._persist(False), done.set()))
        assert done.wait(5)
    assert not (data / search_mod.STATE_FILE).exists() and not (data / updates_mod.STATE_FILE).exists()
    c.activity_stopped()
    assert (data / search_mod.STATE_FILE).exists() and (data / updates_mod.STATE_FILE).exists()
    assert c.outbox.visible is False
    # Nothing pending: a second stop writes nothing.
    for name in (search_mod.STATE_FILE, updates_mod.STATE_FILE):
        (data / name).unlink()
    c.activity_stopped()
    assert not (data / search_mod.STATE_FILE).exists()


def test_a_search_alone_keeps_the_service_up_until_a_grace_after_it(engines, conn, monkeypatch):
    """Plan §16.5: active = a live engine entry of ANY kind. A search with no
    download keeps the foreground service up (no Stop action), and the service
    may stop only after OPS_GRACE_S of no ops (a sweep's gap between series)."""
    from aio_core import transport_inproc
    monkeypatch.setattr(transport_inproc, "OPS_GRACE_S", 0.3)
    c, port, _tmp = conn
    _booted(c, port)
    _invoke(c, port.gen, 1, "core.search.start", {"query": "alone", "opts": {}})
    _reply(port, 1)
    port.wait(lambda p: p.activities and p.activities[-1]["active"] is True)
    st = port.activities[-1]
    assert st["runId"] is None and st["title"] == "Searching…", st
    _answer(engines.proc("alone"), "alone")
    port.wait(lambda p: _search_events(p, "done"))
    time.sleep(0.1)
    assert port.activities[-1]["active"] is True  # still inside the grace
    port.wait(lambda p: p.activities[-1]["active"] is False)


def test_hidden_page_keeps_every_series_newest_cover_past_the_delta_cap():
    """A cover is no delta a snapshot can rebuild: each series' newest one
    survives a hidden period however many other deltas pile up."""
    ob, sent = _outbox()
    ob.page_opened(1)
    for i in range(3):
        ob.event("library-thumb-ready", [{"folderPath": f"/lib/s{i}", "thumbPath": f"/t/{i}.jpg"}])
    ob.event("library-thumb-ready", [{"folderPath": "/lib/s0", "thumbPath": "/t/0b.jpg"}])
    for i in range(T.DELTA_CAP + 5):
        ob.event("update-check-progress", [{"kind": "row", "n": i}])
    ob.set_visible(True)
    covers = [m["args"][0] for m in sent if m["channel"] == "library-thumb-ready"]
    assert sorted((c["folderPath"], c["thumbPath"]) for c in covers) == [
        ("/lib/s0", "/t/0b.jpg"), ("/lib/s1", "/t/1.jpg"), ("/lib/s2", "/t/2.jpg")]
