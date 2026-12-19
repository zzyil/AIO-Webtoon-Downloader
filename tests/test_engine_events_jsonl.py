"""aio-dl.py --events-jsonl: the engine's progress transport for a host process.

The hosts (desktop UI-source/electron/core/runs-host.js, Android
aio_core/hosts/proc_engine.py) read these records off the engine's stdout and
the core's progress reducer (aio_core/progress.py)
turns them into the Queue tab's progress. Pinned here: the wire format
(0x1E + ASCII JSON + newline), the terminal `exit` event for runs that end
without `done`, thread-safety of the sink, and that the flag never leaks into
saved resume parameters (an older app resuming the folder would inherit it).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from tests.test_cli_flag_parsing import _load_aio_dl_module

ROOT = Path(__file__).resolve().parents[1]
MARK = "\x1e"


def _events(stdout: str):
    # split("\n"), not splitlines(): Python treats 0x1E itself as a line break.
    out = []
    for line in stdout.split("\n"):
        i = line.find(MARK)
        if i != -1:
            out.append(json.loads(line[i + 1:]))
    return out


def test_bad_url_ends_with_one_exit_event_carrying_the_reason(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-u", str(ROOT / "aio-dl.py"), "--events-jsonl", "--output-dir", str(tmp_path),
         "https://not-a-site.invalid/x"],
        capture_output=True, text=True, encoding="utf-8", timeout=120, cwd=ROOT,
    )
    assert proc.returncode == 1
    evs = _events(proc.stdout)
    assert [r["ev"]["kind"] for r in evs] == ["exit"]
    assert evs[0]["ev"]["code"] == 1 and "site handler" in evs[0]["ev"]["message"]
    assert evs[0]["seq"] == 1 and evs[0]["state"]["phase"] == "starting"
    # Without the flag stdout carries no records at all.
    plain = subprocess.run(
        [sys.executable, "-u", str(ROOT / "aio-dl.py"), "--output-dir", str(tmp_path), "https://not-a-site.invalid/x"],
        capture_output=True, text=True, encoding="utf-8", timeout=120, cwd=ROOT,
    )
    assert MARK not in plain.stdout


def test_sink_writes_whole_records_from_many_threads(monkeypatch, capsys):
    mod = _load_aio_dl_module()
    monkeypatch.setenv("AIO_WORKER_ID", "w123")
    old = mod._EVENT_SINK
    try:
        mod._install_jsonl_sink()

        def worker(k):
            for i in range(200):
                mod._emit("chapter_saved", chapter=i, format="cbz", path=f"한국어/{k}/{i}.cbz")

        threads = [threading.Thread(target=worker, args=(k,)) for k in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        mod.set_event_sink(old)
    out = capsys.readouterr().out
    evs = _events(out)
    assert len(evs) == 800
    assert all(r["wid"] == "w123" for r in evs)
    assert sorted(r["seq"] for r in evs) == list(range(1, 801))
    # Every per-chapter CBZ save sets phase saving (the old "CBZ saved" regex).
    assert all(r["state"]["phase"] == "saving" for r in evs)
    assert out.isascii()  # \uXXXX escapes, code-page proof


def test_events_jsonl_is_resume_transient():
    mod = _load_aio_dl_module()
    assert "events_jsonl" in mod._RESUME_TRANSIENT_DESTS
    assert "events_jsonl" not in mod._RESUME_GATING_DESTS


def test_exit_event_is_skipped_after_done(monkeypatch):
    mod = _load_aio_dl_module()
    got = []
    old = mod._EVENT_SINK
    monkeypatch.setattr(mod, "_DONE_EMITTED", False)
    try:
        mod.set_event_sink(got.append)
        mod._emit_exit(SystemExit("boom"))
        assert got == [{"kind": "exit", "code": 1, "message": "boom"}]
        mod._emit("done", ok=True)
        mod._emit_exit(SystemExit(0))
        assert [e["kind"] for e in got] == ["exit", "done"]
    finally:
        mod.set_event_sink(old)
