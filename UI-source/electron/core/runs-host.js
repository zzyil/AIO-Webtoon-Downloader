// ============================================================
// RUNS HOST (desktop): executes the download runs the app core decides on.
//
// Owns the live aio-dl.py processes. The core (aio_core/downloads.py) owns the
// queue, recipes, argv, progress and history; this file only:
//   - serves the core's `host.run.start` / `host.run.cancel` (spawn, tree-kill);
//   - splits each run's stdout/stderr into log lines (same hygiene as the old
//     downloader.js) and engine records, both batched to the core
//     (core.runs.lines / core.runs.records). The core keeps the log and sends
//     each line on as "download-log" with its order (aio_core/run_log.py), so a
//     reloaded window gets the lines back; only when the lines call rejects
//     (the core died mid-call, failed or stopped) do they go straight to the
//     window, and a restart only delays them;
//   - keeps a synchronous table of live runs for main's quit gate and Device
//     Sync's busy-folder guard (runningCount / getRunning), which must keep
//     working while the core restarts;
//   - lets the user stop a run with the core down (cancel → kill → tell core);
//   - re-announces live runs and unacknowledged exits after every core
//     (re)connect (`core.runs.adopt`), so a core crash loses no download.
// Plan: sync-temp/plans/android-shared-ui.md §14.2.
//
// Engine records: aio-dl.py --events-jsonl writes "\x1e" + ASCII JSON + "\n"
// (grep EVENT_MARK in aio-dl.py). Each record carries the run's CUMULATIVE
// progress, so only the newest per batch child (`wid`) matters: a record lost
// while the core is down is replaced by the next one or by adopt.
// The marker may sit mid-line (a print interleaved by another thread): text
// before it is a log line.
//
// Used by: main.js (grep runsHost). Depends on: core/client.js (call/notify),
// log-filter.js, proc-kill.js.
// ============================================================

const { spawn } = require("child_process");
const crypto = require("crypto");
const fs = require("fs");
const { NOISY_LINE_RE, stripAnsi, classifyLogLevel } = require("../log-filter");
const { killTree, trackChild } = require("../proc-kill");

const EVENT_MARK = "\x1e";
// Download-stream "this line is a success" markers (green in the LogPanel).
const DOWNLOAD_SUCCESS_RE = /Done\.|saved →|✓|Completed|recovered/i;
const QUIT_KILL_TIMEOUT_MS = 5000;

class RunsHost {
  /**
   * @param {object} o
   * @param {(channel: string, payload: any) => void} o.sendToUI
   * @param {() => {pythonCmd: string, scriptPath: string}} o.getSpawnPaths  read per start
   * @param {object} o.extraEnv  buildPythonEnv() (Playwright browsers path etc.)
   * @param {import("./client").CoreClient} o.core
   * @param {string} o.workingDirDefault  the default working folder (main.js resolveSpawnPaths)
   */
  constructor({ sendToUI, getSpawnPaths, extraEnv, core, workingDirDefault }) {
    this._send = sendToUI;
    this._paths = getSpawnPaths;
    this._env = extraEnv || {};
    this._core = core;
    this._workingDirDefault = workingDirDefault;
    this.hostSession = crypto.randomUUID();
    this._runs = new Map(); // runId → entry, until the core acknowledged its exit
    this._finished = new Set(); // acknowledged this session
    this._lines = []; // log lines waiting for the next _flushLines (all runs, in order)
    this._linesQueued = false;
    this.quitting = false;
  }

  // ── served to the core (CoreClient.setHostMethods) ──
  hostMethods() {
    return {
      "host.run.start": (p) => this._start(p),
      "host.run.cancel": (p) => this._cancel(p && p.runId, { tellCore: false }),
    };
  }

  // ── main.js ──

  /** Live processes (a cancelled one still counts until it exits). */
  runningCount() {
    let n = 0;
    for (const e of this._runs.values()) if (!e.closed) n++;
    return n;
  }

  /** [{downloadId, title, url, startedAt, seriesDir}] for the quit dialog and Device Sync. */
  getRunning() {
    const out = [];
    for (const [downloadId, e] of this._runs) {
      if (e.closed) continue;
      out.push({
        downloadId,
        title: e.title || "",
        url: e.params.meta?.url || "",
        startedAt: e.startedAt,
        seriesDir: e.params.meta?.seriesDir || null,
      });
    }
    return out;
  }

  /** The renderer's Stop: works with the core down; the core hears it when it can. */
  cancel(runId) {
    return this._cancel(runId, { tellCore: true });
  }

  /** Quit: refuse further starts, kill everything, wait ≤5 s. Exits are reported as usual. */
  cancelAll() {
    this.quitting = true;
    const pending = [];
    for (const [runId, e] of this._runs) {
      if (e.closed) continue;
      this._log(runId, "Cancelling download...", "warning");
      pending.push(killTree(e.proc, { timeoutMs: QUIT_KILL_TIMEOUT_MS }));
    }
    if (!pending.length) return Promise.resolve();
    return Promise.race([Promise.all(pending), new Promise((r) => setTimeout(r, QUIT_KILL_TIMEOUT_MS))]);
  }

  /** Set before any quit path kills runs (a start then arriving is refused). */
  setQuitting() {
    this.quitting = true;
  }

  /**
   * Inside every core handshake (CoreClient.setOnConnect, before "ready"):
   * hand over the live table — runs that already exited but were never
   * acknowledged included, so the core knows them — then queue their exit
   * reports. Those go through call(), so they reach the core right after
   * "ready", i.e. strictly after this adopt.
   */
  async adopt(send) {
    const live = [];
    for (const [, e] of this._runs) {
      live.push({ ...e.params, startedAt: e.startedAt, cancelRequested: e.cancelRequested, records: this._latest(e) });
    }
    await send("core.runs.adopt", {
      hostSession: this.hostSession,
      quitting: this.quitting,
      live,
      finished: [...this._finished],
      paths: { workingDirDefault: this._workingDirDefault },
    });
    for (const [runId, e] of this._runs) if (e.closed) this._reportExit(runId, e);
  }

  // ── internals ──

  _start(p) {
    if (this.quitting) throw new Error("the app is quitting; no new downloads");
    if (!p || typeof p.runId !== "string" || !Array.isArray(p.argv)) throw new Error("bad host.run.start params");
    if (this._runs.has(p.runId)) return { pid: this._runs.get(p.runId).proc.pid ?? null };
    const { pythonCmd, scriptPath } = this._paths();
    try { fs.mkdirSync(p.cwd, { recursive: true }); } catch {}
    // The log shows the command a user could paste into a terminal: without the
    // host's transport flag, whose records would flood that terminal.
    this._log(p.runId, `$ ${[pythonCmd, "-u", scriptPath, ...p.argv].join(" ")}`, "info");
    const proc = spawn(pythonCmd, ["-u", scriptPath, "--events-jsonl", ...p.argv], {
      cwd: p.cwd,
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
      // Own process group off Windows, so killTree's process.kill(-pid) also
      // reaches Playwright's Chromium (as core/engine-host.js). The old downloader.js
      // spawned without it and SIGTERMed python alone, leaving Chromium and
      // its profile lock behind on macOS/Linux. Windows uses taskkill /t.
      detached: process.platform !== "win32",
      env: { ...process.env, ...this._env, PYTHONUNBUFFERED: "1" },
    });
    trackChild(proc);
    const entry = {
      params: p, proc, startedAt: p.startedAt || Date.now(), title: "",
      latest: new Map(), batch: [], flushQueued: false,
      cancelRequested: false, closed: false, exit: null,
    };
    this._runs.set(p.runId, entry);
    this._pipe(p.runId, entry, proc.stdout, true);
    this._pipe(p.runId, entry, proc.stderr, false);
    proc.on("error", (err) => {
      if (entry.closed) return;
      this._log(p.runId, `Process error: ${err.message}`, "error");
      if (proc.pid == null) this._closed(p.runId, entry, { exitCode: -1, signal: null, spawnError: err.message });
    });
    proc.on("close", (code, signal) => this._closed(p.runId, entry, { exitCode: code, signal, spawnError: null }));
    return { pid: proc.pid ?? null };
  }

  _pipe(runId, entry, stream, isStdout) {
    let buf = "";
    stream.setEncoding("utf8");
    stream.on("data", (chunk) => {
      const lines = (buf + chunk).split(/\r?\n/);
      buf = lines.pop() || "";
      for (const raw of lines) this._line(runId, entry, raw, isStdout);
    });
    stream.on("end", () => {
      if (buf) this._line(runId, entry, buf, isStdout, true);
      buf = "";
    });
  }

  _line(runId, entry, raw, isStdout, isTail = false) {
    const i = isStdout ? raw.indexOf(EVENT_MARK) : -1;
    if (i !== -1) {
      let rec = null;
      try { rec = JSON.parse(raw.slice(i + 1)); } catch {}
      // A JSON object, not an array: the Python twin's rule (aio_core/hosts/proc_engine.py parse_record).
      if (rec && typeof rec === "object" && !Array.isArray(rec)) {
        if (i > 0) this._logLine(runId, raw.slice(0, i), isTail);
        this._record(runId, entry, rec);
        return;
      }
    }
    this._logLine(runId, raw, isTail);
  }

  // Same filtering as the old downloader.js emit(): skip empty, strip ANSI,
  // drop Playwright-teardown noise, classify. A trailing partial line is also
  // skipped when it is whitespace-only (the old close handler's tail rule).
  _logLine(runId, raw, isTail) {
    if (!raw) return;
    const line = stripAnsi(raw);
    if (isTail && !line.trim()) return;
    if (NOISY_LINE_RE.test(line)) return;
    this._log(runId, line, classifyLogLevel(line, DOWNLOAD_SUCCESS_RE));
  }

  _record(runId, entry, rec) {
    const wid = rec.wid || "";
    const prev = entry.latest.get(wid);
    if (!prev || (rec.seq || 0) > (prev.seq || 0)) entry.latest.set(wid, rec);
    // The ONE field the host reads: the title for the quit dialog / Device Sync
    // while the core may be down (the newest series event, as the old parser).
    if (rec.ev && rec.ev.kind === "series" && rec.ev.title) entry.title = String(rec.ev.title);
    entry.batch.push(rec);
    if (!entry.flushQueued) {
      entry.flushQueued = true;
      setImmediate(() => this._flush(runId, entry));
    }
  }

  _flush(runId, entry) {
    entry.flushQueued = false;
    if (!entry.batch.length) return;
    const records = entry.batch;
    entry.batch = [];
    this._core.notify("core.runs.records", { runId, records });
  }

  _latest(e) {
    return [...e.latest.values()];
  }

  _closed(runId, entry, { exitCode, signal, spawnError }) {
    if (entry.closed) return;
    entry.closed = true;
    // Lines and records strictly before the exit report: the core closes the
    // run's lines with a divider when it handles the exit.
    this._flushLines();
    this._flush(runId, entry);
    entry.exit = { exitCode, signal: signal || null, spawnError, endedAt: Date.now() };
    this._reportExit(runId, entry);
  }

  _reportExit(runId, entry) {
    if (entry.reporting) return;
    entry.reporting = true;
    this._core
      .call("core.runs.exited", { runId, ...entry.exit, final: this._latest(entry) })
      .then(() => {
        this._runs.delete(runId);
        this._finished.add(runId);
      })
      .catch((e) => {
        // Core down or failed: kept; adopt() re-sends it after the reconnect.
        console.error(`[runs] exit of ${runId} not recorded yet: ${e.message}`);
      })
      .finally(() => { entry.reporting = false; });
  }

  _cancel(runId, { tellCore }) {
    const e = this._runs.get(runId);
    if (!e) return { ok: true, known: false };
    if (!e.closed && !e.cancelRequested) {
      e.cancelRequested = true;
      this._log(runId, "Cancelling download...", "warning");
      killTree(e.proc, { timeoutMs: QUIT_KILL_TIMEOUT_MS });
    }
    if (tellCore) {
      this._core.call("core.runs.cancelled", { runId }).catch((err) =>
        console.error(`[runs] core not told about the cancel of ${runId}: ${err.message}`));
    }
    return { ok: true, known: true };
  }

  _log(downloadId, line, level) {
    this._lines.push({ downloadId, line, level });
    if (!this._linesQueued) {
      this._linesQueued = true;
      setImmediate(() => this._flushLines());
    }
  }

  // One notify per event-loop turn, however many lines the runs printed.
  _flushLines() {
    this._linesQueued = false;
    if (!this._lines.length) return;
    const lines = this._lines;
    this._lines = [];
    // A call, not a notify: a notify written just before the core died was
    // lost with it (the pipe took it, nobody read it). The call is sent in
    // order with core.runs.exited (same pipe, same order), waits out a restart,
    // and rejects when the core dies or stays down; then the window still sees
    // the lines, without an order (a reload cannot bring these back; one the
    // dying core had already sent on may show twice).
    this._core.call("core.runs.lines", { lines }).catch(() => {
      for (const l of lines) this._send("download-log", l);
    });
  }
}

module.exports = { RunsHost, EVENT_MARK };
