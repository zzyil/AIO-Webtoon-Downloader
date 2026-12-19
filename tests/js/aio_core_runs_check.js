// End-to-end check of the P2 run protocol (plan sync-temp/plans/android-shared-ui.md
// §14.2): the REAL electron/core/client.js + electron/core/runs-host.js (plain
// Node, no Electron) with the REAL `python -m aio_core`, running
// tests/js/fake_engine.py in place of aio-dl.py (same stdout record format).
// Run by tests/test_aio_core_transport.py:
//   node tests/js/aio_core_runs_check.js <python> <repoRoot> <tmpDir>
// Prints one JSON line {ok, checks:[...], error?}; exit code 0 only when all pass.

const path = require("path");
const fs = require("fs");

const [python, repo, tmp] = process.argv.slice(2);
const E = path.join(repo, "UI-source", "electron");
const { CoreClient } = require(path.join(E, "core", "client.js"));
const { CoreMirror } = require(path.join(E, "core", "mirror.js"));
const { RunsHost } = require(path.join(E, "core", "runs-host.js"));
const { CORE_EVENT_CHANNELS } = require(path.join(E, "core", "contract.gen.js"));

const userData = path.join(tmp, "userData");
const workDir = path.join(tmp, "work");
fs.mkdirSync(userData, { recursive: true });
fs.mkdirSync(workDir, { recursive: true });
const FAKE = path.join(repo, "tests", "js", "fake_engine.py");

const checks = [];
const check = (name, ok, detail) => checks.push({ name, ok: !!ok, ...(detail !== undefined ? { detail } : {}) });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// One "app session": a client + host pair, as main.js wires them.
function makeApp() {
  const ui = []; // [channel, payload] the renderer would receive
  const mirror = new CoreMirror();
  const client = new CoreClient({
    userDataDir: userData,
    mirror,
    getSpawn: () => ({ pythonCmd: python, cwd: repo, env: { PYTHONPATH: repo } }),
  });
  const host = new RunsHost({
    sendToUI: (ch, p) => ui.push([ch, p]),
    extraEnv: { AIO_TEST_REPO: repo },
    core: client,
    workingDirDefault: workDir,
    getSpawnPaths: () => ({ pythonCmd: python, scriptPath: FAKE, workingDir: workDir }),
  });
  client.setHostMethods(host.hostMethods());
  client.setOnConnect((send) => host.adopt(send));
  client.on("event", (method, params) => {
    const ch = CORE_EVENT_CHANNELS[method];
    if (ch) ui.push([ch, params]);
  });
  return { ui, client, host, mirror };
}

async function until(pred, ms = 15000, step = 25) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    const v = pred();
    if (v) return v;
    await sleep(step);
  }
  return null;
}
const completeOf = (app, id) => app.ui.find(([ch, p]) => ch === "download-complete" && p.downloadId === id)?.[1];
const lastView = (app) => [...app.ui].reverse().find(([ch]) => ch === "downloads-changed")?.[1]?.view;
const logsOf = (app, id) => app.ui.filter(([ch, p]) => ch === "download-log" && p.downloadId === id).map(([, p]) => p.line);

(async () => {
  // ── 1. a run end to end ──
  const app = makeApp();
  await app.client.start();
  const r1 = await app.client.call("core.queue.enqueue", { url: "fake://ok/3/hA", args: {} });
  check("enqueue starts at once", r1.status === "started" && /^dl_/.test(r1.downloadId), r1);
  const c1 = await until(() => completeOf(app, r1.downloadId));
  check("run completes", c1 && c1.result.status === "completed" && c1.result.exitCode === 0, c1);
  check("progress from engine records", c1 && c1.result.totalChapters === 3 && c1.result.processedChapters === 3
    && c1.result.title === "Fake hA — 한국어" && c1.result.hid === "hA" && c1.result.phase === "done", c1 && c1.result);
  const l1 = logsOf(app, r1.downloadId);
  check("command line logged without the transport flag",
    l1[0] && l1[0].startsWith("$ ") && l1[0].includes("fake://ok/3/hA") && !l1[0].includes("--events-jsonl"), l1[0]);
  check("stdout + stderr logged, records not", l1.includes("fake engine: hello log line")
    && l1.includes("progress noise on stderr") && !l1.some((l) => l.includes("\x1e")), l1);
  check("text before a mid-line record is logged", l1.includes("partial text before a record"), l1);
  // The lines went through the core's log (aio_core/run_log.py): ordered, kept,
  // and closed by the core's divider after the run's last line.
  const sent1 = app.ui.filter(([ch, p]) => ch === "download-log" && p.downloadId === r1.downloadId).map(([, p]) => p);
  const seqs = sent1.map((p) => p.seq);
  check("log lines carry the core's order", sent1.length > 0 && seqs.every((n, i) => typeof n === "number" && (i === 0 || n > seqs[i - 1])), seqs);
  check("the run's divider closes its lines", sent1.at(-1)?.level === "divider" && sent1.at(-1)?.status === "completed", sent1.at(-1));
  const tail1 = await app.client.call("core.runs.logTail");
  check("the tail holds what was sent", JSON.stringify(tail1.lines.filter((e) => e.downloadId === r1.downloadId).map((e) => e.seq)) === JSON.stringify(seqs), tail1.lines.length);
  check("progress pushed with rev", app.ui.some(([ch, p]) => ch === "download-progress" && p.downloadId === r1.downloadId
    && typeof p.rev === "number" && p.progress.title), null);
  const h1 = await app.client.call("core.history.list");
  check("history written", h1[0] && h1[0].downloadId === r1.downloadId && h1[0].status === "completed", h1[0]);
  check("host forgets the acknowledged run", await until(() => app.host.runningCount() === 0 && app.host._runs.size === 0, 3000));

  // ── 2. serial queue, cancel through the host, next item starts ──
  const s = await app.client.call("core.queue.enqueue", { url: "fake://slow/hB", args: {} });
  const q = await app.client.call("core.queue.enqueue", { url: "fake://fail/hC", args: {} });
  check("second item queued behind the anchor", s.status === "started" && q.status === "queued", { s, q });
  await until(() => app.host.getRunning().some((r) => r.downloadId === s.downloadId && r.title));
  check("host reads the title for the quit dialog",
    app.host.getRunning().find((r) => r.downloadId === s.downloadId)?.title === "Fake hB — 한국어");
  app.host.cancel(s.downloadId);
  const cS = await until(() => completeOf(app, s.downloadId));
  check("cancelled run ends cancelled (D-P2-1)", cS && cS.result.status === "cancelled", cS && cS.result);
  const failId = await until(() => {
    const v = lastView(app);
    return v && Object.keys(v.runs).find((k) => v.runs[k].url === "fake://fail/hC");
  });
  check("queue advanced after the cancel", !!failId);
  const cF = await until(() => failId && completeOf(app, failId));
  check("non-zero exit = failed", cF && cF.result.status === "failed" && cF.result.exitCode === 3, cF && cF.result);

  // ── 3. core crash while a run is live: adopted, keeps reporting ──
  const d = await app.client.call("core.queue.enqueue", { url: "fake://slow/hD", args: {} });
  await until(() => app.ui.some(([ch, p]) => ch === "download-progress" && p.downloadId === d.downloadId && p.progress.processedChapters >= 2));
  const restarted = new Promise((r) => app.client.on("state", (st) => st === "ready" && r()));
  process.kill(app.client._proc.pid);
  await restarted;
  const vD = await app.client.call("core.downloads.view");
  check("live run adopted after a core crash", vD.runs[d.downloadId]?.status === "running" && vD.anchorId === d.downloadId, vD.runs[d.downloadId]);
  const before = app.ui.length;
  check("records flow to the new core", await until(() => app.ui.slice(before).some(([ch, p]) => ch === "download-progress" && p.downloadId === d.downloadId)));

  // ── 4. the process exits while the core is down: the exit is not lost ──
  const restarted2 = new Promise((r) => app.client.on("state", (st) => st === "ready" && r()));
  process.kill(app.client._proc.pid);
  app.host.cancel(d.downloadId); // Stop works with the core down
  await restarted2;
  const cD = await until(() => completeOf(app, d.downloadId));
  check("exit during core downtime recorded after the restart", cD && cD.result.status === "cancelled", cD && cD.result);
  const h4 = await app.client.call("core.history.list");
  check("…and in history", h4.some((e) => e.downloadId === d.downloadId && e.status === "cancelled"));

  // ── 5. quit with a run live, relaunch: it comes back as a resume job ──
  fs.mkdirSync(path.join(workDir, "tmp_hE"), { recursive: true });
  fs.writeFileSync(path.join(workDir, "tmp_hE", "run_params.json"), JSON.stringify({ format: "cbz" }));
  const e = await app.client.call("core.queue.enqueue", { url: "fake://slow/hE", args: {} });
  await until(() => app.ui.some(([ch, p]) => ch === "download-progress" && p.downloadId === e.downloadId && p.progress.hid === "hE"));
  await sleep(400); // the snapshot's debounced write that records the hid
  app.host.setQuitting();
  await app.client.call("core.runs.quitting", {});
  let refused = null;
  try { await app.host.hostMethods()["host.run.start"]({ runId: "x", argv: [] }); } catch (err) { refused = err; }
  check("no starts while quitting", !!refused);
  await app.host.cancelAll();
  await app.client.shutdown();
  check("quit killed the run", app.host.runningCount() === 0);
  const snap = JSON.parse(fs.readFileSync(path.join(userData, "download_queue.json"), "utf8"));
  check("killed-at-quit run stays in the snapshot", snap.running.some((r) => r.downloadId === e.downloadId && r.hid === "hE"), snap.running);

  const app2 = makeApp(); // a new launch: new host session
  await app2.client.start();
  const v2 = await app2.client.call("core.downloads.view");
  const resumed = Object.entries(v2.runs).find(([, r]) => r.tmpDir && r.tmpDir.endsWith("tmp_hE"));
  check("restored as a resume run before anything else", !!resumed && resumed[1].status === "running", v2);
  if (resumed) {
    app2.host.cancel(resumed[0]);
    await until(() => completeOf(app2, resumed[0]));
  }
  await app2.client.shutdown();

  // ── 6. the shared scenario table (tests/js/host_scenarios.json; the Python
  //       process host answers the same table: tests/test_aio_core_proc_engine.py) ──
  const table = JSON.parse(fs.readFileSync(path.join(repo, "tests", "js", "host_scenarios.json"), "utf8"));
  const app3 = makeApp();
  await app3.client.start();
  for (const sc of table.runs) {
    const r = await app3.client.call("core.queue.enqueue", { url: sc.url, args: {} });
    if (sc.stopWhen) {
      await until(() => app3.ui.some(([ch, p]) => ch === "download-progress" && p.downloadId === r.downloadId
        && Object.entries(sc.stopWhen).every(([k, v]) => (p.progress[k] || 0) >= v)));
      app3.host.cancel(r.downloadId);
    }
    const c = await until(() => completeOf(app3, r.downloadId));
    const res = (c && c.result) || {};
    check(`[table] ${sc.name}: result`, Object.entries(sc.result).every(([k, v]) => res[k] === v), res);
    const sent = app3.ui.filter(([ch, p]) => ch === "download-log" && p.downloadId === r.downloadId).map(([, p]) => p);
    const lines = sent.map((p) => p.line);
    check(`[table] ${sc.name}: log`, sc.logIncludes.every((l) => lines.includes(l))
      && lines[0] && lines[0].startsWith("$ ") && lines[0].includes(sc.url) && !lines[0].includes("--events-jsonl")
      && !lines.some((l) => l.includes("\x1e")), lines);
    check(`[table] ${sc.name}: divider`, sent.at(-1)?.level === "divider" && sent.at(-1)?.status === sc.divider, sent.at(-1));
  }
  await app3.client.shutdown();

  const ok = checks.every((c) => c.ok);
  console.log(JSON.stringify({ ok, checks }));
  process.exit(ok ? 0 : 1);
})().catch((e) => {
  console.log(JSON.stringify({ ok: false, checks, error: String((e && e.stack) || e) }));
  process.exit(1);
});
