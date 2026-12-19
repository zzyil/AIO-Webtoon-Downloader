// ============================================================
// APP CORE CLIENT (desktop host side)
//
// Owns the long-lived `python -u -m aio_core` child (package: aio_core/ at the
// repo root, packaged into python-src/ by scripts/prepare-src.js) and speaks
// newline-delimited JSON-RPC 2.0 with it on two dedicated pipes:
//   child stdio[3]  host → core      child stdio[4]  core → host
// stdout/stderr are drained into the console (a full pipe would block the
// core's prints) and their tail kept for error reports. Why two pipes and not
// stdin/stdout: aio_core/transport_fd.py.
//
// Lifecycle: start() resolves once the core sent `core.ready`, accepted
// `core.hello` (same contract hash as electron/core/contract.gen.js) and the
// settings mirror (electron/core/mirror.js) holds a snapshot. An unexpected exit
// restarts it (bounded); each restart re-snapshots the mirror. shutdown() waits
// for in-flight calls (a history write must land), asks the core to flush,
// closes fd 3 (the core exits on EOF) and waits for the exit. Electron's job
// object kills the core if Electron itself dies.
//
// Core → host requests (`host.*`, e.g. host.run.start from aio_core/downloads.py)
// are served from the registry set with setHostMethods (main.js registers
// core/runs-host.js). setOnConnect's hook runs INSIDE every handshake (the
// first and each restart), before the state turns "ready": main.js adopts its
// live runs there, because a restarted core knows nothing of the processes the
// host still owns. It must run before "ready" because calls waiting in
// whenReady() are released at "ready": an exit report reaching the new core
// before the adopt would be dropped as an unknown run.
//
// Used by: main.js (grep coreClient), electron/core/router.js (renderer calls).
// ============================================================

const { spawn } = require("child_process");
const { EventEmitter } = require("events");
const { CONTRACT_HASH, PROTOCOL, UNTIMED_CORE_METHODS } = require("./contract.gen");

const READY_TIMEOUT_MS = 20000;
const CALL_TIMEOUT_MS = 30000;
const SHUTDOWN_TIMEOUT_MS = 4000;
// Restart budget: an exit storm (e.g. a syntax error in python-src) must end
// in a visible failure, not a respawn loop.
const MAX_RESTARTS = 3;
const RESTART_WINDOW_MS = 60000;
const TAIL_LINES = 40;

class CoreClient extends EventEmitter {
  /**
   * @param {object} o
   * @param {() => {pythonCmd: string, cwd: string, env: object}} o.getSpawn  re-read per (re)start
   * @param {string} o.userDataDir  folder holding settings.json, history, queue snapshot
   * @param {import("./mirror").CoreMirror} o.mirror
   * Emits "event" (method, params) for core notifications other than core.ready,
   * and "state" (state) on every state change.
   */
  constructor({ getSpawn, userDataDir, mirror }) {
    super();
    this._getSpawn = getSpawn;
    this._userDataDir = userDataDir;
    this._mirror = mirror;
    this._proc = null;
    this._pending = new Map();
    this._nextId = 1;
    this._tail = [];
    this._restarts = [];
    this._stopping = false;
    this.state = "idle"; // idle | starting | ready | restarting | failed | stopped
    this.lastError = null;
    this._readyWaiters = [];
    this._hostMethods = {};
    this._onConnect = null;
  }

  // ── public ──

  /** Resolves with the hello reply; rejects with an Error carrying the stderr tail. */
  async start() {
    this._stopping = false;
    this._setState("starting");
    try {
      const hello = await this._spawnAndHandshake();
      this._setState("ready");
      return hello;
    } catch (err) {
      this._fail(err);
      throw err;
    }
  }

  /**
   * For "aio:ready": {ok:true} once ready, {ok:false, error} when the core
   * failed or was stopped. Waits while starting/restarting.
   */
  whenReady() {
    if (this.state === "ready") return Promise.resolve({ ok: true });
    if (this.state === "failed" || this.state === "stopped") {
      return Promise.resolve({ ok: false, error: this.lastError || `core ${this.state}` });
    }
    return new Promise((resolve) => this._readyWaiters.push(resolve));
  }

  /**
   * Start again after the core gave up ("failed": the restart budget ran out
   * mid-session). The renderer's boot banner Retry (contract restartCore →
   * main.js "core:restart"). A fresh budget, and the same handshake + adopt
   * hook a restart runs, so live runs are handed over again. Resolves
   * {ok, restarted, error?}; never rejects. Any other state is left alone:
   * ready/starting/restarting answer {ok:true, restarted:false} (the waiters in
   * whenReady already cover a start in progress), stopped (quitting) refuses.
   */
  async retry() {
    if (this.state === "stopped" || this._stopping) return { ok: false, restarted: false, error: "the app is quitting" };
    if (this.state !== "failed") return { ok: true, restarted: false };
    this._restarts = [];
    this.lastError = null;
    this._setState("restarting");
    try {
      await this._spawnAndHandshake();
      this._setState("ready");
      return { ok: true, restarted: true };
    } catch (err) {
      this._fail(err);
      return { ok: false, restarted: true, error: this.lastError };
    }
  }

  /**
   * JSON-RPC call; rejects on a core error (err.code, err.data) or timeout.
   * While the core is starting or restarting the call waits for it, so a
   * history write issued during a restart lands instead of being dropped.
   * timeoutMs 0 = none: the call still ends when the core exits.
   */
  async call(method, params = {}, { timeoutMs = UNTIMED_CORE_METHODS.includes(method) ? 0 : CALL_TIMEOUT_MS } = {}) {
    if (this.state !== "ready") {
      const r = await this.whenReady();
      if (!r.ok) throw new Error(`app core unavailable: ${r.error}`);
    }
    return this._send(method, params, timeoutMs);
  }

  /**
   * Fire-and-forget notification (no reply). Returns false, sending nothing,
   * while the core is not ready: only for messages whose content a later
   * message supersedes (core.runs.records — adopt re-sends the newest state).
   * Not for anything that must survive a crash: a write the core never read is
   * lost without an error (runs-host.js _flushLines uses call() for that).
   */
  notify(method, params = {}) {
    if (this.state !== "ready" || !this._proc) return false;
    try {
      this._proc.stdio[3].write(JSON.stringify({ jsonrpc: "2.0", method, params }) + "\n", "utf8");
      return true;
    } catch {
      return false;
    }
  }

  /** {method: (params) => result | Promise<result>} served to the core's host.* requests. */
  setHostMethods(methods) {
    this._hostMethods = { ...this._hostMethods, ...methods };
  }

  /**
   * hook(send) runs at the end of every handshake, before "ready"; `send`
   * (method, params) → Promise is the only way to reach the core from inside it
   * (call() would wait for the ready this hook is holding back). A rejection
   * fails the handshake: a host that cannot hand over its runs must not serve.
   */
  setOnConnect(hook) {
    this._onConnect = hook;
  }

  /** Flush and stop; no restart afterwards. Safe to call twice. */
  async shutdown({ timeoutMs = SHUTDOWN_TIMEOUT_MS } = {}) {
    this._stopping = true;
    const proc = this._proc;
    if (!proc) {
      this._setState("stopped");
      return;
    }
    const exited = new Promise((r) => proc.once("exit", r));
    // Each step gets its OWN budget. With one shared deadline, a call still
    // pending at quit (any long one) spent the whole budget, the flush request
    // then raced an already-expired deadline and was skipped, and the core was
    // killed with its queue/history unflushed.
    const budget = () => new Promise((r) => setTimeout(r, timeoutMs));
    // In-flight calls first (history writes from cancelled downloads), then
    // the flush request, then EOF on fd 3.
    await Promise.race([Promise.allSettled([...this._pending.values()].map((p) => p.promise)), budget()]);
    await Promise.race([this._send("core.shutdown", {}, timeoutMs).catch(() => {}), budget()]);
    try { proc.stdio[3].end(); } catch {}
    const done = await Promise.race([exited.then(() => true), budget().then(() => false)]);
    if (!done) {
      try { proc.kill(); } catch {}
    }
    this._setState("stopped");
  }

  stderrTail() {
    return this._tail.join("\n");
  }

  // ── internals ──

  _setState(s) {
    this.state = s;
    if (s === "ready" || s === "failed" || s === "stopped") {
      const res = s === "ready" ? { ok: true } : { ok: false, error: this.lastError || `core ${s}` };
      const waiters = this._readyWaiters;
      this._readyWaiters = [];
      for (const w of waiters) w(res);
    }
    this.emit("state", s);
  }

  _fail(err) {
    this.lastError = err && err.message ? err.message : String(err);
    this._setState("failed");
  }

  _spawnAndHandshake() {
    const { pythonCmd, cwd, env } = this._getSpawn();
    const proc = spawn(pythonCmd, ["-u", "-m", "aio_core", "--user-data", this._userDataDir], {
      cwd,
      // PYTHONUTF8: the core's own prints must not die on a cp1252 console
      // code page (P0 measured UnicodeEncodeError on Korean titles).
      env: { ...process.env, ...env, PYTHONUTF8: "1", PYTHONUNBUFFERED: "1" },
      stdio: ["ignore", "pipe", "pipe", "pipe", "pipe"],
      windowsHide: true,
    });
    this._proc = proc;
    this._pipeLog(proc.stdout, "out");
    this._pipeLog(proc.stderr, "err");
    // Framing state is per process, and a replaced process's late output is
    // dropped: after a restart the new core counts settings seq from 0 again,
    // so a stale settings.changed from the dead one must never reach the mirror.
    const buf = [];
    proc.stdio[4].on("data", (d) => {
      if (this._proc === proc) this._onData(buf, d);
    });
    proc.stdio[3].on("error", () => {}); // EPIPE after the core died; exit handler reports it

    return new Promise((resolve, reject) => {
      let settled = false;
      const finish = (err, val) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        this.removeListener("_ready", onReady);
        if (err) {
          try { proc.kill(); } catch {}
          reject(err);
        } else resolve(val);
      };
      const timer = setTimeout(
        () => finish(this._errWithTail(`app core did not start within ${READY_TIMEOUT_MS / 1000}s`)),
        READY_TIMEOUT_MS,
      );
      const onReady = async () => {
        try {
          const hello = await this._send("core.hello", { host: "electron", protocol: PROTOCOL, contractHash: CONTRACT_HASH }, READY_TIMEOUT_MS);
          for (const w of hello.warnings || []) console.warn(`[core] ${w}`);
          const snap = await this._send("core.settings.stored", {}, READY_TIMEOUT_MS);
          this._mirror.reset(snap.stored, snap.seq);
          if (this._onConnect) {
            await this._onConnect((method, params) => {
              if (this._proc !== proc) return Promise.reject(new Error("app core replaced during start-up"));
              return this._send(method, params, READY_TIMEOUT_MS);
            });
          }
          finish(null, hello);
        } catch (e) {
          finish(this._errWithTail(`app core handshake failed: ${e.message}`));
        }
      };
      this.once("_ready", onReady);
      proc.once("error", (e) => finish(this._errWithTail(`could not start the app core with "${pythonCmd}": ${e.message}`)));
      proc.once("exit", (code, signal) => {
        this._onExit(proc, code, signal);
        finish(this._errWithTail(`app core exited during start-up (code ${code}${signal ? `, ${signal}` : ""})`));
      });
    });
  }

  _onExit(proc, code, signal) {
    if (this._proc !== proc) return;
    this._proc = null;
    const err = new Error(`app core exited (code ${code}${signal ? `, ${signal}` : ""})`);
    for (const p of this._pending.values()) p.reject(err);
    this._pending.clear();
    if (this._stopping || this.state !== "ready") return;
    console.error(`[core] ${err.message}\n${this.stderrTail()}`);
    const now = Date.now();
    this._restarts = this._restarts.filter((t) => now - t < RESTART_WINDOW_MS);
    if (this._restarts.length >= MAX_RESTARTS) {
      this._fail(this._errWithTail(`app core keeps exiting (${MAX_RESTARTS} restarts in ${RESTART_WINDOW_MS / 1000}s)`));
      return;
    }
    this._restarts.push(now);
    this._setState("restarting");
    setTimeout(() => {
      if (this._stopping) return;
      this._spawnAndHandshake().then(
        () => this._setState("ready"),
        (e) => this._fail(e),
      );
    }, 500);
  }

  _errWithTail(msg) {
    const tail = this.stderrTail();
    const e = new Error(tail ? `${msg}\n--- core output (last lines) ---\n${tail}` : msg);
    return e;
  }

  _pipeLog(stream, tag) {
    let partial = "";
    stream.setEncoding("utf8");
    stream.on("data", (chunk) => {
      const lines = (partial + chunk).split(/\r?\n/);
      partial = lines.pop();
      for (const line of lines) {
        if (!line) continue;
        console.log(`[core:${tag}] ${line}`);
        this._tail.push(line);
        if (this._tail.length > TAIL_LINES) this._tail.shift();
      }
    });
  }

  _send(method, params, timeoutMs) {
    const proc = this._proc;
    if (!proc) return Promise.reject(new Error("app core not running"));
    const id = this._nextId++;
    let entry;
    const promise = new Promise((resolve, reject) => {
      const timer = timeoutMs && setTimeout(() => {
        this._pending.delete(id);
        reject(new Error(`app core call ${method} timed out after ${timeoutMs} ms`));
      }, timeoutMs);
      entry = {
        resolve: (v) => { clearTimeout(timer); resolve(v); },
        reject: (e) => { clearTimeout(timer); reject(e); },
      };
    });
    entry.promise = promise.catch(() => {});
    this._pending.set(id, entry);
    try {
      proc.stdio[3].write(JSON.stringify({ jsonrpc: "2.0", id, method, params }) + "\n", "utf8");
    } catch (e) {
      this._pending.delete(id);
      entry.reject(e);
    }
    return promise;
  }

  // NDJSON framing over fd 4: JSON never contains a raw newline, so a line is
  // a message; chunks may split lines anywhere (including inside a UTF-8
  // sequence, hence Buffers until the newline).
  _onData(buf, d) {
    let start = 0;
    let i;
    while ((i = d.indexOf(10, start)) !== -1) {
      buf.push(d.subarray(start, i));
      start = i + 1;
      const line = Buffer.concat(buf).toString("utf8");
      buf.length = 0;
      if (line.trim()) this._onMessage(line);
    }
    if (start < d.length) buf.push(d.subarray(start));
  }

  // A core → host request. Always answered (result or error) so the core never
  // waits forever; the reply goes to the process that asked, never to a
  // replacement started meanwhile (its ids would collide).
  _serveHost(msg) {
    const proc = this._proc;
    const reply = (body) => {
      if (!proc || this._proc !== proc) return;
      try { proc.stdio[3].write(JSON.stringify({ jsonrpc: "2.0", id: msg.id, ...body }) + "\n", "utf8"); } catch {}
    };
    const fn = this._hostMethods[msg.method];
    if (!fn) {
      reply({ error: { code: -32601, message: `host has no method ${msg.method}` } });
      return;
    }
    Promise.resolve()
      .then(() => fn(msg.params || {}))
      .then(
        (result) => reply({ result: result === undefined ? null : result }),
        (e) => reply({ error: { code: -32000, message: (e && e.message) || String(e) } }),
      );
  }

  _onMessage(line) {
    let msg;
    try {
      msg = JSON.parse(line);
    } catch {
      console.error(`[core] unparseable line from core: ${line.slice(0, 200)}`);
      return;
    }
    if (msg.method !== undefined) {
      if (msg.id !== undefined) {
        this._serveHost(msg);
        return;
      }
      if (msg.method === "core.ready") {
        this.emit("_ready");
        return;
      }
      if (msg.method === "settings.changed" && msg.params) {
        this._mirror.apply(msg.params.stored, msg.params.seq);
      }
      this.emit("event", msg.method, msg.params);
      return;
    }
    const entry = this._pending.get(msg.id);
    if (!entry) return;
    this._pending.delete(msg.id);
    if (msg.error) {
      const e = new Error(msg.error.message || "app core error");
      e.code = msg.error.code;
      e.data = msg.error.data;
      entry.reject(e);
    } else {
      entry.resolve(msg.result);
    }
  }
}

module.exports = { CoreClient };
