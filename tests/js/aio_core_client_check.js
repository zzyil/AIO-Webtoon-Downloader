// End-to-end check of the desktop core transport: the REAL electron/core/client.js
// (plain Node, no Electron) spawning the REAL `python -m aio_core` over fd 3/fd 4.
// Run by tests/test_aio_core_transport.py:
//   node tests/js/aio_core_client_check.js <python> <repoRoot> <tmpUserData>
// Prints one JSON line {ok, checks:[...], error?}; exit code 0 only when all pass.

const path = require("path");
const fs = require("fs");

const [python, repo, userData] = process.argv.slice(2);
const { CoreClient } = require(path.join(repo, "UI-source", "electron", "core", "client.js"));
const { CoreMirror } = require(path.join(repo, "UI-source", "electron", "core", "mirror.js"));

const checks = [];
const check = (name, ok, detail) => checks.push({ name, ok: !!ok, ...(detail !== undefined ? { detail } : {}) });

(async () => {
  const mirror = new CoreMirror();
  const client = new CoreClient({ userDataDir: userData, mirror, getSpawn: () => ({ pythonCmd: python, cwd: repo, env: {} }) });
  const hello = await client.start();
  check("hello", hello.protocol === 1 && typeof hello.pid === "number");
  check("mirror filled at start", mirror.filled && mirror.settings().settingsSchemaVersion === 1);
  check("aio:ready answer", (await client.whenReady()).ok === true);

  // Non-ASCII both ways (the core runs with PYTHONUTF8; pipes are binary UTF-8).
  const title = "나 혼자만 레벨업 — ç";
  const saved = await client.call("core.settings.save", { patch: { probeTitle: title } });
  check("save reply", saved.stored.probeTitle === title && saved.seq >= 1);
  check("mirror follows save", mirror.settings().probeTitle === title);
  const resolved = await client.call("core.settings.get");
  check("resolved defaults", resolved.verboseAlways === true && resolved.logUpdateInterval === 100 && resolved.probeTitle === title);

  // Many concurrent calls: replies must match ids (framing under load).
  const many = await Promise.all(Array.from({ length: 200 }, (_, i) =>
    client.call("core.history.update", { downloadId: `d${i}`, result: { i } })));
  check("200 concurrent calls", many.every((e, i) => e.downloadId === `d${i}` && e.i === i));
  const hist = await client.call("core.history.list");
  check("history capped at 200 newest-first", hist.length === 200);

  // Errors surface as rejections with the core's code.
  let err = null;
  try { await client.call("core.history.update", { downloadId: "" }); } catch (e) { err = e; }
  check("core error rejects", err && err.code === -32602);

  // Crash → automatic restart → mirror re-snapshotted → calls work again.
  const pid1 = hello.pid;
  const restarting = new Promise((r) => client.once("state", r));
  process.kill(pid1);
  check("crash noticed", (await restarting) === "restarting");
  const afterCrash = await client.call("core.settings.get");
  check("restart after crash", afterCrash.probeTitle === title && client.state === "ready");

  // The banner's Retry (client.retry, main.js "core:restart"): a working core
  // is left alone; a core that spent its restart budget comes back on retry.
  const idle = await client.retry();
  check("retry leaves a ready core alone", idle.ok === true && idle.restarted === false && client.state === "ready");
  for (let i = 0; i < 6 && client.state === "ready"; i++) {
    const next = new Promise((r) => client.once("state", r));
    process.kill(client._proc.pid);
    if ((await next) === "restarting") await client.whenReady();
  }
  check("restart budget spent → failed", client.state === "failed" && !!client.lastError, client.lastError);
  let refusedWhileFailed = null;
  try { await client.call("core.settings.get"); } catch (e) { refusedWhileFailed = e; }
  check("calls refused while failed", !!refusedWhileFailed);
  const states = [];
  const onState = (st) => states.push(st);
  client.on("state", onState);
  const retried = await client.retry();
  client.off("state", onState);
  check("retry brings the core back", retried.ok === true && retried.restarted === true && client.state === "ready", retried);
  check("retry goes restarting → ready", states.join(",") === "restarting,ready", states);
  const afterRetry = await client.call("core.settings.get");
  check("calls work after retry", afterRetry.probeTitle === title);

  // Shutdown flushes in-flight writes before EOF.
  const pending = client.call("core.history.update", { downloadId: "last", result: {} });
  await client.shutdown();
  await pending.catch(() => {});
  const onDisk = JSON.parse(fs.readFileSync(path.join(userData, "download_history.json"), "utf8"));
  check("write in flight at shutdown landed", onDisk[0].downloadId === "last");
  check("state stopped", client.state === "stopped");
  let refused = null;
  try { await client.call("core.settings.get"); } catch (e) { refused = e; }
  check("calls after shutdown are refused", !!refused);

  const ok = checks.every((c) => c.ok);
  console.log(JSON.stringify({ ok, checks }));
  process.exit(ok ? 0 : 1);
})().catch((e) => {
  console.log(JSON.stringify({ ok: false, checks, error: String(e && e.stack || e) }));
  process.exit(1);
});
