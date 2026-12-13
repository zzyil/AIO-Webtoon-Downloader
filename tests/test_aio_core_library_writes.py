"""aio_core/library/writes.py + the folder leases in aio_core/queue.py (P3 S3).

Writes: cross-outs keep series-ledger.js applyIgnored's DELTA (checked against
its git 1d8e8b5 copy under node, tests/old_electron.py) and apply it to the ledger as it is on disk; save-meta keeps
main.js's merge rule; delete is refused outside the library, on the root, on a
junction, and while a download writes the series. Leases: the busy rule is
Device Sync's (series dir, or ledger URL), and a start whose folder is leased
waits in the queue until the lease is released.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess

import pytest

from aio_core.library.ledger_view import apply_ignored
from aio_core.library.writes import LibraryWrites
from aio_core.queue import QueueModel, StartPlan
from tests import old_electron

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NODE = shutil.which("node")


def write(path, data="x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(data)


def ledger_of(folder):
    with open(os.path.join(folder, ".aio_series.json"), encoding="utf-8") as f:
        return json.load(f)


class Model:
    """A real QueueModel behind the acquire/release API writes.py calls."""

    def __init__(self):
        self.starts = []
        self.timers = []
        self.events = []

        def build(item, run_id):
            a = item.get("args") or {}
            return StartPlan(["x"], "chapter", args=a, series_dir=a.get("seriesDir"))

        self.m = QueueModel(build, lambda item: {}, now_ms=lambda: 1)
        self.m.mode = "active"

    def drain(self):
        fx, self.m.effects = self.m.effects, []
        for e in fx:
            if e[0] == "start":
                self.starts.append(e[1])
            elif e[0] == "advance":
                self.timers.append(e[1])
            elif e[0] == "leases":
                self.events.append(self.m.lease_view())

    def acquire_lease(self, folders, urls, reason):
        r = self.m.acquire_lease(folders, urls, reason)
        self.drain()
        return r

    def release_lease(self, lid):
        self.m.release_lease(lid)
        self.drain()

    def enqueue(self, url, **args):
        r = self.m.enqueue(url, frozen=args)
        self.drain()
        return r


@pytest.fixture
def lib(tmp_path):
    root = str(tmp_path / "manga")
    os.makedirs(root)
    model = Model()
    events = []
    w = LibraryWrites(lambda: root, model, lambda m, p: events.append((m, p)))
    return root, w, model, events


# ── cross-outs ──

CASES = [
    ({}, "chapter", ["1", "2.50", " ", None], True),
    ({"chapters_ignored": ["3", "1"]}, "chapter", ["1"], False),
    ({"chapters_ignored": ["3"]}, "chapter", "3", False),
    ({"volumes": {"schema": 1, "downloaded": ["1"]}}, "volume", [2, "1"], True),
    ({"volumes": {"schema": 1, "downloaded": [], "ignored": ["2"]}}, "volume", ["2"], False),
    ({}, "volume", ["1"], False),
    ({"a": 1, "chapters_ignored": ["x", "10", "9"]}, "chapter", ["abc", "0x10", True], True),
]


@pytest.mark.skipif(not old_electron.available(), reason=f"needs node and git {old_electron.REV}")
def test_apply_ignored_matches_series_ledger_js():
    script = ("const L=require('./series-ledger.js');const c=JSON.parse(process.argv[1]);"
              "process.stdout.write(JSON.stringify(c.map(([m,k,i,g])=>{const r=L.applyIgnored(m,k,i,g);"
              "return [r.meta,r.ignored]})))")
    out = subprocess.run([NODE, "-e", script, json.dumps(CASES)], capture_output=True, text=True,
                         encoding="utf-8", check=True, cwd=old_electron.old_electron_dir())
    want = json.loads(out.stdout)
    got = [list(apply_ignored(m, k, i, g)) for m, k, i, g in CASES]
    assert json.loads(json.dumps(got)) == want
    # key order too: JSON.stringify of the JS object vs Python's dict order
    assert [list(m.keys()) for m, _ in got] == [list(m.keys()) for m, _ in want]


def test_cross_out_is_a_delta_on_the_ledger_as_it_is_now(lib):
    root, w, _, events = lib
    folder = os.path.join(root, "S")
    write(os.path.join(folder, ".aio_series.json"), json.dumps({"url": "u", "chapters_ignored": ["1"]}))
    assert w.set_ignored({"folderPath": folder, "chapters": ["2"], "ignored": True})["chaptersIgnored"] == ["1", "2"]
    # A download rewrote the ledger in between (adds chapters, keeps ignores):
    meta = ledger_of(folder)
    meta["chapters_downloaded"] = [1, 2, 3]
    write(os.path.join(folder, ".aio_series.json"), json.dumps(meta))
    r = w.set_ignored({"folderPath": folder, "chapters": ["1"], "ignored": False, "kind": "chapter"})
    assert r == {"ok": True, "kind": "chapter", "ignoredItems": ["2"], "chaptersIgnored": ["2"]}
    assert ledger_of(folder) == {"url": "u", "chapters_ignored": ["2"], "chapters_downloaded": [1, 2, 3]}
    v = w.set_ignored({"folderPath": folder, "chapters": ["4"], "ignored": True, "kind": "volume"})
    assert v == {"ok": True, "kind": "volume", "ignoredItems": ["4"]}
    assert ledger_of(folder)["volumes"] == {"schema": 1, "downloaded": [], "ignored": ["4"]}
    assert [m for m, _ in events] == ["library.changed"] * 3


def test_cross_out_refusals(lib, tmp_path):
    root, w, _, _ = lib
    missing = os.path.join(root, "NoLedger")
    os.makedirs(missing)
    assert w.set_ignored({"folderPath": missing, "chapters": ["1"], "ignored": True}) == {"ok": False, "error": "no_metadata"}
    bad = os.path.join(root, "Bad")
    write(os.path.join(bad, ".aio_series.json"), "{not json")
    assert w.set_ignored({"folderPath": bad, "chapters": ["1"], "ignored": True})["error"] == "invalid_metadata"
    assert open(os.path.join(bad, ".aio_series.json")).read() == "{not json"  # untouched
    assert w.set_ignored({"folderPath": os.path.join(root, "NoLedger"), "chapters": [], "ignored": True,
                          "kind": "page"}) == {"ok": False, "error": "bad_kind"}
    outside = str(tmp_path / "elsewhere")
    write(os.path.join(outside, ".aio_series.json"), "{}")
    assert "not inside the library" in w.set_ignored({"folderPath": outside, "chapters": ["1"], "ignored": True})["error"]


# ── save-meta ──

def test_save_meta_creates_merges_and_reads_the_hid_marker(lib):
    root, w, _, _ = lib
    folder = os.path.join(root, "Old")
    write(os.path.join(folder, "Old Ch 1.cbz"))
    write(os.path.join(folder, ".series_hid"), "  abc123\n")
    r = w.save_meta({"folderPath": folder, "metaData": {"url": "https://x/s", "title": "Old"}})
    assert r == {"ok": True, "meta": {"url": "https://x/s", "title": "Old", "hid": "abc123"}}
    assert ledger_of(folder) == r["meta"]
    r = w.save_meta({"folderPath": folder, "metaData": {"url": "https://x/t"}})
    assert r["meta"] == {"url": "https://x/t", "title": "Old", "hid": "abc123"}
    bare = os.path.join(root, "Bare")
    os.makedirs(bare)
    assert w.save_meta({"folderPath": bare, "metaData": {"url": "u"}})["meta"] == {"url": "u", "hid": None}


def test_save_meta_refuses_to_replace_a_corrupt_ledger(lib):
    root, w, _, _ = lib
    folder = os.path.join(root, "C")
    write(os.path.join(folder, ".aio_series.json"), '{"chapters_downloaded": [1, 2]')
    r = w.save_meta({"folderPath": folder, "metaData": {"url": "u"}})
    assert not r["ok"] and "cannot be read" in r["error"]
    assert open(os.path.join(folder, ".aio_series.json")).read() == '{"chapters_downloaded": [1, 2]'


# ── delete ──

def test_delete_removes_a_series_with_read_only_files(lib):
    root, w, model, events = lib
    folder = os.path.join(root, "Gone")
    write(os.path.join(folder, "a", "b.cbz"))
    os.chmod(os.path.join(folder, "a", "b.cbz"), stat.S_IREAD)
    assert w.delete({"folderPath": folder}) == {"ok": True}
    assert not os.path.exists(folder)
    assert model.m.leases == {} and model.events == [[{"folders": [folder], "reason": "deleting"}], []]
    assert events == [("library.changed", {"reason": "delete"})]
    assert w.delete({"folderPath": folder}) == {"ok": True}  # already gone


def test_delete_guards(lib, tmp_path):
    root, w, _, _ = lib
    assert "library folder itself" in w.delete({"folderPath": root})["error"]
    assert "not an absolute path" in w.delete({"folderPath": "manga/x"})["error"]
    outside = str(tmp_path / "outside")
    write(os.path.join(outside, "keep.txt"))
    assert "not inside the library" in w.delete({"folderPath": outside})["error"]
    assert "not inside the library" in w.delete({"folderPath": os.path.join(root, "..", "outside")})["error"]
    assert os.path.exists(os.path.join(outside, "keep.txt"))
    write(os.path.join(root, "stray.pdf"))
    assert "not a plain folder (file)" in w.delete({"folderPath": os.path.join(root, "stray.pdf")})["error"]


@pytest.mark.skipif(os.name != "nt", reason="junctions are Windows-only")
def test_delete_refuses_a_junction_and_keeps_its_target(lib, tmp_path):
    root, w, _, _ = lib
    target = str(tmp_path / "real")
    write(os.path.join(target, "precious.cbz"))
    link = os.path.join(root, "Linked")
    subprocess.run(["cmd", "/c", "mklink", "/J", link, target], check=True, capture_output=True)
    r = w.delete({"folderPath": link})
    assert not r["ok"] and "not a plain folder (link)" in r["error"]
    assert os.path.exists(os.path.join(target, "precious.cbz"))


def test_delete_refused_while_a_download_writes_the_series(lib):
    root, w, model, _ = lib
    by_dir = os.path.join(root, "ByDir")
    by_url = os.path.join(root, "ByUrl")
    other = os.path.join(root, "Other")
    for f in (by_dir, by_url, other):
        write(os.path.join(f, "x.cbz"))
    write(os.path.join(by_url, ".aio_series.json"), json.dumps({"url": "https://www.Site.com/s/1/"}))
    write(os.path.join(other, ".aio_series.json"), json.dumps({"url": "https://site.com/s/2"}))
    # Anchor run: series dir, in another spelling of the same folder (letter case
    # only where the file system ignores it).
    model.enqueue("https://a/1", seriesDir=by_dir.upper() if os.name == "nt" else by_dir + os.sep)
    model.m.enqueue(["https://SITE.com/s/1"], frozen={})  # queued behind the anchor
    model.m.start_now(model.m.items[0]["id"])  # extra run with a URL list
    model.drain()
    assert len(model.starts) == 2
    r = w.delete({"folderPath": by_dir})
    assert not r["ok"] and "a download is writing to this series" in r["error"]
    assert not w.delete({"folderPath": by_url})["ok"]
    assert w.delete({"folderPath": other}) == {"ok": True}  # a different series is not blocked
    assert os.path.exists(by_dir) and os.path.exists(by_url)


# ── leases in the queue ──

def test_a_download_for_a_leased_folder_waits_then_starts(tmp_path):
    folder = str(tmp_path / "S")
    os.makedirs(folder)
    model = Model()
    lease = model.acquire_lease([folder], ["https://x/s"], "merging")
    assert lease["ok"]
    assert model.enqueue("https://x/s/")["status"] == "queued"  # same series by URL
    assert model.starts == [] and model.m.anchor is None
    model.m.advance()
    model.drain()
    assert model.starts == [] and len(model.m.items) == 1  # still waiting at the head
    other = model.enqueue("https://y/other")  # a serial queue: it waits behind the head
    assert other["status"] == "queued"
    assert model.acquire_lease([folder], [], "deleting") == {"ok": False, "error": "folder_busy", "title": "merging"}
    model.release_lease(lease["lease"])
    assert model.timers == [0]
    model.m.advance()
    model.drain()
    assert len(model.starts) == 1 and model.m.items[0]["url"] == "https://y/other"


def test_a_run_without_series_dir_or_matching_url_does_not_block(tmp_path):
    model = Model()
    model.enqueue("https://x/other")
    assert model.acquire_lease([str(tmp_path / "S")], ["https://x/s"], "deleting")["ok"]
    assert model.acquire_lease([str(tmp_path / "T")], [None, ""], "deleting")["ok"]


# ── merge through writes.py (lease as the busy check) ──

def _series(root, name, url, chapters):
    folder = os.path.join(root, name)
    for c in chapters:
        write(os.path.join(folder, f"{name} Ch.{c:03d}.cbz"))
    write(os.path.join(folder, ".aio_series.json"), json.dumps({"url": url, "chapters_downloaded": chapters}))
    return folder


def test_merge_holds_a_lease_and_refuses_while_a_download_runs(lib):
    root, w, model, events = lib
    w._collate = lambda groups: [list(range(len(g["strings"]))) for g in groups]
    target = _series(root, "A", "https://x/a", [1])
    fork = _series(root, "A (2)", "https://x/a/", [2])
    opts = {"targetFolder": target, "sourceFolders": [fork]}
    dry = w.merge({"opts": {**opts, "dryRun": True}})
    assert dry["ok"] and dry["dryRun"] and dry["plans"][0]["moves"] == ["A (2) Ch.002.cbz"]
    assert model.m.leases == {} and events == []  # a dry run only checked
    model.enqueue("https://x/a")  # a download of the same series
    busy = w.merge({"opts": opts})
    assert busy == {"ok": False, "error": "download_running", "title": "https://x/a"}
    assert os.path.exists(fork)
    root2_model = Model()  # nothing running: the real merge leases both folders
    w._downloads = root2_model
    done = w.merge({"opts": {**opts, "dryRun": False}})
    assert done["ok"] and done["removed"] == [fork] and not os.path.exists(fork)
    assert [sorted(len(e[0]["folders"]) for e in [ev]) for ev in root2_model.events if ev] == [[2]]
    assert root2_model.m.leases == {} and events == [("library.changed", {"reason": "merge"})]
    assert ledger_of(target)["chapters_downloaded"] == ["1", "2"]  # labels, as the JS merge wrote


def test_a_merge_that_fails_midway_answers_merge_failed(lib, monkeypatch):
    root, w, model, events = lib
    w._collate = lambda groups: [list(range(len(g["strings"]))) for g in groups]
    target = _series(root, "B", "https://x/b", [1])
    fork = _series(root, "B (2)", "https://x/b", [2])
    import aio_core.library.merge as mg

    def locked(frm, to):
        raise PermissionError(13, "file in use", frm)
    monkeypatch.setattr(mg, "move_entry", locked)
    r = w.merge({"opts": {"targetFolder": target, "sourceFolders": [fork], "dryRun": False}})
    assert r["ok"] is False and r["error"] == "merge_failed" and "file in use" in r["message"]
    assert model.m.leases == {} and os.path.exists(fork)
    assert events == [("library.changed", {"reason": "merge"})]
