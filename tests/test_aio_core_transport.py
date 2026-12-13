"""Desktop transport end to end: Node's real core client ↔ `python -m aio_core`
over fd 3/fd 4 (tests/js/aio_core_client_check.js). Skipped without node."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_core_client_end_to_end(tmp_path):
    r = subprocess.run(
        [shutil.which("node"), os.path.join(REPO, "tests", "js", "aio_core_client_check.js"),
         sys.executable, REPO, str(tmp_path)],
        capture_output=True, text=True, encoding="utf-8", timeout=120)
    last = (r.stdout.strip().splitlines() or ["{}"])[-1]
    report = json.loads(last)
    failed = [c for c in report.get("checks", []) if not c["ok"]]
    assert r.returncode == 0 and report.get("ok"), (failed, report.get("error"), r.stderr[-2000:])


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_runs_protocol_end_to_end(tmp_path):
    """Core queue + Node runs host + a stand-in engine (tests/js/fake_engine.py):
    start, records, cancel, failure, core crash with a live run, an exit while
    the core is down, quit and restore (tests/js/aio_core_runs_check.js)."""
    r = subprocess.run(
        [shutil.which("node"), os.path.join(REPO, "tests", "js", "aio_core_runs_check.js"),
         sys.executable, REPO, str(tmp_path)],
        capture_output=True, text=True, encoding="utf-8", timeout=240)
    last = (r.stdout.strip().splitlines() or ["{}"])[-1]
    report = json.loads(last)
    failed = [c for c in report.get("checks", []) if not c["ok"]]
    assert r.returncode == 0 and report.get("ok"), (failed, report.get("error"), r.stderr[-2000:])


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_engine_host_answers_the_shared_table(tmp_path):
    """Desktop's engine host (core/engine-host.js) against the ops of
    tests/js/host_scenarios.json; the Python process host answers the same
    table in tests/test_aio_core_proc_engine.py (tests/js/engine_host_check.js)."""
    r = subprocess.run(
        [shutil.which("node"), os.path.join(REPO, "tests", "js", "engine_host_check.js"),
         sys.executable, REPO, str(tmp_path)],
        capture_output=True, text=True, encoding="utf-8", timeout=120)
    last = (r.stdout.strip().splitlines() or ["{}"])[-1]
    report = json.loads(last)
    failed = [c for c in report.get("checks", []) if not c["ok"]]
    assert r.returncode == 0 and report.get("ok"), (failed, report.get("error"), r.stderr[-2000:])
