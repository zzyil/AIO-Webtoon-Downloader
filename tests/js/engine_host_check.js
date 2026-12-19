// The desktop engine host (UI-source/electron/core/engine-host.js, plain Node,
// no Electron) against the ops of the shared scenario table
// (tests/js/host_scenarios.json), with tests/js/fake_engine.py as the engine and
// a stub core that records the `core.engine.lines` notifies. The Python process
// host answers the same table (tests/test_aio_core_proc_engine.py
// test_shared_ops), so the two cannot drift. Run by tests/test_aio_core_transport.py:
//   node tests/js/engine_host_check.js <python> <repoRoot> <tmpDir>
// Prints one JSON line {ok, checks:[...], error?}; exit code 0 only when all pass.

const path = require("path");
const fs = require("fs");

const [python, repo, tmp] = process.argv.slice(2);
const { EngineHost } = require(path.join(repo, "UI-source", "electron", "core", "engine-host.js"));
const FAKE = path.join(repo, "tests", "js", "fake_engine.py");
const table = JSON.parse(fs.readFileSync(path.join(repo, "tests", "js", "host_scenarios.json"), "utf8"));
fs.mkdirSync(tmp, { recursive: true });

const checks = [];
const check = (name, ok, detail) => checks.push({ name, ok: !!ok, ...(detail !== undefined ? { detail } : {}) });

const notes = []; // [method, params]
const core = { notify: (method, params) => notes.push([method, params]) };
const host = new EngineHost({
  core,
  getSpawnPaths: () => ({ pythonCmd: python, scriptPath: FAKE, workingDir: tmp }),
  extraEnv: { AIO_TEST_REPO: repo },
});
const m = host.hostMethods();

// The evaluator; tests/test_aio_core_proc_engine.py _judge_op is its twin.
function judge(sc, reply, lines) {
  const bad = [];
  for (const [k, v] of Object.entries(sc.reply)) if (reply[k] !== v) bad.push(`reply.${k}=${JSON.stringify(reply[k])}`);
  for (const s of sc.stdoutIncludes || []) if (!reply.stdout.includes(s)) bad.push(`stdout lacks ${s}`);
  for (const s of sc.stderrTailIncludes || []) if (!reply.stderrTail.includes(s)) bad.push(`stderrTail lacks ${s}`);
  let at = 0;
  for (const want of sc.linesInclude || []) {
    const i = lines.findIndex((l, j) => j >= at && l.line === want.line && l.level === want.level);
    if (i === -1) bad.push(`line missing (in order): ${JSON.stringify(want)}`);
    else at = i + 1;
  }
  for (const s of sc.linesExclude || []) if (lines.some((l) => l.line === s)) bad.push(`line streamed: ${s}`);
  if (sc.noLines && lines.length) bad.push(`${lines.length} lines streamed`);
  if (sc.params.stream && !(lines[0] && lines[0].line.startsWith("$ ") && lines[0].level === "info")) {
    bad.push("first line is not the command line");
  }
  return bad;
}

(async () => {
  let n = 0;
  for (const sc of table.ops) {
    const opId = `op_${++n}`;
    const pending = Promise.resolve(m["host.engine.exec"]({ opId, ...sc.params }));
    if (sc.cancelAfterMs) setTimeout(() => m["host.engine.cancel"]({ opId }), sc.cancelAfterMs);
    const reply = await pending;
    const lines = notes.filter(([meth, p]) => meth === "core.engine.lines" && p.opId === opId).flatMap(([, p]) => p.lines);
    const bad = judge(sc, reply, lines);
    check(`[table] ${sc.name}`, bad.length === 0, bad.length ? { bad, reply: { ...reply, stdout: reply.stdout.slice(0, 300) }, lines } : undefined);
  }
  const ok = checks.every((c) => c.ok);
  console.log(JSON.stringify({ ok, checks }));
  process.exit(ok ? 0 : 1);
})().catch((e) => {
  console.log(JSON.stringify({ ok: false, checks, error: String((e && e.stack) || e) }));
  process.exit(1);
});
