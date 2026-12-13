"""Stand-in for aio-dl.py in tests/js/aio_core_runs_check.js, tests/js/engine_host_check.js
and tests/test_aio_core_proc_engine.py (run there through aio_core/hosts/engine_child.py
--script; the shared table is tests/js/host_scenarios.json): speaks the same
`--events-jsonl` stdout format (aio-dl.py _install_jsonl_sink: "\\x1e" + ASCII
JSON {seq, ev, state} + "\\n", state from aio_core.progress.Reducer) without
touching the network. Behaviour comes from the URL (the last argv word):
  fake://ok/<n>/<hid>   series + n chapters + done, exit 0
  fake://slow/<hid>     series, then a chapter every 0.2 s until killed
  fake://fail/<hid>     series, then exit 3
Exits 9 when the host did not pass --events-jsonl (the host must add it).

Engine operations (electron/core/engine-host.js; no --events-jsonl):
  --site-capabilities   a log line, then one capabilities JSON line, exit 0
  --comix-login         stderr lines, then waits until killed
  --search <query>      stderr lines (ANSI + Playwright noise), then the --search-json
                        result (3 candidates, a down site, its argv); "hang" / "slow" /
                        "fail" in the query: until killed / 4 s / exit 3
  --list-chapters fake://list/<n>[/<seconds>]   waits, then a log line and the
                        listing JSON with chapters 1..n (and volumes 1..2 with
                        --with-volumes / --download-volumes), exit 0
Every start appends its argv to $AIO_FAKE_LOG when set (tests count spawns).
"""

import json
import os
import sys
import threading
import time

if os.environ.get("AIO_FAKE_LOG"):
    with open(os.environ["AIO_FAKE_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps(sys.argv[1:]) + "\n")

if "--site-capabilities" in sys.argv:
    print("registered 1 fake handler", flush=True)
    print(json.dumps([{"name": "fake", "domains": ["fake.example"], "volumes": False}]), flush=True)
    sys.exit(0)
if "--list-chapters" in sys.argv:
    bits = sys.argv[-1][len("fake://"):].split("/")
    time.sleep(float(bits[2]) if len(bits) > 2 else 0)
    print("[INFO] fake listing", flush=True)
    vols = "--with-volumes" in sys.argv or "--download-volumes" in sys.argv
    print(json.dumps({"title": "Fake", "status": "Ongoing", "chapters": list(range(1, int(bits[1]) + 1)),
                      **({"volumes": [1, 2]} if vols else {})}), flush=True)
    sys.exit(0)
if "--search" in sys.argv:
    # The query picks the behaviour (a Device Sync row's query is derived from
    # its folder name, so a keyword anywhere in it works, any case): "hang" logs until
    # killed, "slow" takes 4 s, "fail" exits 3, anything else answers at once.
    q = sys.argv[sys.argv.index("--search") + 1]
    print("\x1b[33m[*]\x1b[39m Searching 2 fake sites for '" + q + "'...", file=sys.stderr, flush=True)
    print("Error: write EPIPE", file=sys.stderr, flush=True)  # noise: log-filter.js NOISY_LINE_RE drops it
    low = q.lower()
    if "hang" in low:
        while True:
            print("[*] still searching", file=sys.stderr, flush=True)
            time.sleep(0.2)
    if "slow" in low:
        for i in range(20):
            print(f"[*] slow step {i}", file=sys.stderr, flush=True)
            time.sleep(0.2)
    if "fail" in low:
        print("[!] Error: fake failure", file=sys.stderr, flush=True)
        sys.exit(3)
    print("[*] --auto-pick selected fakesite", file=sys.stderr, flush=True)
    print(json.dumps({"candidates": [{"canonical_title": f"{q} {i}", "sources": [
        {"site": "fakesite", "url": f"https://fake.example/{i}", "title": f"{q} {i}", "actual_chapter_count": 3}]}
        for i in range(3)],
        "site_health": [{"site": "deadsite", "status": "down", "reason": "timeout"}],
        "tested_sites": ["fakesite", "deadsite"], "argv": sys.argv[1:]}), flush=True)
    sys.exit(0)
if "--comix-login" in sys.argv:
    print("fake login: waiting for the sign-in", file=sys.stderr, flush=True)
    while True:
        time.sleep(0.2)

sys.path.insert(0, os.environ["AIO_TEST_REPO"])
from aio_core.progress import Reducer  # noqa: E402

if "--events-jsonl" not in sys.argv:
    print("no --events-jsonl", flush=True)
    sys.exit(9)

url = sys.argv[-1]
parts = url[len("fake://"):].split("/")
mode = parts[0]
red = Reducer("chapter")
lock = threading.Lock()
seq = 0


def emit(ev, prefix=""):
    global seq
    with lock:
        seq += 1
        red.apply(ev)
        rec = {"seq": seq, "ev": ev, "state": dict(red.state)}
        sys.stdout.write(prefix + "\x1e" + json.dumps(rec, ensure_ascii=True) + "\n")
        sys.stdout.flush()


print("fake engine: hello log line", flush=True)
print("progress noise on stderr", file=sys.stderr, flush=True)
hid = parts[-1]
# A record glued to the end of an unterminated print (another thread's output):
# the host must log the text and still read the record.
emit({"kind": "series", "title": f"Fake {hid} — 한국어", "hid": hid}, prefix="partial text before a record")

if mode == "ok":
    n = int(parts[1])
    emit({"kind": "chapters_selected", "total": n})
    for i in range(1, n + 1):
        emit({"kind": "chapter_start", "chapter": str(i)})
        time.sleep(0.05)
    emit({"kind": "done", "ok": True})
    print("Done. all chapters", flush=True)
    sys.exit(0)
elif mode == "slow":
    emit({"kind": "chapters_selected", "total": 1000})
    i = 0
    while True:
        i += 1
        emit({"kind": "chapter_start", "chapter": str(i)})
        time.sleep(0.2)
elif mode == "fail":
    print("[!] failing on purpose", flush=True)
    sys.exit(3)
sys.exit(2)
