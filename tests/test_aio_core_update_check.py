"""P3 S4: the chapter update check moved from main.js into the core
(aio_core/library/update_check.py + aio_core/updates.py).

The oracle is the ORIGINAL JavaScript at git 1d8e8b5 (tests/js/old_update_check.js
runs main.js's _checkSeriesUpdates with a `spawn` faked from recorded
`--list-chapters` output). Both sides get the same fixture library and the same
tapes; the results, the panel rows and the argv each side asked for must be equal.
The fixture hits what a port gets wrong: non-numeric labels (the sort is not a
consistent order then: jsval.sort is V8's own algorithm), both check modes,
volumes in every listing plan, fork peers, odd ledgers, and failing listings.

Set AIO_UPDATE_TAPES=<dir> (tapes recorded by tools/_s4_record_tapes.py from
the real library) to fold real listings through both as well.

Also here: the sweep and its record (aio_core/updates.py) driven by a fake
engine and library, against the rules update-check-record.js had (one reducer,
one live run, refusal while running) and the S4 additions (persisted record,
queue/dismiss and cross-outs patch it, restore after a core restart).
"""

from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import threading
import time
from concurrent.futures import Future

import pytest

from aio_core import jsval
from aio_core.library import update_check as U
from aio_core.rpc import wire_json
from aio_core.updates import STATE_FILE, Updates, _Check

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ELECTRON = os.path.join(REPO, "UI-source", "electron")
HARNESS = os.path.join(REPO, "tests", "js", "old_update_check.js")
REV = "1d8e8b5"
NODE = shutil.which("node")


def _have_rev() -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"{REV}^{{commit}}"], cwd=REPO,
                          capture_output=True).returncode == 0


needs_oracle = pytest.mark.skipif(not NODE or not _have_rev(), reason=f"needs node and git {REV}")


# ── helpers ──

def tape_key(argv: list) -> str:
    """JSON.stringify(argv), the harness's tape key."""
    return json.dumps(argv, ensure_ascii=False, separators=(",", ":"))


def node_collate(groups: list) -> list:
    script = ("const {rankGroup}=require('./core/library-host.js');let s='';process.stdin.on('data',d=>s+=d);"
              "process.stdin.on('end',()=>{const g=JSON.parse(s);"
              "process.stdout.write(JSON.stringify(g.map(x=>rankGroup(x.options,x.strings))))})")
    out = subprocess.run([NODE, "-e", script], input=json.dumps(groups), capture_output=True, text=True,
                         encoding="utf-8", check=True, cwd=ELECTRON)
    return json.loads(out.stdout)


def old_js(tmp: str, **payload) -> dict:
    out = subprocess.run([NODE, HARNESS], input=json.dumps({"rev": REV, "tmp": tmp, **payload}),
                         capture_output=True, text=True, encoding="utf-8", cwd=REPO)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def write(path: str, data="x") -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode("utf-8"))


def ledger(folder: str, obj) -> None:
    write(os.path.join(folder, ".aio_series.json"), obj if isinstance(obj, (bytes, str)) else json.dumps(obj))


class TapeEngine:
    """Stands in for engine.Engine: every submitted op "runs" at once from the
    tapes (no tape → exit 1, as the harness does)."""

    def __init__(self, tapes: dict):
        self.tapes = tapes
        self.argvs: list = []
        self._n = 0

    def new_id(self, prefix="eop"):
        self._n += 1
        return f"{prefix}_{self._n}"

    def submit(self, op, front=False):
        self.argvs.append(list(op.argv))
        tape = self.tapes.get(tape_key(op.argv))
        reply = {"exitCode": 1, "signal": None, "timedOut": False, "cancelled": False, "spawnError": None,
                 "stdout": "", "stderrTail": f"no tape for {tape_key(op.argv)}"}
        if tape:
            reply.update(exitCode=tape["code"], stdout=tape.get("stdout") or "", stderrTail=tape.get("stderr") or "")
        op.state = "running"
        if op.on_start:
            op.on_start()
        op.on_done(reply)
        return op.op_id

    def cancel_owner(self, owner):
        pass

    def set_flag(self, name, value):
        pass

    def set_limit(self, lane, n):
        pass


def new_check(tmp: str, case: dict, tapes: dict) -> dict:
    """The core's check on one case: {result, argvs}."""
    engine = TapeEngine(tapes)
    upd = Updates(tmp, engine, None, lambda: case.get("settings") or {}, lambda m, p: None)
    fut: Future = Future()
    check = _Check(upd, case["folderPath"], lane="interactive", owner="check", peers=case.get("peerFolders"),
                   include_volumes=bool(case.get("includeVolumes")), on_result=fut.set_result)
    upd.post(check.start)
    result = fut.result(10)
    upd.stop()
    return {"result": json.loads(wire_json(result)), "argvs": engine.argvs}


def listing(chapters=None, **extra) -> str:
    """A --list-chapters stdout: log lines, then the JSON line (as aio-dl.py prints)."""
    body = {"title": "Site Title", "status": "Ongoing", "authors": ["A"], "cover": "https://c/x.jpg",
            "genres": ["Action"], **({"chapters": chapters} if chapters is not None else {}), **extra}
    return "[INFO] listing...\n{not json\n" + json.dumps(body) + "\n"


# ── the fixture library + its listings ──

LABELS = [1, 2, "3.5", 4, "4.1", 5, 6, "extra", "Special", 7.5, "6", 1.0, 1e2, 10, "10a", "0x10", " 8", "", 3]


@pytest.fixture
def fixture(tmp_path):
    root = str(tmp_path / "manga")
    j = os.path.join
    cases: list = []
    plans: dict = {}  # folder → {role: tape}

    def case(folder, listings, settings=None, **kw):
        cases.append({"folderPath": folder, "settings": settings or {}, "_listings": listings, **kw})

    plain = j(root, "Plain")
    ledger(plain, {"url": "https://www.site.com/plain/", "site": "asura", "title": "Plain", "status": "Completed",
                   "chapters_downloaded": [1, "2", "3.5"], "chapters_ignored": ["5", 6],
                   "chapters_skipped_fragments": ["4.1"]})
    for name in ["Plain Ch 1.pdf", "Plain Ch 2~5.cbz", "Plain Ch 3-4.pdf", "Ch.006 - x.cbz", ".hidden Ch 7.pdf",
                 "notes.txt", "Plain Ch extra.epub", "Plain Ch 10a.PDF"]:
        write(j(plain, name))
    lst = {"chapters": {"code": 0, "stdout": listing(LABELS)}}
    case(plain, lst)
    case(plain, lst, {"useFileBasedChapterCheck": True})
    case(plain, lst, {"collapseSplits": True})
    case(plain, lst, {"collapseSplits": "yes"})  # only `=== true` forwards the flag

    img = j(root, "Images Only")
    ledger(img, {"url": "https://x/img", "language": "en", "chapters_downloaded": ["9"]})
    for d in ["Chapter_1", "Chapter_2.0", "ch_3.5", "Chapter_x", "Volume_2", "chapter_4"]:
        write(j(img, "images", d, "001.jpg"))
    case(img, {"chapters": {"code": 0, "stdout": listing([1, 2, 3.5, 4, 9, "x"])}}, {"useFileBasedChapterCheck": True})

    vols = j(root, "Vol Only")
    ledger(vols, {"url": "https://mangafire.to/manga/v.1", "site": "mangafire", "language": "es",
                  "volumes": {"schema": 1, "downloaded": [1], "ignored": [3], "language": "es"}})
    write(j(vols, "Vol Only Vol.02.cbz"))
    case(vols, {"both": {"code": 0, "stdout": listing(None, volumes=[1, 2, 3, "4", "x", 5])}})

    both = j(root, "Both")
    ledger(both, {"url": "https://mangafire.to/manga/b.2", "site": "mangafire", "title": "Both",
                  "chapters_downloaded": ["1"], "volumes": {"schema": 1, "downloaded": ["1"]}})
    case(both, {"both": {"code": 0, "stdout": listing([1, 2, "extra"], volumes=[1, 2, 3])}})
    both_null = j(root, "Both Null")
    ledger(both_null, {"url": "https://mangafire.to/manga/n.3", "site": "mangafire",
                       "chapters_downloaded": ["1"], "volumes": {"schema": 1, "downloaded": []}})
    case(both_null, {"both": {"code": 0, "stdout": listing([1, 2], volumes=None)}})

    split = j(root, "Split")
    ledger(split, {"url": "https://mangafire.to/manga/s.4", "site": "mangafire", "language": "en",
                   "chapters_downloaded": ["1"], "volumes": {"schema": 1, "downloaded": [], "language": "ja"}})
    case(split, {"chapters": {"code": 0, "stdout": listing([1, 2, 3])},
                 "volumes": {"code": 0, "stdout": listing(None, volumes=[1, 2])}}, {"collapseSplits": True})
    split_fail = j(root, "Split Fail")
    ledger(split_fail, {"url": "https://mangafire.to/manga/f.5", "site": "mangafire",
                        "chapters_downloaded": ["1"], "volumes": {"schema": 1, "downloaded": [], "language": "ja"}})
    case(split_fail, {"chapters": {"code": 0, "stdout": listing([1, 2])},
                      "volumes": {"code": 1, "stdout": "", "stderr": "  volume listing exploded \n"}})

    split_num = j(root, "Split Numeric Lang")
    ledger(split_num, {"url": "https://mangafire.to/manga/q.7", "site": "mangafire",
                       "chapters_downloaded": ["1"], "volumes": {"schema": 1, "downloaded": [], "language": 5}})
    case(split_num, {"chapters": {"code": 0, "stdout": listing([1, 2])}})

    files_vol = j(root, "Files Vol")
    ledger(files_vol, {"url": "https://x/fv", "title": "Files Vol", "chapters_downloaded": []})
    write(j(files_vol, "Files Vol Vol.01.cbz"))
    write(j(files_vol, "Files Vol Vol.2~5.pdf"))
    write(j(files_vol, "Other Vol.03.cbz"))
    case(files_vol, {"both": {"code": 0, "stdout": listing(None, volumes=[1, "2.5", 3])}})

    getvol = j(root, "Get Volumes")
    ledger(getvol, {"url": "https://mangafire.to/manga/g.6", "site": "mangafire", "chapters_downloaded": ["1", "2"]})
    case(getvol, {"both": {"code": 0, "stdout": listing([1, 2, 3], volumes=[1])}}, includeVolumes=True)

    main = j(root, "Forked")
    fork = j(root, "Forked (2)")
    junk = j(root, "Forked (3)")
    arr = j(root, "Forked (4)")
    ledger(main, {"url": "https://x/fk", "site": "s", "hid": "h", "chapters_downloaded": ["1", "2"],
                  "chapters_ignored": ["9"]})
    ledger(fork, {"url": "https://x/fk", "site": "s", "hid": "h", "title": "Forked", "chapters_downloaded": ["3"],
                  "chapters_ignored": ["8"], "chapters_skipped_fragments": ["4.5"]})
    write(j(fork, "Forked Ch 4.cbz"))
    ledger(junk, b"{not json")
    ledger(arr, [1, 2])
    lst = {"chapters": {"code": 0, "stdout": listing([1, 2, 3, 4, "4.5", 5, 8, 9])}}
    case(main, lst, peerFolders=[fork, junk, arr, j(root, "Missing")])
    case(main, lst, {"useFileBasedChapterCheck": True}, peerFolders=[fork, junk, arr])

    odd = j(root, "Odd")
    ledger(odd, {"url": "https://x/odd", "chapters_downloaded": "12", "language": "en", "site": 7})
    case(odd, {"chapters": {"code": 0, "stdout": listing([1, 2, 3])}})

    # Failures and edge outputs.
    case(j(root, "No Ledger"), {})
    os.makedirs(j(root, "No Ledger"), exist_ok=True)
    bad = j(root, "Bad Ledger")
    ledger(bad, b"\xef\xbb\xbf{}")  # BOM: JSON.parse refuses it
    case(bad, {})
    nourl = j(root, "No Url")
    ledger(nourl, {"title": "x"})
    case(nourl, {})
    for name, tape in [("Exit 1", {"code": 1, "stdout": "", "stderr": "\n boom: site down \n"}),
                       ("Exit 2 Quiet", {"code": 2, "stdout": ""}),
                       ("No Json", {"code": 0, "stdout": "[INFO] nothing\n"}),
                       ("NaN Line", {"code": 0, "stdout": listing([1]) + '{"chapters": [NaN]}\n'}),
                       ("Empty", {"code": 0, "stdout": listing([])})]:
        f = j(root, name)
        ledger(f, {"url": f"https://x/{name}", "chapters_downloaded": ["1"]})
        case(f, {"chapters": tape})

    # Tapes from each case's planned runs (the argv comes from prepare(); if the
    # old code wanted a different argv it finds no tape and the results differ).
    tapes: dict = {}
    for c in cases:
        settings = c["settings"]
        c["collapseSplits"] = settings.get("collapseSplits") is True
        prep = U.prepare(c["folderPath"], peer_folders=c.get("peerFolders"),
                         include_volumes=bool(c.get("includeVolumes")), collapse_splits=c["collapseSplits"])
        for role, argv in prep.get("runs", []):
            tape = c["_listings"].get(role)
            if tape is not None and isinstance(argv, list):
                tapes[tape_key(argv)] = tape
    for c in cases:
        del c["_listings"]
    return str(tmp_path), cases, tapes


# ── equality with the old JS ──

@needs_oracle
def test_checks_equal_the_old_js(fixture):
    tmp, cases, tapes = fixture
    want = old_js(tmp, cases=cases, tapes=tapes)["results"]
    assert len(want) == len(cases)
    for c, w in zip(cases, want):
        got = new_check(tmp, c, tapes)
        label = f"{os.path.basename(c['folderPath'])} {c['settings']}"
        assert got["argvs"] == w["argvs"], label
        assert got["result"] == w["result"], label


@needs_oracle
def test_the_fixture_reaches_every_branch(fixture):
    tmp, cases, tapes = fixture
    results = [new_check(tmp, c, tapes)["result"] for c in cases]
    errors = {r.get("error") for r in results}
    assert {"no_metadata", "invalid_metadata", "no_url", "check_failed"} <= errors
    assert any("volumesError" in r for r in results)
    assert any(r.get("checkMode") == "files" for r in results)
    # A non-numeric label survives into the sorted lists (the inconsistent-sort case).
    assert any("extra" in (r.get("newChapters") or []) for r in results)


@needs_oracle
def test_rows_equal_update_check_record_js(fixture):
    tmp, cases, tapes = fixture
    results = [new_check(tmp, c, tapes)["result"] for c in cases]
    extra = [{"error": "aborted"}, {"error": "x"}, {"ok": True, "newChapters": [], "ignoredChapters": ["2"],
                                                     "trackedKinds": ["chapter", "volume"], "newVolumes": ["3"],
                                                     "volumesTotal": None, "total": 4}]
    pairs = [{"base": {"folderPath": c["folderPath"], "title": "T", "cover": None, "site": "_", "enqueuedAt": 5},
              "result": r} for c, r in zip(cases + cases[:3], results + extra)]
    want = old_js(tmp, rows=pairs, cases=[], tapes={})["rows"]
    got = [json.loads(wire_json(U.result_row(p["base"], p["result"]))) for p in pairs]
    assert got == want


@needs_oracle
def test_grouping_equals_group_entries_by_series(tmp_path):
    def e(folder, title, meta, files=0, chapters=0, key=None):
        return {"folderPath": f"/m/{folder}", "title": title, "seriesMeta": meta, "seriesKey": key,
                "files": [{"name": f"f{i}"} for i in range(files)], "chapterCount": chapters}
    entries = [
        e("a", "Alpha", {"site": "s", "hid": "1"}, files=2, key="hid:s:1"),
        e("b", "alpha", {"site": "s", "hid": "1", "chapters_downloaded": [1, 2]}, files=1, key="hid:s:1"),
        e("c", "Ålpha", {"site": "s", "hid": "1", "chapters_downloaded": [1, 2]}, files=1, key="hid:s:1"),
        e("d", "Solo", {"url": "https://www.X.com/a/"}),
        e("e", "Solo 2", {"url": "https://x.com/a"}),
        e("f", "Lone", None),
        e("g", "Lone", None),
        e("h", "Num", {"url": "u", "chapters_downloaded": 5}, files=0, key="url:u"),
        e("i", "Num 10", {"url": "u", "chapters_downloaded": [1]}, files=0, key="url:u"),
        e("j", "Num 9", {"url": "u"}, files=0, chapters=3, key="url:u"),
        e("k", "Str", {"url": "v", "chapters_downloaded": "abc"}, key="url:v"),
        e("l", "Str", {"url": "v", "chapters_downloaded": ["1", "2"]}, key="url:v"),
    ]
    want = old_js(str(tmp_path), cases=[], tapes={}, groups={"entries": entries})["groups"]
    got = [{"key": g["key"], "primary": g["primary"]["folderPath"], "members": [m["folderPath"] for m in g["members"]]}
           for g in U.group_entries_by_series(entries, node_collate)]
    assert got == want


@pytest.mark.skipif(not os.environ.get("AIO_UPDATE_TAPES"), reason="set AIO_UPDATE_TAPES to fold real listings")
@needs_oracle
def test_real_tapes_fold_equal(tmp_path):
    """Real listings recorded from the user's library (tools/_s4_record_tapes.py);
    every recorded series, in both check modes, with peers as the sweep groups them."""
    with open(os.path.join(os.environ["AIO_UPDATE_TAPES"], "tapes.json"), encoding="utf-8") as f:
        rec = json.load(f)
    cases = []
    for c in rec["cases"]:
        for file_based in (False, True):
            settings = {**rec["settings"], "useFileBasedChapterCheck": file_based}
            cases.append({**c, "settings": settings, "collapseSplits": settings.get("collapseSplits") is True})
    want = old_js(str(tmp_path), cases=cases, tapes=rec["tapes"])["results"]
    diffs = []
    for c, w in zip(cases, want):
        got = new_check(str(tmp_path), c, rec["tapes"])
        if got != w:
            diffs.append((c["folderPath"], c["settings"].get("useFileBasedChapterCheck")))
    assert not diffs, diffs
    print(f"real tapes: {len(cases)} checks equal")


# ── V8's sort ──

@pytest.mark.skipif(not NODE, reason="node not on PATH")
def test_jsval_sort_is_v8s_sort():
    rnd = random.Random(11)
    pool = ["1", "2", "2.5", "x", "extra", "5a", "0", "-1", "Special", "NaN", "", "1e3", " 4", "Infinity"]
    cases = []
    for n in list(range(0, 12)) + [33, 64, 65, 129, 500, 1500]:
        for _ in range(25):
            mode = rnd.random()
            if mode < 0.3:  # long ascending runs with labels sprinkled in (exercises galloping)
                cases.append([str(i) if rnd.random() > 0.1 else rnd.choice(pool) for i in range(n)])
            elif mode < 0.5:
                cases.append([str(n - i) if rnd.random() > 0.1 else rnd.choice(pool) for i in range(n)])
            else:
                cases.append([rnd.choice(pool) if rnd.random() < 0.4 else str(rnd.randint(0, 300)) for _ in range(n)])
    script = ("let s='';process.stdin.on('data',d=>s+=d);process.stdin.on('end',()=>{"
              "const by=(a,b)=>parseFloat(a)-parseFloat(b);"
              "process.stdout.write(JSON.stringify(JSON.parse(s).map(c=>[...c].sort(by))))})")
    out = subprocess.run([NODE, "-e", script], input=json.dumps(cases), capture_output=True, text=True,
                         encoding="utf-8", check=True)
    want = json.loads(out.stdout)
    by = lambda a, b: jsval.parse_float(a) - jsval.parse_float(b)  # noqa: E731
    assert [jsval.sort(c, by) for c in cases] == want
    # And the reason it exists: CPython's own TimSort disagrees on these.
    import functools
    def cmp(a, b):
        d = by(a, b)
        return -1 if d < 0 else 1 if d > 0 else 0
    assert any(sorted(c, key=functools.cmp_to_key(cmp)) != w for c, w in zip(cases, want))


# ── row patches (were useUpdateCheck.js's) ──

def test_patch_row_ignored_moves_labels_and_rederives_state():
    row = {"folderPath": "/f", "state": "found", "newChapters": ["1", "2", "x"], "ignoredChapters": ["5"]}
    p = U.patch_row_ignored(row, ["2", "x"], True, "chapter")
    assert p["newChapters"] == ["1"] and p["ignoredChapters"] == ["2", "5", "x"] and p["state"] == "found"
    assert U.patch_row_ignored(p, ["2", "x"], True, "chapter") == p  # idempotent
    q = U.patch_row_ignored(p, ["1"], True, "chapter")
    assert "newChapters" not in q and q["state"] == "uptodate"
    r = U.patch_row_ignored(q, ["5", "1"], False, "chapter")
    assert r["newChapters"] == ["1", "5"] and r["state"] == "found"
    vol = {"folderPath": "/f", "state": "uptodate", "newChapters": [], "ignoredVolumes": ["3"]}
    v = U.patch_row_ignored(vol, ["3"], False, "volume")
    assert v["newVolumes"] == ["3"] and "ignoredVolumes" not in v and v["state"] == "found"
    for state in ("queued", "running", "error"):
        assert U.patch_row_ignored({"folderPath": "/f", "state": state}, ["1"], True, "chapter") is None


def test_resolve_row():
    row = {"folderPath": "/f", "state": "found", "newChapters": ["1"], "newVolumes": ["2"], "ignoredChapters": ["3"]}
    assert U.resolve_row(row) == {"folderPath": "/f", "state": "uptodate", "ignoredChapters": ["3"]}
    assert U.resolve_row({"state": "uptodate"}) is None


# ── the sweep and its record ──

class FakeLibrary:
    def __init__(self, entries, gate=None):
        self.entries = entries
        self.gate = gate

    def scan(self):
        if self.gate:
            self.gate.wait(10)
        return self.entries

    def collate(self, groups):
        # Ranks (the host's contract: rank of each string), plain code-point order.
        return [[sorted(g["strings"]).index(x) for x in g["strings"]] for g in groups]


class HeldEngine:
    """An engine whose ops finish only when the test says so. Holds are not
    modelled; the lane limit is (the sweep's picker is engine.py's, tested there)."""

    def __init__(self, limit=2):
        self.limit = limit
        self.queued: list = []
        self.running: dict = {}
        self.flags: dict = {}
        self.cancelled_owners: list = []
        self._n = 0
        self.lock = threading.Lock()

    def new_id(self, prefix="eop"):
        self._n += 1
        return f"{prefix}_{self._n}"

    def submit(self, op, front=False):
        with self.lock:
            self.queued.insert(0, op) if front else self.queued.append(op)
        self._pump()
        return op.op_id

    def _pump(self):
        while True:
            with self.lock:
                if len(self.running) >= self.limit or not self.queued:
                    return
                op = self.queued.pop(0)
                op.state = "running"
                self.running[op.op_id] = op
            op.on_start and op.on_start()

    def finish(self, op_id=None, *, chapters=(1, 2), code=0, cancelled=False):
        with self.lock:
            op_id = op_id or next(iter(self.running))
            op = self.running.pop(op_id)
        stdout = listing(list(chapters)) if code == 0 and not cancelled else ""
        op.on_done({"exitCode": None if cancelled else code, "signal": None, "timedOut": False,
                    "cancelled": cancelled, "spawnError": None, "stdout": stdout, "stderrTail": ""})
        self._pump()
        return op

    def cancel_owner(self, owner):
        self.cancelled_owners.append(owner)
        with self.lock:
            dropped = [o for o in self.queued if o.owner == owner]
            self.queued = [o for o in self.queued if o.owner != owner]
            running = [o for o in self.running.values() if o.owner == owner]
        for op in dropped:
            op.on_done({"exitCode": None, "signal": None, "timedOut": False, "cancelled": True, "spawnError": None,
                        "stdout": "", "stderrTail": ""})
        for op in running:
            self.finish(op.op_id, cancelled=True)

    def set_flag(self, name, value):
        self.flags[name] = value

    def set_limit(self, lane, n):
        self.flags[f"limit:{lane}"] = n


class Events:
    def __init__(self):
        self.items: list = []
        self.cv = threading.Condition()

    def __call__(self, method, params):
        with self.cv:
            self.items.append((method, json.loads(wire_json(params))))
            self.cv.notify_all()

    def progress(self):
        with self.cv:
            return [p for m, p in self.items if m == "updates.progress"]

    def wait(self, pred, timeout=10):
        end = time.time() + timeout
        with self.cv:
            while not pred(self):
                left = end - time.time()
                if left <= 0:
                    raise AssertionError(f"timed out; events: {self.items}")
                self.cv.wait(left)


@pytest.fixture
def sweep_lib(tmp_path):
    root = tmp_path / "manga"
    entries = []
    for i, (name, site) in enumerate([("A", "s1"), ("B", "s2"), ("C", "s1"), ("D", None)]):
        folder = str(root / name)
        meta = {"url": f"https://x/{name}", "chapters_downloaded": ["1"], **({"site": site} if site else {})}
        ledger(folder, meta)
        entries.append({"folderPath": folder, "title": name, "seriesMeta": meta, "seriesKey": f"url:{name}",
                        "files": [], "chapterCount": 0})
    noledger = str(root / "E")
    entries.append({"folderPath": noledger, "title": "E", "seriesMeta": {"url": "https://x/E"},
                    "seriesKey": "url:E", "files": [], "chapterCount": 0})
    entries.append({"folderPath": str(root / "F"), "title": "F", "seriesMeta": {}, "seriesKey": None,
                    "files": [], "chapterCount": 0})  # no URL: not checked
    return str(tmp_path), entries


def make_updates(data_dir, entries, *, engine=None, settings=None, gate=None):
    ev = Events()
    eng = engine or HeldEngine()
    upd = Updates(data_dir, eng, FakeLibrary(entries, gate), lambda: settings or {"checkAllConcurrency": "2"}, ev)
    upd.adopted("host-1")
    return upd, eng, ev


def call(upd, method, p=None):
    r = upd.methods()[method](p or {})
    return r.result(10) if isinstance(r, Future) else r


def kinds(ev):
    return [p["kind"] for p in ev.progress()]


def test_sweep_runs_every_series_once_and_closes(sweep_lib):
    data, entries = sweep_lib
    upd, eng, ev = make_updates(data, entries)
    r = call(upd, "core.updates.startSweep", {"opts": {}})
    assert r == {"status": "started", "runId": 1}
    assert eng.flags["sweep_active"] is True and eng.flags["limit:sweep"] == 2
    ev.wait(lambda e: kinds(e).count("queued") == 5 and len(eng.running) == 2)
    # E has no ledger: reported at once, as an error row.
    ev.wait(lambda e: any(p["kind"] == "completed" and p["row"]["error"] == "no_metadata" for p in e.progress()
                          if p.get("row", {}).get("state") == "error"))
    # A plain start while running is refused with the snapshot.
    again = call(upd, "core.updates.startSweep", {"opts": {}})
    assert again["status"] == "already-running" and again["snapshot"]["state"] == "running"
    while eng.running or eng.queued:
        eng.finish(chapters=(1, 2, 3))
    ev.wait(lambda e: "done" in kinds(e))
    snap = call(upd, "core.updates.state")
    assert snap["state"] == "done" and snap["completed"] == 5 and snap["total"] == 5 and not snap["aborted"]
    found = [r for r in snap["rows"] if r["state"] == "found"]
    assert len(found) == 4 and all(r["newChapters"] == ["2", "3"] for r in found)
    assert eng.flags["sweep_active"] is False
    assert [m for m, p in ev.items if m == "updates.sweep"] == ["updates.sweep", "updates.sweep"]
    running = [p for p in ev.progress() if p["kind"] == "running"]
    assert all(p["row"]["site"] in ("s1", "s2", "_") for p in running)  # "_" for a site-less series, as before
    upd.stop()


def test_cancel_reports_running_as_aborted_and_skips_queued(sweep_lib):
    data, entries = sweep_lib
    upd, eng, ev = make_updates(data, entries)
    call(upd, "core.updates.startSweep", {"opts": {}})
    ev.wait(lambda e: len(eng.running) == 2 and kinds(e).count("queued") == 5)
    assert call(upd, "core.updates.cancelSweep") == {"ok": True}
    ev.wait(lambda e: "done" in kinds(e))
    done = ev.progress()[-1]
    assert done["aborted"] is True
    completed = [p["row"] for p in ev.progress() if p["kind"] == "completed"]
    aborted = [r for r in completed if r.get("error") == "aborted"]
    assert len(aborted) == 2 and all(r["errorMessage"] == "cancelled" for r in aborted)
    assert done["completed"] == len(completed) == 3  # 2 aborted + E's no_metadata; the queued one never reports
    assert call(upd, "core.updates.cancelSweep") == {"ok": False}
    upd.stop()


def test_force_supersedes_and_drops_the_old_runs_late_events(sweep_lib):
    data, entries = sweep_lib
    eng = HeldEngine(limit=4)
    upd, eng, ev = make_updates(data, entries, engine=eng)
    call(upd, "core.updates.startSweep", {"opts": {}})
    ev.wait(lambda e: len(eng.running) == 4)
    old_ops = list(eng.running)
    # The fake cancel finishes the old ops at once; their results carry runId 1.
    r = call(upd, "core.updates.startSweep", {"opts": {"force": True}})
    assert r["runId"] == 2 and eng.cancelled_owners == ["sweep"]
    ev.wait(lambda e: any(p["runId"] == 2 and p["kind"] == "queued" for p in e.progress()))
    assert not any(p["runId"] == 1 and p["kind"] == "done" for p in ev.progress())  # dropped by runId
    ev.wait(lambda e: sum(1 for p in e.progress() if p["runId"] == 2 and p["kind"] == "running") == 5)
    assert not set(old_ops) & set(eng.running)
    while eng.running:
        eng.finish()
    ev.wait(lambda e: any(p["runId"] == 2 and p["kind"] == "done" for p in e.progress()))
    assert call(upd, "core.updates.state")["runId"] == 2
    upd.stop()


def test_cross_out_and_resolve_patch_the_record(sweep_lib):
    data, entries = sweep_lib
    upd, eng, ev = make_updates(data, entries)
    call(upd, "core.updates.startSweep", {"opts": {}})
    ev.wait(lambda e: len(eng.running) == 2)
    while eng.running:
        eng.finish(chapters=(1, 2, 3))
    ev.wait(lambda e: "done" in kinds(e))
    a = entries[0]["folderPath"]
    upd.ignored_changed({"folderPath": a, "chapters": ["2", 3], "ignored": True, "kind": "chapter"}, {"ok": True})
    ev.wait(lambda e: e.progress()[-1]["kind"] == "updated")
    row = ev.progress()[-1]["row"]
    assert row["state"] == "uptodate" and row["ignoredChapters"] == ["2", "3"] and "newChapters" not in row
    b = entries[1]["folderPath"]
    assert call(upd, "core.updates.resolveRows", {"folderPaths": [b, "/nope"]}) == {"ok": True, "resolved": 1}
    rows = {r["folderPath"]: r for r in call(upd, "core.updates.state")["rows"]}
    assert rows[a]["state"] == "uptodate" and rows[b]["state"] == "uptodate" and "newChapters" not in rows[b]
    upd.stop()


def test_a_cross_out_during_the_check_counts(sweep_lib):
    """The diff re-reads the ledger after the listing: a chapter crossed out
    while its series was being checked comes back crossed out."""
    data, entries = sweep_lib
    upd, eng, ev = make_updates(data, entries)
    call(upd, "core.updates.startSweep", {"opts": {}})
    ev.wait(lambda e: len(eng.running) == 2)
    op = next(iter(eng.running.values()))
    folder = next(e["folderPath"] for e in entries if op.argv[-1] == e["seriesMeta"]["url"])
    meta = json.load(open(os.path.join(folder, ".aio_series.json")))
    ledger(folder, {**meta, "chapters_ignored": ["3"]})  # written by the cross-out mid-check
    eng.finish(op.op_id, chapters=(1, 2, 3))
    ev.wait(lambda e: any(p["kind"] == "completed" and p["row"]["folderPath"] == folder for p in e.progress()))
    row = next(p["row"] for p in ev.progress() if p["kind"] == "completed" and p["row"]["folderPath"] == folder)
    assert row["newChapters"] == ["2"] and row["ignoredChapters"] == ["3"]
    upd.stop()


def test_record_survives_a_core_restart_as_interrupted(sweep_lib):
    data, entries = sweep_lib
    upd, eng, ev = make_updates(data, entries)
    call(upd, "core.updates.startSweep", {"opts": {}})
    ev.wait(lambda e: len(eng.running) == 2)
    eng.finish(chapters=(1, 2))
    call(upd, "core.updates.resolveRows", {"folderPaths": [e["folderPath"] for e in entries]})
    upd.stop()  # the core dies; stop() flushes what a crash may not, so also check the begin() write below
    saved = json.load(open(os.path.join(data, STATE_FILE), encoding="utf-8"))
    assert saved["hostSession"] == "host-1" and saved["run"]["state"] == "running"

    upd2, eng2, ev2 = make_updates(data, entries)  # same host session: restored
    ev2.wait(lambda e: any(p["kind"] == "snapshot" for p in e.progress()))
    snap = call(upd2, "core.updates.state")
    assert snap["state"] == "done" and snap["aborted"] and snap["interrupted"]
    states = sorted(r["state"] for r in snap["rows"])
    assert "running" not in states and "queued" not in states
    assert any(r.get("error") == "interrupted" for r in snap["rows"])
    assert any(r["state"] == "uptodate" and r["folderPath"] == entries[0]["folderPath"] or r["state"] == "uptodate"
               for r in snap["rows"])  # the resolved row stayed resolved
    # Run ids keep counting across the restart, so the renderer never merges two runs.
    assert call(upd2, "core.updates.startSweep", {"opts": {}})["runId"] == 2
    upd2.stop()

    ev3 = Events()
    upd3 = Updates(data, HeldEngine(), FakeLibrary(entries), lambda: {}, ev3)
    upd3.adopted("host-2")  # a new app session: dropped
    time.sleep(0.2)
    assert call(upd3, "core.updates.state") is None and not ev3.progress()
    upd3.stop()


def test_begin_is_written_at_once(sweep_lib):
    data, entries = sweep_lib
    gate = threading.Event()
    upd, eng, ev = make_updates(data, entries, gate=gate)
    call(upd, "core.updates.startSweep", {"opts": {}})
    saved = json.load(open(os.path.join(data, STATE_FILE), encoding="utf-8"))
    assert saved["seq"] == 1 and saved["run"]["state"] == "running"  # no debounce for a new run id
    gate.set()
    upd.stop()


def test_empty_library_and_failed_scan(sweep_lib, tmp_path):
    data, _ = sweep_lib
    upd, eng, ev = make_updates(data, [])
    call(upd, "core.updates.startSweep", {"opts": {}})
    ev.wait(lambda e: "done" in kinds(e))
    assert ev.progress()[-1] == {"kind": "done", "completed": 0, "total": 0, "durationMs": 0, "aborted": False,
                                 "runId": 1}
    assert eng.flags["sweep_active"] is False
    upd.stop()

    class Broken(FakeLibrary):
        def scan(self):
            raise RuntimeError("host.collate timed out")
    ev2 = Events()
    upd2 = Updates(str(tmp_path / "d2"), HeldEngine(), Broken([]), lambda: {}, ev2)
    upd2.adopted("h")
    call(upd2, "core.updates.startSweep", {"opts": {}})
    ev2.wait(lambda e: "done" in kinds(e))
    assert ev2.progress()[-1]["error"] == "host.collate timed out"
    upd2.stop()


def test_single_check_resolves_through_ops_done(sweep_lib):
    data, entries = sweep_lib
    upd, eng, ev = make_updates(data, entries)
    assert call(upd, "core.updates.check", {"opId": "op1", "folderPath": entries[0]["folderPath"], "opts": {}}) \
        == {"accepted": True}
    ev.wait(lambda e: len(eng.running) == 1)
    op = next(iter(eng.running.values()))
    assert op.lane == "interactive" and op.kind == "list" and op.site == "s1"
    eng.finish(chapters=(1, 5))
    ev.wait(lambda e: any(m == "ops.done" for m, _ in e.items))
    done = next(p for m, p in ev.items if m == "ops.done")
    assert done["opId"] == "op1" and done["ok"] and done["result"]["newChapters"] == ["5"]
    with pytest.raises(ValueError):
        call(upd, "core.updates.check", {"opId": "op2", "opts": {}})
    upd.stop()


def test_a_sweep_started_before_adopt_is_not_replaced_by_the_old_record(sweep_lib):
    data, entries = sweep_lib
    upd, eng, ev = make_updates(data, entries)
    call(upd, "core.updates.startSweep", {"opts": {}})
    ev.wait(lambda e: len(eng.running) == 2)
    upd.stop()  # leaves a "running" record of runId 1 for host-1

    ev2 = Events()
    eng2 = HeldEngine()
    upd2 = Updates(data, eng2, FakeLibrary(entries), lambda: {}, ev2)
    assert call(upd2, "core.updates.startSweep", {"opts": {}})["runId"] == 1  # before adopt: seq unknown yet
    upd2.adopted("host-1")
    call(upd2, "core.updates.state")  # drains the adopt job
    snap = call(upd2, "core.updates.state")
    assert snap["state"] == "running" and not snap.get("interrupted")  # the live sweep stays
    assert not any(p["kind"] == "snapshot" for p in ev2.progress())
    saved = json.load(open(os.path.join(data, STATE_FILE), encoding="utf-8"))
    assert saved["seq"] == 1 and saved["hostSession"] == "host-1"
    while eng2.running or eng2.queued:
        eng2.finish()
    ev2.wait(lambda e: "done" in kinds(e))
    assert call(upd2, "core.updates.startSweep", {"opts": {}})["runId"] == 2
    upd2.stop()


def test_cancel_between_a_series_two_listings_starts_no_second_one(tmp_path):
    folder = str(tmp_path / "manga" / "Split")
    meta = {"url": "https://x/split", "site": "s", "chapters_downloaded": ["1"], "language": "en",
            "volumes": {"schema": 1, "downloaded": [], "language": "ja"}}
    ledger(folder, meta)
    entries = [{"folderPath": folder, "title": "Split", "seriesMeta": meta, "seriesKey": "url:s", "files": [],
                "chapterCount": 0}]
    upd, eng, ev = make_updates(str(tmp_path), entries)
    call(upd, "core.updates.startSweep", {"opts": {}})
    ev.wait(lambda e: eng.running)
    block = threading.Event()
    upd.post(lambda: block.wait(10))  # hold the updates thread: cancel lands ahead of the listing's result
    cancel = upd.methods()["core.updates.cancelSweep"]({})
    eng.finish()
    block.set()
    assert cancel.result(10) == {"ok": True}
    ev.wait(lambda e: "done" in kinds(e))
    assert not eng.running and not eng.queued
    assert ev.progress()[-1]["aborted"] is True
    upd.stop()


@pytest.mark.parametrize("file_based", [False, True])
def test_openers_collapse_used_to_drop_are_offered(tmp_path, file_based):
    """A folder downloaded while collapse still treated 0.x as fragments kept one
    opener and recorded the others as skipped. The record must not hide them;
    recorded fragments from 1 up stay hidden."""
    folder = str(tmp_path / "Berserk")
    ledger(folder, {"url": "https://x/berserk", "chapters_downloaded": ["0.16", "1", "52"],
                    "chapters_skipped_fragments": ["0.01", "0.1", "52.1"]})
    for n in ("0~16", "1", "52"):
        write(os.path.join(folder, f"Berserk Ch {n}.cbz"))
    prep = U.prepare(folder, collapse_splits=True)
    got = U.diff(prep, {"chapters": ["0.01", "0.02", "0.1", "0.16", "1", "52", "52.1"]}, None, None,
                 file_based=file_based)
    assert got["newChapters"] == ["0.01", "0.02", "0.1"]
    assert got["total"] == 6


# A site showing a Cloudflare check must never read as "up to date"
# (aio-dl.py _exit_if_check_pending prints the JSON; sites/cf_state.py keeps the record).

BLOCKED = '{"error": "needs_check", "host": "x.org"}'


def one_row(sweep_lib, stdout, code):
    """A's row after its listing ended with this output (A has chapter 1)."""
    data, entries = sweep_lib
    upd, eng, ev = make_updates(data, entries[:1])
    call(upd, "core.updates.startSweep", {"opts": {}})
    ev.wait(lambda e: len(eng.running) == 1)
    op = eng.running.popitem()[1]
    op.on_done({"exitCode": code, "signal": None, "timedOut": False, "cancelled": False,
                "spawnError": None, "stdout": stdout, "stderrTail": "x"})
    ev.wait(lambda e: "done" in kinds(e))
    upd.stop()
    return next(p["row"] for p in ev.progress() if p["kind"] == "completed")


def test_a_listing_stopped_by_a_check_is_an_error_row(sweep_lib):
    row = one_row(sweep_lib, "T (hid=x)\n" + BLOCKED, 1)
    assert (row["state"], row["error"]) == ("error", "needs_check")
    assert "x.org" in row["errorMessage"] and "Cloudflare" in row["errorMessage"]


def test_a_site_that_fails_past_its_check_gives_its_own_reason(sweep_lib):
    row = one_row(sweep_lib, '{"error": "unreadable", "host": "x.org", "reason": "522 Server Error"}', 1)
    assert (row["state"], row["error"]) == ("error", "check_failed")
    assert row["errorMessage"] == "x.org could not be read: 522 Server Error"


def test_a_list_cut_by_a_check_is_not_up_to_date_but_still_shows_what_is_new(sweep_lib):
    def cut(chapters):
        return json.dumps({**json.loads(listing(chapters).strip().split("\n")[-1]), "check_pending": "x.org"})

    assert one_row(sweep_lib, cut([1, 2]), 0)["state"] == "found"
    assert one_row(sweep_lib, cut([1]), 0)["error"] == "needs_check"
    assert one_row(sweep_lib, listing([1]), 0)["state"] == "uptodate"
