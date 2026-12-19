"""aio_core stores, service and RPC peer, in temp folders (no Electron).

The settings rules pinned here are the ones the old electron/history.js and
main.js get-settings applied, so a file read by the core reads the same as before.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time

import pytest

from aio_core import contract, rpc
from aio_core.service import CoreService
from aio_core.store import jsonfile, settings_schema
from aio_core.store.history import MAX_ENTRIES, HistoryStore
from aio_core.store.queue_snapshot import QueueSnapshotStore
from aio_core.store.settings import BACKUP_SUFFIX, SettingsStore


def _write(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


# ── settings ──

def test_v1_migration_drops_stored_false_only(tmp_path):
    _write(tmp_path / "settings.json", {"appAutoUpdate": False, "x": 1})
    s = SettingsStore(str(tmp_path))
    assert "appAutoUpdate" not in s.stored()
    assert s.stored()["settingsSchemaVersion"] == 1
    on_disk = json.loads((tmp_path / "settings.json").read_text("utf-8"))
    assert on_disk == {"x": 1, "settingsSchemaVersion": 1}
    # backup is the pre-core file, written once
    assert json.loads((tmp_path / ("settings.json" + BACKUP_SUFFIX)).read_text("utf-8")) == {"appAutoUpdate": False, "x": 1}


def test_v1_migration_keeps_explicit_true_and_runs_once(tmp_path):
    _write(tmp_path / "settings.json", {"appAutoUpdate": True})
    SettingsStore(str(tmp_path))
    mtime = os.stat(tmp_path / "settings.json").st_mtime_ns
    s = SettingsStore(str(tmp_path))
    assert s.stored()["appAutoUpdate"] is True
    assert os.stat(tmp_path / "settings.json").st_mtime_ns == mtime  # no rewrite when current


def test_save_is_a_shallow_merge_that_keeps_unknown_keys(tmp_path):
    _write(tmp_path / "settings.json", {"settingsSchemaVersion": 1, "legacyKey": "keep", "defaults": {"a": 1, "b": 2}})
    s = SettingsStore(str(tmp_path))
    stored, seq = s.save({"defaults": {"a": 9}, "newKey": True})
    assert stored == {"settingsSchemaVersion": 1, "legacyKey": "keep", "defaults": {"a": 9}, "newKey": True}
    assert seq == 1
    assert json.loads((tmp_path / "settings.json").read_text("utf-8")) == stored


def test_failed_write_rolls_back_memory(tmp_path, monkeypatch):
    s = SettingsStore(str(tmp_path))
    before = s.stored()

    def boom(path, data):
        raise OSError("disk full")
    monkeypatch.setattr(jsonfile, "save", boom)
    with pytest.raises(OSError):
        s.save({"x": 1})
    assert s.stored() == before


def test_no_backup_of_a_file_created_in_the_same_session(tmp_path):
    # A later launch backs up whatever file it finds once (it cannot tell a
    # core-made file from a pre-core one); within one session the store never
    # backs up the file it created itself.
    s = SettingsStore(str(tmp_path))
    s.save({"a": 1})
    s.save({"b": 2})
    assert not (tmp_path / ("settings.json" + BACKUP_SUFFIX)).exists()


def test_unreadable_settings_file_is_kept_aside(tmp_path):
    (tmp_path / "settings.json").write_text("{not json", "utf-8")
    s = SettingsStore(str(tmp_path))
    assert s.load_problem
    kept = [p for p in os.listdir(tmp_path) if p.startswith("settings.json.corrupt-")]
    assert kept and (tmp_path / kept[0]).read_text("utf-8") == "{not json"


@pytest.mark.parametrize("stored,expect", [
    ({}, {"defaults": {}, "verboseAlways": True, "appAutoUpdate": True, "logUpdateInterval": 100}),
    ({"verboseAlways": False, "appAutoUpdate": False, "logUpdateInterval": 250, "defaults": {"format": "cbz"}},
     {"verboseAlways": False, "appAutoUpdate": False, "logUpdateInterval": 250, "defaults": {"format": "cbz"}}),
    # JS `|| 100`: 0 and "" fall back; JS `!== false`: 0/null stay true
    ({"logUpdateInterval": 0, "verboseAlways": 0, "appAutoUpdate": None},
     {"logUpdateInterval": 100, "verboseAlways": True, "appAutoUpdate": True}),
    ({"logUpdateInterval": ""}, {"logUpdateInterval": 100}),
    # JS truthiness: [] and {} are truthy, so they pass through unchanged
    ({"defaults": {}}, {"defaults": {}}),
    ({"logUpdateInterval": []}, {"logUpdateInterval": []}),
    ({"defaults": None}, {"defaults": {}}),
])
def test_resolve_for_renderer_matches_old_main_rules(stored, expect):
    out = settings_schema.resolve_for_renderer(stored)
    for k, v in expect.items():
        assert out[k] == v, k
    for k, v in stored.items():
        if k not in expect:
            assert out[k] == v


def test_owner_of():
    assert settings_schema.owner_of("pythonCmd") == "host:desktop"
    assert settings_schema.owner_of("syncEnabled") == "host:sync"
    assert settings_schema.owner_of("defaults") == "core"


# ── history ──

def test_history_insert_merge_and_cap(tmp_path):
    h = HistoryStore(str(tmp_path))
    h.update("a", {"title": "A", "status": "running"})
    h.update("b", {"title": "B"})
    e = h.update("a", {"status": "done"})
    assert e["title"] == "A" and e["status"] == "done"
    assert [x["downloadId"] for x in h.list()] == ["b", "a"]  # merge keeps position
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", e["timestamp"])
    for i in range(MAX_ENTRIES + 5):
        h.update(f"n{i}", {})
    assert len(h.list()) == MAX_ENTRIES
    assert len(json.loads((tmp_path / "download_history.json").read_text("utf-8"))) == MAX_ENTRIES


# ── queue snapshot ──

def test_queue_snapshot(tmp_path):
    q = QueueSnapshotStore(str(tmp_path))
    assert q.get() is None
    q.save({"queue": [{"id": 1}], "running": [], "savedAt": 5})
    assert QueueSnapshotStore(str(tmp_path)).get() == {"queue": [{"id": 1}], "running": [], "savedAt": 5}
    q.save("garbage")
    got = q.get()
    assert got["queue"] == [] and got["running"] == [] and isinstance(got["savedAt"], int)


# ── json format compatibility ──

def test_dumps_matches_js_stringify_indent_2():
    data = {"a": [1, {"b": "ç한"}], "c": {}, "d": [], "e": None, "f": 1.5, "g": True}
    # JSON.stringify(data, null, 2) output, written out by hand
    want = ('{\n  "a": [\n    1,\n    {\n      "b": "ç한"\n    }\n  ],\n  "c": {},\n  "d": [],\n'
            '  "e": null,\n  "f": 1.5,\n  "g": true\n}')
    assert jsonfile.dumps(data) == want


# ── service + rpc, in-process ──

class _Pair:
    """A core Peer wired to an in-test 'host' that records what it receives."""

    def __init__(self, data_dir):
        self.lines: list[dict] = []
        self.got = threading.Condition()
        self.peer_box = []
        self.svc = CoreService(data_dir, lambda m, p: self.peer_box[0].notify(m, p))
        self.peer = rpc.Peer(self._recv, self.svc.methods)
        self.peer_box.append(self.peer)

    def _recv(self, line):
        with self.got:
            self.lines.append(json.loads(line))
            self.got.notify_all()

    def call(self, rid, method, params=None):
        self.peer.handle_line(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}))
        with self.got:
            assert self.got.wait_for(lambda: any(l.get("id") == rid for l in self.lines), timeout=5)
            return next(l for l in self.lines if l.get("id") == rid)


def test_rpc_round_trip_and_errors(tmp_path):
    p = _Pair(str(tmp_path))
    hello = p.call(1, "core.hello", {"host": "test", "protocol": 1, "contractHash": contract.contract_hash()})
    assert hello["result"]["protocol"] == 1
    bad = p.call(2, "core.hello", {"host": "test", "protocol": 1, "contractHash": "stale"})
    assert bad["error"]["code"] == rpc.INVALID_PARAMS and "different builds" in bad["error"]["message"]
    assert p.call(3, "nope")["error"]["code"] == rpc.METHOD_NOT_FOUND
    saved = p.call(4, "core.settings.save", {"patch": {"k": "v"}})["result"]
    assert saved["stored"]["k"] == "v"
    with p.got:
        assert p.got.wait_for(lambda: any(l.get("method") == "settings.changed" for l in p.lines), timeout=5)
    ev = next(l for l in p.lines if l.get("method") == "settings.changed")
    assert ev["params"]["seq"] == saved["seq"]
    assert p.call(5, "core.history.update", {"downloadId": "", "result": {}})["error"]["code"] == rpc.INVALID_PARAMS
    p.call(6, "core.history.update", {"downloadId": "d1", "result": {"title": "T"}})
    assert p.call(7, "core.history.list")["result"][0]["downloadId"] == "d1"
    assert p.call(8, "core.queue.get")["result"] is None
    p.peer.handle_line("{broken")
    with p.got:
        assert p.got.wait_for(lambda: any(l.get("error", {}).get("code") == rpc.PARSE_ERROR for l in p.lines), timeout=5)
    p.peer.close()


def test_outgoing_request_resolves_from_response(tmp_path):
    sent = []
    peer = rpc.Peer(lambda line: sent.append(json.loads(line)), {})
    fut = peer.request("host.example", {"a": 1})
    rid = sent[0]["id"]
    peer.handle_line(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"ok": True}}))
    assert fut.result(timeout=2) == {"ok": True}
    fut2 = peer.request("host.example")
    peer.handle_line(json.dumps({"jsonrpc": "2.0", "id": sent[1]["id"], "error": {"code": -1, "message": "no"}}))
    with pytest.raises(rpc.RpcError):
        fut2.result(timeout=2)
    peer.close()


def test_settings_saves_land_in_the_order_they_were_sent(tmp_path, monkeypatch):
    """Both wait while the core restarts and are released together (client.js whenReady)."""
    p = _Pair(str(tmp_path))
    p.peer = rpc.Peer(p._recv, p.svc.methods, inline=p.svc.inline)
    p.peer_box[0] = p.peer
    save = p.svc.settings.save
    # An older patch that takes longer must still be written first.
    monkeypatch.setattr(p.svc.settings, "save",
                        lambda patch: (time.sleep(0.01 if patch["k"] % 2 == 0 else 0), save(patch))[1])
    for i in range(0, 120, 2):
        for rid in (i, i + 1):
            p.peer.handle_line(json.dumps({"jsonrpc": "2.0", "id": rid, "method": "core.settings.save",
                                           "params": {"patch": {"k": rid}}}))
    with p.got:
        assert p.got.wait_for(lambda: sum("id" in l for l in p.lines) == 120, timeout=20)
    assert [l["result"]["stored"]["k"] for l in p.lines if "id" in l] == list(range(120))
    assert p.svc.settings.stored()["k"] == 119
