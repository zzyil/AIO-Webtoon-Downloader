"""Cross-site search: the Search tab's session and Device Sync's find-sources
searches (was electron/searcher.js, main.js search:run / search:cancel, the
option merging in hooks/useSearch.js and sync/find-sources.js _searchOptions,
before P3 S5). searcher.js was deleted in P3; it lives at git 1d8e8b5, the
tests' oracle (tests/test_aio_core_search.py).

What lives here:
- the ARGV (build_search_args, a JS-exact port of searcher.js buildSearchArgs)
  and the OPTIONS each caller searches with (tab_options = useSearch's merge of
  settings + the tab's own opts; sync_options = find-sources' saved-searchOpts
  rule), both capped by Resource Limits (capped_parallelism, was
  resource-limits.js searchParallelismForLevel; tables in argv.py);
- reading a finished search's output (read_result, searcher.js's close handler,
  same messages);
- the SEARCH SESSION (SearchSession): the Search tab's current search, its log
  feed (ring of LOG_CAP lines) and the rolling per-site health map
  (fold_site_health, was useSearch.js foldSiteHealth). It lives in the core so
  a renderer reload or a core restart under a running app does not lose them
  (plan §15.6): persisted (debounced) with the host session, a search that was
  running when the core died comes back as interrupted, a new app session
  starts empty;
- Device Sync's searches (`core.search.find`, owner "sync"), answered on the
  host-only `search.found` event to electron/core/core-searcher.js.

Scheduling is the engine's (aio_core/engine.py): the Search tab's lane keeps
one search, newest wins (the older one's process is tree-killed); Device
Sync's lane waits while a sweep or a Search-tab search exists. Each search is
one engine op run by the host (electron/core/engine-host.js), which streams
its filtered stderr back (with a leading "$ <command>" line) and kills it on
cancel, core loss and quit.

Events (`search.progress` → renderer channel search-progress), each with a
session `seq`: started {searchId, query, opts, startedAt} · lines {searchId,
lines:[{line, level, ts}]} · done {searchId, status, results, error,
siteHealth} · logsCleared · snapshot {snapshot} (a restored session after a
core restart; adopted whatever its seq).

Threading: one "search" thread owns the session; engine callbacks post to it.

Read by: aio_core/service.py. Depends on: engine.py, argv.py (network presets),
jsval.py, store/jsonfile.py.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import traceback
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Optional

from . import jsval
from .argv import NETWORK_PRESETS, norm_level
from .engine import Engine, Op
from .store import jsonfile

STATE_FILE = "search_state.json"
PERSIST_DEBOUNCE_S = 0.3
# The feed holds a few searches' worth: each produces ~50-100 stderr lines.
# Same cap the renderer had (useSearch.js SEARCH_LOG_CAP).
LOG_CAP = 500
TAB_OWNER = "search-tab"
SYNC_OWNER = "sync"

_IDLE = {"searchId": None, "status": "idle", "query": "", "opts": {}, "results": None, "error": None}


def _now_ms() -> int:
    return int(time.time() * 1000)


# ── options and argv ──

def capped_parallelism(current: Any, level: Any) -> Any:
    """Resource Limits' network cap on the search fan-out: the preset's value
    when a level is active (hard override), else the caller's value (None →
    no flag → Python's default)."""
    lvl = norm_level(level)
    return current if lvl == "unlimited" else NETWORK_PRESETS[lvl]["searchParallelism"]


def _disabled(stored: dict) -> dict:
    d = stored.get("disabledSites")
    return {"disabledSites": d} if isinstance(d, list) and d else {}


def tab_options(stored: dict, opts: Any) -> dict:
    """The Search tab's options as it shows them (session `opts`): the global
    settings every search honours, then the tab's own opts, which win. Was
    useSearch.js runSearch's finalOpts. The tab's "Disable & re-search" passes
    its own disabledSites, so a settings save racing the search cannot drop it."""
    return {"collapseSplits": stored.get("collapseSplits") is True, **_disabled(stored), **jsval.spread(opts)}


def tab_argv_options(stored: dict, shown: dict) -> dict:
    """What the Search tab's search actually runs with: its shown options with
    the network cap applied (was main.js search:run's throttledOpts)."""
    return {**shown, "searchParallelism": capped_parallelism(shown.get("searchParallelism", jsval.UNDEFINED),
                                                             stored.get("networkLimit"))}


def sync_options(stored: dict) -> dict:
    """Device Sync's find-sources options: the saved Search-tab options
    (seeded-only unless turned off), the global settings, the network cap.
    Was sync/find-sources.js _searchOptions."""
    so_raw = stored.get("searchOpts")
    # searchKind: a comic on the device must not be linked to a novel.
    so = {k: v for k, v in jsval.spread(so_raw).items() if k != "searchKind"} if jsval.truthy(so_raw) else {}
    current = jsval.get(so_raw, "searchParallelism") if jsval.truthy(so_raw) else jsval.UNDEFINED
    return {**so, "seededOnly": so.get("seededOnly") is not False,
            "collapseSplits": stored.get("collapseSplits") is True, **_disabled(stored),
            "searchParallelism": capped_parallelism(current, stored.get("networkLimit"))}


def _join(items: list) -> str:
    """`array.join(",")`."""
    return ",".join("" if jsval.nullish(x) else jsval.string(x) for x in items)


def build_search_args(query: str, opts: dict) -> list:
    """`aio-dl.py` arguments for one search. JS-exact port of searcher.js
    buildSearchArgs: valued flags when present (`!= null`; searchLanguage when
    truthy), toggles when truthy, --collapse-splits only for `=== true` (opt-in
    since 2026-05-27), --disable-sites from a non-empty list. No ML flag: the ML
    image rating was removed (2026-10-21) and an old saved enableMlRating is
    never read (keys are mapped explicitly)."""
    g = lambda k: jsval.get(opts, k)  # noqa: E731
    args = ["--search", query, "--search-json"]
    if jsval.truthy(g("searchLanguage")):
        args += ["--search-language", jsval.string(g("searchLanguage"))]
    for key, flag in (("searchTimeout", "--search-timeout"), ("searchMinMatch", "--search-min-match"),
                      ("searchParallelism", "--search-parallelism"),
                      ("multiSourceQualityMin", "--multi-source-quality-min")):
        if not jsval.nullish(g(key)):
            args += [flag, jsval.string(g(key))]
    if g("searchKind") in ("novels", "both"):
        args += ["--search-kind", g("searchKind")]
    if jsval.truthy(g("seededOnly")):
        args.append("--seeded-only")
    if jsval.truthy(g("multiSource")):
        args.append("--multi-source")
    if g("collapseSplits") is True:
        args.append("--collapse-splits")
    disabled = g("disabledSites")
    if isinstance(disabled, list) and disabled:
        args += ["--disable-sites", _join(disabled)]
    return args


def _query(p: dict) -> str:
    q = p.get("query")
    if not isinstance(q, str) or not jsval.trim(q):
        raise ValueError("query must be a non-empty string")
    return q


# ── reading a finished search ──

_NO_JSON = ("Search produced no JSON output. The Python process may have exited cleanly without writing "
            "the --search-json contract (common when a teardown error swallowed the stdout buffer). "
            "Check the search log for any [!] lines.")


def _utf16_slice(s: str, n: int) -> str:
    """`s.slice(0, n)` counted in UTF-16 units (a split surrogate pair keeps its
    first half, as JS does; Python cannot hold a lone surrogate in UTF-8 JSON,
    so that half is dropped instead)."""
    b = jsval.utf16_key(s)[: n * 2]
    return b.decode("utf-16-be", "ignore")


def read_result(reply: dict) -> tuple[str, Any, Optional[str]]:
    """(status, result, error) for a host exec reply; status is done | error |
    cancelled. The messages are searcher.js's: the renderer and Device Sync
    show them as they were."""
    if reply.get("cancelled") or reply.get("signal") in ("SIGTERM", "SIGKILL"):
        return "cancelled", None, "Search cancelled"
    if reply.get("spawnError"):
        # searcher.js said "Search process error: …" for a spawn that failed
        # (python not found) and "Failed to spawn search: …" for a spawn() that
        # threw; the host reports both, and a missing script, as spawnError.
        return "error", None, f"Search process error: {reply['spawnError']}"
    code = reply.get("exitCode")
    if code != 0:
        return "error", None, f"Search exited with code {'null' if code is None else code}"
    text = jsval.trim(reply.get("stdout") or "")
    if not text:
        return "error", None, _NO_JSON
    try:
        return "done", json.loads(text, parse_constant=jsval._reject_constant), None  # JSON.parse rules
    except ValueError:
        return "error", None, (f"Search produced non-JSON stdout ({jsval.length(text)}b). "
                               f"First 200 chars: {_utf16_slice(text, 200)}")


# ── per-site health (was useSearch.js foldSiteHealth) ──

# Notices, not verdicts on the site: this machine had no browser for it ("busy"),
# or it showed a Cloudflare check (sites/cf_state.py NEEDS_CHECK).
NOTICE_STATUSES = ("busy", "needs_check")


def fold_site_health(prev: dict, result: Any, now: int) -> dict:
    """Fold one finished search's per-site health into the rolling map. Pure.
      result.site_health  → STRIKES (down +2, slow +1, capped 4)
      result.tested_sites → the DECAY roster (tested-and-healthy this run → −1)
    A site in neither list was not measured this run and is left alone. status
    "busy" is THIS machine keeping the site from answering (mangafire's browser
    held by another AIO process, sites/base.py SiteBusyError), "needs_check" a
    Cloudflare check in the way: never a strike, and Python leaves both out of
    tested_sites so they do not decay.
    Returns prev itself when the result carries neither list."""
    health = jsval.get(result, "site_health")
    health = health if isinstance(health, list) else []
    tested = jsval.get(result, "tested_sites")
    tested = tested if isinstance(tested, list) else []
    if not health and not tested:
        return prev
    nxt = dict(prev)
    flagged: set = set()
    for h in health:
        key = jsval.get(h, "site")
        if jsval.falsy(key) or jsval.get(h, "status") in NOTICE_STATUSES:
            continue
        k = jsval.string(key)  # an object key in JS
        flagged.add(k)
        prev_strikes = jsval.or_(jsval.get(nxt.get(k), "strikes"), 0)
        delta = 2 if jsval.get(h, "status") == "down" else 1
        nxt[k] = {
            "strikes": min(jsval.number(prev_strikes) + delta, 4),
            "lastStatus": jsval.or_(jsval.get(h, "status"), "slow"),
            "lastReason": jsval.or_(jsval.get(h, "reason"), None),
            "lastFanoutS": jsval.nullish_or(jsval.get(h, "fanout_s"), None),
            "lastProbeS": jsval.nullish_or(jsval.get(h, "probe_s"), None),
            "displayName": jsval.or_(jsval.get(h, "display_name"), key),
            "host": jsval.or_(jsval.get(h, "host"), None),
            "lastSeen": now,
        }
    for site in tested:
        k = jsval.string(site)
        if k in flagged:
            continue
        cur = nxt.get(k)
        if jsval.falsy(cur):
            continue
        strikes = max(jsval.number(jsval.or_(jsval.get(cur, "strikes"), 0)) - 1, 0)
        if strikes == 0:
            del nxt[k]
        else:
            nxt[k] = {**cur, "strikes": strikes, "lastStatus": "ok", "lastReason": None, "lastSeen": now}
    return {k: _int_if_whole(v) for k, v in nxt.items()}


def _int_if_whole(entry: Any) -> Any:
    """strikes are integers in JS's JSON (min(…) of numbers); keep them ints here."""
    if isinstance(entry, dict) and isinstance(entry.get("strikes"), float) and entry["strikes"].is_integer():
        return {**entry, "strikes": int(entry["strikes"])}
    return entry


# ── the service ──

class Search:
    def __init__(self, data_dir: str, engine: Engine, stored: Callable[[], dict],
                 notify: Callable[[str, Any], None], now_ms: Callable[[], int] = _now_ms):
        self.engine = engine
        self._stored = stored
        self._notify = notify
        self._now = now_ms
        self._path = os.path.join(data_dir, STATE_FILE)
        self._ex = ThreadPoolExecutor(1, thread_name_prefix="aio-core-search")
        self._timer: Optional[threading.Timer] = None
        self.host_session = ""
        # The session (touched only on the search thread).
        self.search: dict = dict(_IDLE)
        self.logs: deque = deque(maxlen=LOG_CAP)
        self.site_health: dict = {}
        self.seq = 0  # last event seq; persisted so a restarted core continues it
        self.ids = 0  # last search number; persisted so ids never repeat in an app session
        self._op_id: Optional[str] = None  # the current Search-tab search's engine op

    def methods(self) -> dict[str, Callable[[dict], Any]]:
        sub = self._ex.submit
        return {
            "core.search.start": lambda p: sub(self._start, p),
            "core.search.cancel": lambda p: sub(self._cancel),
            "core.search.state": lambda p: sub(self.snapshot),
            "core.search.clearLogs": lambda p: sub(self._clear_logs),
            "core.search.find": self._find,
            "core.search.cancelFind": self._cancel_find,
        }

    def post(self, fn: Callable[[], Any]) -> None:
        def job():
            try:
                fn()
            except Exception:  # noqa: BLE001 - the search thread must carry on
                print(f"[search] job failed:\n{traceback.format_exc()}", file=sys.stderr, flush=True)
        try:
            self._ex.submit(job)
        except RuntimeError:
            pass  # shut down: late engine callbacks after core.shutdown

    def flush(self, timeout: float = 5.0) -> None:
        """Write a pending debounced record now (Android's onStop: the system
        may end a stopped app's process without core.shutdown). Waits on this
        thread; a busy thread past `timeout` is left to its own timer."""
        f: Future = Future()

        def job() -> None:
            try:
                if self._timer is not None:
                    self._write()
            finally:
                f.set_result(None)
        try:
            self._ex.submit(job)
            f.result(timeout)
        except Exception:  # noqa: BLE001 - shut down, or busy past the wait
            pass

    def stop(self) -> None:
        f: Future = Future()
        try:
            self._ex.submit(lambda: (self._write(), f.set_result(None)))
            f.result(5)
        except Exception:  # noqa: BLE001
            pass
        self._ex.shutdown(wait=False)

    # ── the session ──
    def snapshot(self) -> dict:
        return {"seq": self.seq, "search": dict(self.search), "logs": list(self.logs),
                "siteHealth": dict(self.site_health)}

    def _emit(self, kind: str, body: dict) -> None:
        self.seq += 1
        self._notify("search.progress", {"kind": kind, "seq": self.seq, **body})

    def _start(self, p: dict) -> dict:
        query = _query(p)
        stored = self._stored()
        shown = tab_options(stored, p.get("opts"))
        self.ids += 1
        search_id = f"srch_{self.ids}"
        started_at = self._now()
        # The engine cancels the older Search-tab op itself (newest wins); its
        # late lines and result are dropped below because the id moved on.
        self.search = {"searchId": search_id, "status": "running", "query": query, "opts": shown,
                       "results": None, "error": None, "startedAt": started_at}
        self.logs.clear()  # a fresh feed per search
        self._emit("started", {"searchId": search_id, "query": query, "opts": shown, "startedAt": started_at})
        self._persist(True)  # at once: a core that dies now must not repeat this id
        op = Op(op_id=self.engine.new_id("search"), lane="search-tab", kind="search", owner=TAB_OWNER,
                argv=build_search_args(query, tab_argv_options(stored, shown)), stream=True)
        op.on_lines = lambda lines: self.post(lambda: self._lines(search_id, lines))
        # Android only (a bounded engine): checks and an earlier search can hold
        # every place; say so instead of a silent feed (engine.py on_wait).
        op.on_wait = lambda _why: self.post(lambda: self._lines(search_id, [
            {"line": "Waiting for a running update check or earlier search to finish...",
             "level": "warning"}]))
        op.on_done = lambda reply: self.post(lambda: self._done(search_id, reply))
        self._op_id = op.op_id
        self.engine.submit(op)
        return {"searchId": search_id}

    def _current(self, search_id: str) -> bool:
        return self.search.get("searchId") == search_id and self.search.get("status") == "running"

    def _lines(self, search_id: str, lines: list) -> None:
        if not self._current(search_id):
            return
        ts = self._now()
        out = [{"searchId": search_id, "line": jsval.string(jsval.get(x, "line")),
                "level": jsval.or_(jsval.get(x, "level"), "info"), "ts": ts}
               for x in lines if isinstance(x, dict)]
        if not out:
            return
        self.logs.extend(out)
        self._emit("lines", {"searchId": search_id, "lines": out})
        self._persist(False)

    def _done(self, search_id: str, reply: dict) -> None:
        if not self._current(search_id):
            return
        status, result, error = read_result(reply)
        self._op_id = None
        self.search = {**self.search, "status": status, "results": result, "error": error, "endedAt": self._now()}
        if status == "done":
            self.site_health = fold_site_health(self.site_health, result, self._now())
        self._emit("done", {"searchId": search_id, "status": status, "results": result, "error": error,
                            "siteHealth": dict(self.site_health)})
        self._persist(True)

    def _cancel(self) -> dict:
        if self.search.get("status") != "running" or not self._op_id:
            return {"ok": True, "wasRunning": False}
        self.engine.cancel(self._op_id)  # the done event reports "cancelled"
        return {"ok": True, "wasRunning": True}

    def _clear_logs(self) -> dict:
        self.logs.clear()
        self._emit("logsCleared", {})
        self._persist(False)
        return {"ok": True}

    # ── Device Sync (find-sources), answered on search.found ──
    def _find(self, p: dict) -> dict:
        op_id = p.get("opId")
        if not isinstance(op_id, str) or not op_id:
            raise ValueError("opId must be a non-empty string")
        query = _query(p)
        opts = sync_options(self._stored())

        def done(reply: dict) -> None:
            status, result, error = read_result(reply)
            if status == "done":
                body = {"ok": True, "result": result, "multiSource": jsval.get(opts, "multiSource") is True}
            else:
                body = {"ok": False, "cancelled": status == "cancelled", "error": error}
            self._notify("search.found", {"opId": op_id, **body})

        self.engine.submit(Op(op_id=self.engine.new_id("find"), lane="sync-search", kind="search",
                              owner=SYNC_OWNER, argv=build_search_args(query, opts), on_done=done))
        return {"accepted": True}

    def _cancel_find(self, p: dict) -> dict:
        self.engine.cancel_owner(SYNC_OWNER)
        return {"ok": True}

    # ── restore after a core restart (same app session only) ──
    def adopted(self, host_session: str) -> None:
        """core.runs.adopt arrived: restore what the previous core of this app
        session left, else start empty (a new app session)."""
        self.post(lambda: self._adopted(host_session))

    def _adopted(self, host_session: str) -> None:
        self.host_session = host_session
        data, problem = jsonfile.load(self._path, None)
        if problem or not isinstance(data, dict) or not host_session or data.get("hostSession") != host_session:
            return
        self.seq = max(self.seq, _int(data.get("seq")))
        self.ids = max(self.ids, _int(data.get("ids")))
        if self.search.get("searchId"):
            self._write()  # a search already began in this core: it wins; only counters carry over
            return
        s = data.get("search")
        if isinstance(s, dict) and s.get("searchId"):
            s = dict(s)
            if s.get("status") == "running":
                # Its process died with that core (main kills every engine op when the core goes away).
                s.update(status="error", error="interrupted: the app core restarted", interrupted=True,
                         endedAt=self._now())
            self.search = s
        logs = data.get("logs")
        self.logs = deque((x for x in logs if isinstance(x, dict)) if isinstance(logs, list) else (),
                          maxlen=LOG_CAP)
        health = data.get("siteHealth")
        self.site_health = health if isinstance(health, dict) else {}
        self.seq += 1
        self._notify("search.progress", {"kind": "snapshot", "seq": self.seq, "snapshot": self.snapshot()})
        self._write()

    # ── persistence (debounced like the sweep record) ──
    def _persist(self, now: bool) -> None:
        if now:
            self._write()
            return
        if self._timer is not None:
            return
        self._timer = threading.Timer(PERSIST_DEBOUNCE_S, lambda: self.post(self._write))
        self._timer.daemon = True
        self._timer.start()

    def _write(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if not self.host_session:
            return  # before adopt: never overwrite what a previous core left
        try:
            jsonfile.save(self._path, {"v": 1, "hostSession": self.host_session, "seq": self.seq,
                                       "ids": self.ids, "search": self.search, "logs": list(self.logs),
                                       "siteHealth": self.site_health})
        except (OSError, ValueError) as e:
            print(f"[search] could not save {STATE_FILE}: {e}", file=sys.stderr, flush=True)


def _int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) else 0
