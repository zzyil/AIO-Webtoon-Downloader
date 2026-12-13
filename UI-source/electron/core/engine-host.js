// ============================================================
// ENGINE HOST (desktop): executes the engine operations the app core grants.
//
// An engine operation is a short-lived Python job that is not a download:
// `aio-dl.py --list-chapters` / `--search` / `--site-capabilities` /
// `--comix-login`, and `metadata_cli.py read|update`. The core's scheduler
// (aio_core/engine.py) decides WHEN each runs; this file only runs them:
//   - serves `host.engine.exec` (spawn, reply when the process ENDS with
//     {exitCode, signal, timedOut, cancelled, spawnError, stdout, stderrTail})
//     and `host.engine.cancel` (tree kill);
//   - for `stream` ops, sends filtered stderr lines to the core as
//     `core.engine.lines` notifications, flushed BEFORE the reply (both go
//     down the same pipe, so the core sees every line before the end);
//   - enforces the op's timeout with a TREE kill counted from the grant (the
//     old list-chapters timeout was proc.kill(), which left Playwright's
//     Chromium holding the browser profile);
//   - for `stream` ops, sends a "$ <python> -u <script> <argv>" line first
//     (the old searcher.js did — deleted in P3, git 1d8e8b5 — and the Search
//     tab's log shows the command it ran);
//   - keeps a synchronous table of live ops for main (Device Sync's
//     isSearchRunning, the quit sequence) and kills an owner's ops directly
//     (core-searcher.js: Device Sync's cancel must work at once and at quit).
// Nothing is adopted across a core restart: main calls killAll() when the
// core goes away (ops are cheap to redo) and the renderer's waiters are failed
// by the {all:true} "aio:op-done" broadcast (grep opDoneAll in main.js).
// Plan: sync-temp/plans/android-shared-ui.md §15.1.
//
// Used by: main.js (grep engineHost). Depends on: log-filter.js, proc-kill.js,
// core/client.js (notify). Used by: core/core-searcher.js (cancelOwner*).
// ============================================================

const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");
const { NOISY_LINE_RE, stripAnsi, classifyLogLevel } = require("../log-filter");
const { killTree, killTreeNow, trackChild } = require("../proc-kill");

const KILL_TIMEOUT_MS = 5000;
const STDERR_TAIL_BYTES = 64 * 1024;
// "This line is a success" markers per streaming kind (search: was searcher.js
// SEARCH_SUCCESS_RE). Other kinds paint no line green.
const SUCCESS_RE = { search: /--auto-pick selected|alignment/i };
const NEVER_RE = /(?!)/;

class EngineHost {
  /**
   * @param {object} o
   * @param {import("./client").CoreClient} o.core
   * @param {() => {pythonCmd: string, scriptPath: string, workingDir: string}} o.getSpawnPaths  read per op
   * @param {object} o.extraEnv  buildPythonEnv() for aio-dl.py ops
   * @param {string} o.metadataScript  metadata_cli.py beside the app's own sources
   * @param {object} o.metadataEnv  its env (PYTHONPATH = that folder, nothing else: main.js initRunsHost)
   */
  constructor({ core, getSpawnPaths, extraEnv, metadataScript, metadataEnv }) {
    this._core = core;
    this._paths = getSpawnPaths;
    this._env = extraEnv || {};
    this._metadataScript = metadataScript;
    this._metadataEnv = metadataEnv || {};
    this._ops = new Map(); // opId → entry, while the process lives
    this.quitting = false;
  }

  hostMethods() {
    return {
      "host.engine.exec": (p) => this._exec(p),
      "host.engine.cancel": (p) => this._cancel(p && p.opId),
    };
  }

  // ── main.js ──

  /** A live op of this owner (Device Sync: owner "search-tab" = a Search-tab search). */
  hasLive(owner) {
    for (const e of this._ops.values()) if (e.p.owner === owner) return true;
    return false;
  }

  liveCount() {
    return this._ops.size;
  }

  setQuitting() {
    this.quitting = true;
  }

  /**
   * Kill this owner's live ops and wait ≤5 s for them to die. Their exec
   * replies say cancelled. (Ops the core still holds queued are the core's:
   * core.search.cancelFind drops those.)
   */
  cancelOwner(owner) {
    const pending = [];
    for (const e of this._ops.values()) {
      if (e.p.owner !== owner) continue;
      e.cancelled = true;
      pending.push(killTree(e.proc, { timeoutMs: KILL_TIMEOUT_MS }));
    }
    if (!pending.length) return Promise.resolve(false);
    return Promise.race([Promise.all(pending), new Promise((r) => setTimeout(r, KILL_TIMEOUT_MS))]).then(() => true);
  }

  /** Synchronous fire-and-forget tree kill of an owner's ops (app "quit"). True if any was live. */
  cancelOwnerNow(owner) {
    let any = false;
    for (const e of this._ops.values()) {
      if (e.p.owner !== owner) continue;
      e.cancelled = true;
      try {
        killTreeNow(e.proc);
      } catch {}
      any = true;
    }
    return any;
  }

  /** Kill every op (core gone, or quit) and wait ≤5 s for them to die. */
  killAll() {
    const pending = [];
    for (const e of this._ops.values()) {
      e.cancelled = true;
      pending.push(killTree(e.proc, { timeoutMs: KILL_TIMEOUT_MS }));
    }
    if (!pending.length) return Promise.resolve();
    return Promise.race([Promise.all(pending), new Promise((r) => setTimeout(r, KILL_TIMEOUT_MS))]);
  }

  // ── internals ──

  _exec(p) {
    if (this.quitting) throw new Error("the app is quitting; no new engine operations");
    if (!p || typeof p.opId !== "string" || !Array.isArray(p.argv)) throw new Error("bad host.engine.exec params");
    if (this._ops.has(p.opId)) throw new Error(`engine op ${p.opId} is already running`);
    const { pythonCmd, scriptPath, workingDir } = this._paths();
    const isMeta = p.script === "metadata";
    const script = isMeta ? this._metadataScript : scriptPath;
    const reply = {
      exitCode: null, signal: null, timedOut: false, cancelled: false, spawnError: null, stdout: "", stderrTail: "",
    };
    if (p.stream) {
      // Before the spawn, as the old searcher.js logged it (a failed start still shows what was tried).
      this._core.notify("core.engine.lines", {
        opId: p.opId,
        lines: [{ line: `$ ${pythonCmd} ${["-u", script, ...p.argv].join(" ")}`, level: "info" }],
      });
    }
    if (!script || !fs.existsSync(script)) {
      return { ...reply, spawnError: `script not found: ${script || "(none)"}` };
    }
    try { fs.mkdirSync(workingDir, { recursive: true }); } catch {}
    let proc;
    try {
      proc = spawn(pythonCmd, ["-u", script, ...p.argv], {
        cwd: workingDir,
        stdio: [typeof p.stdin === "string" ? "pipe" : "ignore", "pipe", "pipe"],
        windowsHide: true,
        // Own process group off Windows so killTree's process.kill(-pid)
        // reaches Chromium too (runs-host.js does the same).
        detached: process.platform !== "win32",
        env: { ...process.env, ...(isMeta ? this._metadataEnv : this._env), PYTHONUNBUFFERED: "1" },
      });
    } catch (err) {
      return { ...reply, spawnError: err.message || String(err) };
    }
    trackChild(proc);
    const e = {
      p, proc, cancelled: false, timedOut: false, timer: null,
      stdout: [], stderrTail: "", lineBuf: "", batch: [], flushQueued: false,
    };
    this._ops.set(p.opId, e);
    const successRe = SUCCESS_RE[p.kind] || NEVER_RE;

    return new Promise((resolve) => {
      let settled = false;
      const finish = (extra) => {
        if (settled) return;
        settled = true;
        clearTimeout(e.timer);
        this._ops.delete(p.opId);
        if (p.stream) {
          if (e.lineBuf) this._line(e, e.lineBuf, successRe);
          e.lineBuf = "";
          this._flush(e);
        }
        resolve({
          ...reply,
          ...extra,
          timedOut: e.timedOut,
          cancelled: e.cancelled,
          stdout: e.stdout.join(""),
          stderrTail: e.stderrTail,
        });
      };
      if (p.timeoutMs) {
        e.timer = setTimeout(() => {
          e.timedOut = true;
          killTree(proc, { timeoutMs: KILL_TIMEOUT_MS });
        }, p.timeoutMs);
      }
      proc.stdout.setEncoding("utf8");
      proc.stdout.on("data", (c) => e.stdout.push(c));
      proc.stderr.setEncoding("utf8");
      proc.stderr.on("data", (c) => {
        e.stderrTail = (e.stderrTail + c).slice(-STDERR_TAIL_BYTES);
        if (!p.stream) return;
        const lines = (e.lineBuf + c).split(/\r?\n/);
        e.lineBuf = lines.pop() || "";
        for (const raw of lines) this._line(e, raw, successRe);
      });
      if (proc.stdin) {
        // An early exit makes the write EPIPE; 'close' reports the exit.
        proc.stdin.on("error", () => {});
        proc.stdin.end(p.stdin, "utf8");
      }
      proc.on("error", (err) => {
        if (proc.pid == null) finish({ spawnError: err.message || String(err) });
      });
      proc.on("close", (code, signal) => finish({ exitCode: code, signal: signal || null }));
    });
  }

  // The old searcher.js's line hygiene: skip empty lines, strip ANSI, drop
  // Playwright-teardown noise, classify (the trailing partial line too).
  _line(e, raw, successRe) {
    if (!raw) return;
    const line = stripAnsi(raw);
    if (!line || NOISY_LINE_RE.test(line)) return;
    e.batch.push({ line, level: classifyLogLevel(line, successRe) });
    if (!e.flushQueued) {
      e.flushQueued = true;
      setImmediate(() => this._flush(e));
    }
  }

  _flush(e) {
    e.flushQueued = false;
    if (!e.batch.length) return;
    const lines = e.batch;
    e.batch = [];
    this._core.notify("core.engine.lines", { opId: e.p.opId, lines });
  }

  _cancel(opId) {
    const e = this._ops.get(opId);
    if (!e) return { ok: true, known: false };
    if (!e.cancelled) {
      e.cancelled = true;
      killTree(e.proc, { timeoutMs: KILL_TIMEOUT_MS });
    }
    return { ok: true, known: true };
  }
}

module.exports = { EngineHost };
