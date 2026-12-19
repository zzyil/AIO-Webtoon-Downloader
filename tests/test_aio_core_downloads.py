"""aio_core/downloads.py through the real CoreService: the queue model wired to
the real recipe/argv builders, settings store, snapshot store and timers, with
a recording stand-in for the host (host.run.start / host.run.cancel).

Pins what the renderer's queue used to guarantee before P2 (the retired local
tools/_test_queue_settings_hook.js drove the old useDownloader.js for these):
- an item waiting behind a running download starts with the settings saved
  AFTER it was queued, and its own New-tab edit survives that save;
- the snapshot on disk holds recipes, never resolved args;
- the view's queue badges (display `args`) follow a settings save;
- an unreadable recipe at the head is dropped, logged, and the next item starts;
- a legacy item (frozen args, from before recipes) starts with those args.
The transport and Node host side: tests/js/aio_core_runs_check.js.
"""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import Future

from aio_core.service import CoreService

S1 = {
    "imageConcurrency": 8,
    "defaults": {"format": "pdf", "quality": 100, "modernize": True, "modernizeEffort": 7,
                 "multiSource": True, "mtl": "avoid"},
}
S2 = {
    "imageConcurrency": 4,
    "defaults": {**S1["defaults"], "format": "cbz", "modernizeEffort": 5, "mtl": "exclude"},
}
NEW_TAB = {"kind": "newTab", "input": {"formEdits": {}, "urlCount": 1}}


class Host:
    """Records the core's host requests; answers each at once."""

    def __init__(self):
        self.starts: list[dict] = []
        self.cancels: list[str] = []
        self.events: list[tuple[str, dict]] = []
        self.lock = threading.Lock()

    def request(self, method, params) -> Future:
        f: Future = Future()
        with self.lock:
            if method == "host.run.start":
                self.starts.append(params)
            elif method == "host.run.cancel":
                self.cancels.append(params["runId"])
        f.set_result({"pid": 1})
        return f

    def notify(self, method, params):
        with self.lock:
            self.events.append((method, params))

    def logs(self):
        with self.lock:
            return [p["line"] for m, p in self.events if m == "runs.log"]


def call(svc: CoreService, method: str, params: dict | None = None):
    r = svc.methods[method](params or {})
    return r.result(timeout=10) if isinstance(r, Future) else r


def until(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def make(tmp_path, snapshot=None, settings=None, platform="desktop"):
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    if snapshot is not None:
        (data / "download_queue.json").write_text(json.dumps(snapshot), encoding="utf-8")
    host = Host()
    svc = CoreService(str(data), host.notify, host.request, platform=platform)
    if settings is not None:
        call(svc, "core.settings.save", {"patch": settings})
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    call(svc, "core.runs.adopt", {"hostSession": "h-test", "live": [], "finished": [],
                                  "paths": {"workingDirDefault": str(work)}})
    return svc, host, data


def exit_run(svc, run_id, code=0):
    call(svc, "core.runs.exited", {"runId": run_id, "exitCode": code, "final": []})


def test_waiting_items_start_with_settings_saved_after_they_were_queued(tmp_path):
    svc, host, data = make(tmp_path, settings=S1)
    try:
        r1 = call(svc, "core.queue.enqueue", {"url": "u1", "recipe": NEW_TAB})
        assert r1["status"] == "started"
        a1 = host.starts[0]["args"]
        # S1 is PDF, so modernize (CBZ-only) is gated off.
        assert (a1["format"], "modernize" in a1) == ("pdf", False)
        assert host.starts[0]["argv"][-1] == "u1" and "--format" in host.starts[0]["argv"]
        call(svc, "core.queue.enqueue", {"url": "u2", "recipe": {
            "kind": "search", "input": {"searchArgs": {"multiSource": False}, "dialogEdits": {}, "extraArgs": {}}}})
        call(svc, "core.queue.enqueue", {"url": "u3", "recipe": {
            "kind": "newTab", "input": {"formEdits": {"multiSourceLazy": False}, "urlCount": 1}}})
        view = call(svc, "core.downloads.view")
        assert [q["url"] for q in view["queue"]] == ["u2", "u3"]
        assert [q["args"]["format"] for q in view["queue"]] == ["pdf", "pdf"]

        snap = until(lambda: _snap_with_queue(data, 2))
        assert [(bool(q.get("recipe")), "args" in q) for q in snap["queue"]] == [(True, False), (True, False)]

        call(svc, "core.settings.save", {"patch": S2})
        changed = until(lambda: _last_view_event(host, lambda v: [q["args"]["format"] for q in v["queue"]] == ["cbz", "cbz"]))
        assert changed

        exit_run(svc, r1["downloadId"])
        until(lambda: len(host.starts) == 2)
        a2 = host.starts[1]["args"]
        assert (host.starts[1]["meta"]["url"], a2["modernizeEffort"], a2["format"], a2["mtl"], a2["imageConcurrency"]) \
            == ("u2", 5, "cbz", "exclude", 4)
        exit_run(svc, host.starts[1]["runId"])
        until(lambda: len(host.starts) == 3)
        a3 = host.starts[2]["args"]
        assert (host.starts[2]["meta"]["url"], a3["modernizeEffort"], a3["multiSourceLazy"]) == ("u3", 5, False)
        assert call(svc, "core.downloads.view")["runs"][host.starts[2]["runId"]]["args"]["modernizeEffort"] == 5
    finally:
        call(svc, "core.shutdown")


def test_unreadable_head_recipe_is_dropped_and_the_next_starts(tmp_path):
    snapshot = {"queue": [
        {"id": "q1", "type": "download", "url": "bad", "displayUrl": "bad", "queuedAt": 1,
         "recipe": {"kind": "nonsense", "input": {}}},
        {"id": "q2", "type": "download", "url": "good", "displayUrl": "good", "queuedAt": 2,
         "recipe": {"kind": "defaultsPlus", "input": {"jobArgs": {"multiSource": True}}}},
    ], "running": []}
    svc, host, _ = make(tmp_path, snapshot=snapshot, settings=S1)
    try:
        until(lambda: host.starts)
        time.sleep(0.6)  # nothing else may start
        assert [s["meta"]["url"] for s in host.starts] == ["good"]
        assert call(svc, "core.downloads.view")["queue"] == []
        assert any("can't be read" in line for line in host.logs())
    finally:
        call(svc, "core.shutdown")


def test_legacy_frozen_args_item_starts_with_them(tmp_path):
    frozen = {"format": "epub", "quality": 80, "verbose": True, "collapseSplits": False}
    snapshot = {"queue": [{"id": "q1", "type": "download", "url": "old", "displayUrl": "old",
                           "queuedAt": 1, "args": frozen}], "running": []}
    svc, host, _ = make(tmp_path, snapshot=snapshot, settings=S2)
    try:
        until(lambda: host.starts)
        assert host.starts[0]["args"] == frozen
        argv = host.starts[0]["argv"]
        assert argv[argv.index("--format") + 1] == "epub" and argv[-1] == "old"
    finally:
        call(svc, "core.shutdown")


def test_restored_queue_ids_never_collide_with_new_ones(tmp_path):
    snapshot = {"queue": [{"id": "q41", "type": "download", "url": "a", "displayUrl": "a", "queuedAt": 1,
                           "args": {"format": "pdf"}}], "running": [], "nextQ": 7}
    svc, host, _ = make(tmp_path, snapshot=snapshot, settings=S1)
    try:
        until(lambda: host.starts)  # q41 became the anchor
        r = call(svc, "core.queue.enqueue", {"url": "b", "recipe": NEW_TAB})
        assert r["status"] == "queued" and int(r["id"][1:]) > 41
    finally:
        call(svc, "core.shutdown")


def test_both_kinds_of_one_hid_scan_and_resume_as_their_kind(tmp_path):
    """A series with a chapter run AND a volume run in flight leaves tmp_<hid>
    and tmpvol_<hid>. Both are offered, and each resumes as its own kind (the
    volume one with --download-volumes and its own format)."""
    work = tmp_path / "work"

    def write(rel, text=""):
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    write("tmp_abc/run_params.json", json.dumps({"params": {}}))
    write("tmp_abc/run_meta.json", json.dumps({"url": "u", "title": "T", "format": "pdf", "kind": "chapter"}))
    write("tmp_abc/ch_1/.processed_complete")
    write("tmpvol_abc/run_params.json", json.dumps({"params": {}}))
    write("tmpvol_abc/run_meta.json", json.dumps({"url": "u", "title": "T", "format": "cbz", "kind": "volume"}))
    write("tmpvol_abc/ch_1/.processed_complete")
    write("tmpvol_abc/ch_2/.download_complete")
    svc, host, _ = make(tmp_path, settings=S1)
    try:
        found = sorted(call(svc, "core.resumable.scan"), key=lambda f: f["folderName"])
        assert [(f["folderName"], f["hid"], f["kind"], f["cachedChapters"], f["format"]) for f in found] == \
            [("tmp_abc", "abc", "chapter", 1, "pdf"), ("tmpvol_abc", "abc", "volume", 2, "cbz")]
        # The renderer's ResumeBar passes the scanned row back (useDownloader resumeDownload).
        assert call(svc, "core.queue.resume", {"item": found[1]})["status"] == "started"
        vol = host.starts[0]["argv"]
        assert ("--download-volumes" in vol, vol[vol.index("--format") + 1], host.starts[0]["kind"]) \
            == (True, "cbz", "volume")
        exit_run(svc, host.starts[0]["runId"])
        assert call(svc, "core.queue.resume", {"item": found[0]})["status"] == "started"
        ch = host.starts[1]["argv"]
        assert ("--download-volumes" in ch, ch[ch.index("--format") + 1], host.starts[1]["kind"]) \
            == (False, "pdf", "chapter")
    finally:
        call(svc, "core.shutdown")


def _snap_with_queue(data, n):
    p = os.path.join(data, "download_queue.json")
    try:
        with open(p, encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        return None
    return s if len(s.get("queue") or []) == n else None


def _last_view_event(host, pred):
    with host.lock:
        views = [p["view"] for m, p in host.events if m == "downloads.changed"]
    return views and pred(views[-1])


def test_pause_stops_the_run_and_resumes_it_from_its_tmp_folder(tmp_path):
    """Pause queue through the real actor (aio_core/queue.py set_paused): the
    core asks the host to stop the run, the run's exit puts a resume job for its
    tmp_<hid> folder (found on disk by downloads.py _tmp_for) at the head, the
    paused flag reaches the snapshot file, and Resume starts that job."""
    svc, host, data = make(tmp_path, settings=S1)
    try:
        rid = call(svc, "core.queue.enqueue", {"url": "u1", "recipe": NEW_TAB})["downloadId"]
        call(svc, "core.queue.enqueue", {"url": "u2", "recipe": NEW_TAB})
        call(svc, "core.runs.records", {"runId": rid, "records": [{
            "seq": 1, "ev": {"kind": "series", "title": "Pz", "hid": "pz"},
            "state": {"phase": "downloading", "title": "Pz", "hid": "pz"}}]})
        tmp = tmp_path / "work" / "tmp_pz"
        tmp.mkdir()
        (tmp / "run_params.json").write_text(json.dumps({"params": {}}), encoding="utf-8")
        for name in ("ch_1", "ch_2"):
            (tmp / name).mkdir()
        (tmp / "ch_1" / ".processed_complete").touch()

        assert call(svc, "core.queue.setPaused", {"paused": True}) == {"ok": True, "paused": True}
        until(lambda: host.cancels == [rid])
        exit_run(svc, rid, 1)
        view = call(svc, "core.downloads.view")
        assert view["paused"] and rid not in view["runs"]
        assert [(q["type"], q.get("tmpDir"), q.get("paused")) for q in view["queue"]] == [
            ("resume", str(tmp), True), ("download", None, None)]
        assert view["queue"][0]["cachedChapters"] == 1
        snap = until(lambda: (lambda s: s if s and s.get("paused") and len(s["queue"]) == 2 else None)(
            json.loads((data / "download_queue.json").read_text(encoding="utf-8"))))
        assert snap["queue"][0]["tmpDir"] == str(tmp)
        time.sleep(0.6)
        assert len(host.starts) == 1  # nothing started while paused

        call(svc, "core.queue.setPaused", {"paused": False})
        until(lambda: len(host.starts) == 2)
        argv = host.starts[1]["argv"]
        assert "--restore-parameters" in argv and host.starts[1]["meta"]["tmpDir"] == str(tmp)
    finally:
        call(svc, "core.shutdown")


def test_several_urls_are_one_batch_on_desktop_and_one_item_each_on_android(tmp_path):
    """Android cannot run aio-dl.py's batch supervisor (it spawns an interpreter
    per URL), so the core queues one item per URL there (contract
    CAPABILITIES batchUrls; downloads.py _enqueue_each)."""
    batch = {"kind": "newTab", "input": {"formEdits": {}, "urlCount": 3}}
    urls = ["u1", "u2", "u3"]

    svc, host, _data = make(tmp_path / "desk")
    try:
        r = call(svc, "core.queue.enqueue", {"url": urls, "recipe": batch})
        assert r["status"] == "started" and "count" not in r
        start = host.starts[0]
        assert start["argv"][-3:] == urls and start["args"]["jobs"] == 3
    finally:
        call(svc, "core.shutdown")

    svc, host, _data = make(tmp_path / "droid", platform="android")
    try:
        r = call(svc, "core.queue.enqueue", {"url": urls, "recipe": batch})
        assert (r["status"], r["count"]) == ("started", 3)
        start = host.starts[0]
        assert start["argv"][-1] == "u1" and "u2" not in start["argv"]
        assert "jobs" not in start["args"] and start["args"]["format"] == "cbz"
        view = call(svc, "core.downloads.view")
        assert [q["url"] for q in view["queue"]] == ["u2", "u3"]
        assert all(q["recipe"]["input"]["urlCount"] == 1 for q in view["queue"])
        # A one-URL list is not split (nothing to split) and stays as sent.
        call(svc, "core.queue.enqueue", {"url": ["u4"], "recipe": NEW_TAB})
        assert call(svc, "core.downloads.view")["queue"][-1]["url"] == ["u4"]
    finally:
        call(svc, "core.shutdown")


def test_a_saved_modernize_is_dropped_where_no_encoder_exists(tmp_path):
    """Android has no JXL/AVIF encoder and aio-dl.py refuses such a run, so a saved
    setting (or a recipe-less item's own args) must not reach its command line."""
    on = {"defaults": {"format": "cbz", "modernize": True, "modernizeEffort": 9}}
    for platform, sent in (("desktop", True), ("android", False)):
        svc, host, _data = make(tmp_path / platform, settings=on, platform=platform)
        try:
            call(svc, "core.queue.enqueue", {"url": "u1", "recipe": NEW_TAB})
            argv = host.starts[0]["argv"]
            assert ("--modernize" in argv, "--modernize-effort" in argv) == (sent, sent)
            assert argv[argv.index("--format") + 1] == "cbz"
            call(svc, "core.queue.enqueue", {"url": "u2", "recipe": NEW_TAB})
            assert ("modernize" in call(svc, "core.downloads.view")["queue"][0]["args"]) is sent
        finally:
            call(svc, "core.shutdown")


def test_the_core_keeps_the_download_log_in_order_and_closes_each_run(tmp_path):
    """aio_core/run_log.py: every line (the host's batch, the core's own) leaves
    as runs.log with (epoch, seq), the tail answers them back, a run's end adds
    its divider after the run's last line, and Clear empties the tail."""
    svc, host, _data = make(tmp_path, settings=S1)
    try:
        r = call(svc, "core.queue.enqueue", {"url": "u1", "recipe": NEW_TAB})
        rid = r["downloadId"]
        # Lines then the exit, as runs-host sends them (both read inline, in order).
        svc.methods["core.runs.lines"]({"lines": [{"downloadId": rid, "line": "one", "level": "info"},
                                                  {"downloadId": rid, "line": "two", "level": "success"},
                                                  {"bad": True}, "junk"]})
        exit_run(svc, rid)
        until(lambda: any(m == "runs.complete" for m, _ in host.events))
        tail = call(svc, "core.runs.logTail")
        lines = tail["lines"]
        assert [(e["line"], e["level"]) for e in lines] == [
            ("one", "info"), ("two", "success"), (f"u1 · completed", "divider")]
        assert [e["seq"] for e in lines] == [1, 2, 3] and {e["epoch"] for e in lines} == {tail["epoch"]}
        assert lines[-1]["status"] == "completed" and lines[-1]["title"] == "u1"
        assert isinstance(lines[-1]["duration"], int)
        # The events carry the same entries, in the same order.
        sent = [p for m, p in host.events if m == "runs.log"]
        assert [p["seq"] for p in sent] == [1, 2, 3]
        assert call(svc, "core.runs.clearLog")["ok"] is True
        assert call(svc, "core.runs.logTail")["lines"] == []
        # The core's own line about no run (an unreadable queued recipe) is kept too.
        svc.downloads.run_log.add(None, "[!] dropped", "warning")
        assert call(svc, "core.runs.logTail")["lines"][0]["downloadId"] is None
    finally:
        call(svc, "core.shutdown")


def test_a_failing_snapshot_write_does_not_skip_the_start(tmp_path):
    """A full disk while the next item starts: the snapshot write fails (caught
    in downloads.py _write_snapshot), the run still goes to the host, so
    nothing is left live with no process behind it."""
    svc, host, _ = make(tmp_path, settings=S1)
    try:
        def boom(_snapshot):
            raise OSError(28, "No space left on device")
        svc.downloads._store.save = boom
        call(svc, "core.queue.enqueue", {"url": "a", "args": {"format": "cbz"}})
        call(svc, "core.queue.enqueue", {"url": "b", "args": {"format": "cbz"}})
        until(lambda: len(host.starts) == 1)
        exit_run(svc, host.starts[0]["runId"])
        until(lambda: len(host.starts) == 2)
        assert [s["meta"]["url"] for s in host.starts] == ["a", "b"]
    finally:
        call(svc, "core.shutdown")


def test_an_effect_that_raises_does_not_skip_the_later_ones(tmp_path, capsys):
    """_run_effects isolates each effect: one that raises something no effect
    catches itself (here the queue snapshot) is logged, and the start after it
    still reaches the host, and the view still goes out."""
    svc, host, _ = make(tmp_path, settings=S1)
    try:
        def boom():
            raise RuntimeError("snapshot exploded")
        svc.downloads._write_snapshot = boom
        call(svc, "core.queue.enqueue", {"url": "a", "args": {"format": "cbz"}})
        call(svc, "core.queue.enqueue", {"url": "b", "args": {"format": "cbz"}})
        until(lambda: len(host.starts) == 1)
        exit_run(svc, host.starts[0]["runId"])
        until(lambda: len(host.starts) == 2)
        assert [s["meta"]["url"] for s in host.starts] == ["a", "b"]
        assert "downloads effect 'persist_now' failed" in capsys.readouterr().err
    finally:
        svc.downloads._write_snapshot = lambda: None
        call(svc, "core.shutdown")


def test_a_start_the_host_refuses_is_retried_and_names_its_reason(tmp_path):
    """The refusal arrives as the request's exception and is handled later, on
    the actor: the run is taken back and its item starts again."""
    svc, host, _ = make(tmp_path, settings=S1)
    try:
        accept, refused = host.request, []

        def request(method, params):
            if method == "host.run.start" and not refused:
                refused.append(params["runId"])
                f: Future = Future()
                f.set_exception(RuntimeError("the app is quitting"))
                return f
            return accept(method, params)
        svc.downloads._request = request
        reasons = []
        failed = svc.downloads.model.start_failed
        svc.downloads.model.start_failed = lambda rid, why: (reasons.append(why), failed(rid, why))
        call(svc, "core.queue.enqueue", {"url": "a", "args": {"format": "cbz"}})
        until(lambda: len(host.starts) == 1)
        assert reasons == ["the app is quitting"] and host.starts[0]["runId"] != refused[0]
        assert list(call(svc, "core.downloads.view")["runs"]) == [host.starts[0]["runId"]]
    finally:
        call(svc, "core.shutdown")
