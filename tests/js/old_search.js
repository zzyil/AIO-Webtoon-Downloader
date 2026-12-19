// Oracle for the P3 S5 move of cross-site search into the app core: runs the
// ORIGINAL JavaScript as of git 1d8e8b5 (the last commit before aio_core took
// search over) on the cases tests/test_aio_core_search.py sends, plus today's
// electron/core/engine-host.js for the line-hygiene comparison.
//
// Input on stdin, JSON: {rev, tmp, tab: [{query, settings, opts}],
//   sync: [{query, settings}], health: [{prev, result, now}],
//   close: [{exitCode, signal, cancel, stdout}], lines: [{query, opts, argv, chunks}]}
//   (lines: argv is the Python port's build of query + opts; the old side builds its own.)
// Output: {tab: [{shown, argv}], sync: [{argv, multiSource}], health: [map],
//   close: [{ok, value|error, cancelled}], lines: [{old, now}]}.
//
// tab: hooks/useSearch.js runSearch's finalOpts (settingsRef = the case's
//   settings), then main.js search:run's network cap (coreMirror = the same
//   settings), then searcher.js buildSearchArgs — the Search tab's old path.
// sync: sync/find-sources.js _searchOptions → buildSearchArgs, and the
//   multiSource flag find-sources recorded.
// close: searcher.js runSearch's close handler on a fake process.
// lines: what searcher.js sent to onLog vs what engine-host.js streams for the
//   same stderr bytes (both must be the "$ <command>" line, then the same
//   filtered, classified lines).
"use strict";
const { execFileSync } = require("child_process");
const { EventEmitter } = require("events");
const Module = require("module");
const fs = require("fs");
const path = require("path");

const REPO = path.resolve(__dirname, "..", "..");
const gitShow = (rev, file) =>
  execFileSync("git", ["show", `${rev}:${file}`], { cwd: REPO, encoding: "utf8", maxBuffer: 64 << 20 });

// spawn and the tree kill are faked for every module loaded below.
let fakeSpawn = null;
const fakeKill = { killTree: async () => {}, killTreeNow: () => true, trackChild: () => Promise.resolve() };
const realLoad = Module._load;
const realCp = require("child_process");
Module._load = function load(request, parent, isMain) {
  // Resolved at call time: the modules destructure spawn when they load.
  if (request === "child_process") return { ...realCp, spawn: (...a) => (fakeSpawn || realCp.spawn)(...a) };
  if (/proc-kill$/.test(request)) return fakeKill;
  return realLoad.call(this, request, parent, isMain);
};

function fakeProc() {
  const p = new EventEmitter();
  p.stdout = new EventEmitter();
  p.stderr = new EventEmitter();
  p.stdout.setEncoding = () => {};
  p.stderr.setEncoding = () => {};
  p.stdin = null;
  p.pid = 4242;
  p.exitCode = null;
  p.signalCode = null;
  return p;
}

function extract(src, startMarker, endMarker) {
  const i = src.indexOf(startMarker);
  const j = src.indexOf(endMarker, i);
  if (i < 0 || j < i) throw new Error(`marker not found: ${startMarker}`);
  return src.slice(i, j);
}

async function main(input) {
  const rev = input.rev || "1d8e8b5";
  const dir = fs.mkdtempSync(path.join(input.tmp, "old-search-"));
  for (const f of ["searcher.js", "log-filter.js", "resource-limits.js", "library.js", "series-ledger.js"]) {
    fs.writeFileSync(path.join(dir, f), gitShow(rev, `UI-source/electron/${f}`));
  }
  fs.mkdirSync(path.join(dir, "sync"));
  fs.writeFileSync(path.join(dir, "sync", "find-sources.js"), gitShow(rev, "UI-source/electron/sync/find-sources.js"));
  for (const f of ["store.js", "naming.js"]) {
    fs.writeFileSync(path.join(dir, "sync", f), gitShow(rev, `UI-source/electron/sync/${f}`));
  }

  // buildSearchArgs is module-private: compile the file with an export added.
  const searcherSrc = fs.readFileSync(path.join(dir, "searcher.js"), "utf8") +
    "\nmodule.exports.buildSearchArgs = buildSearchArgs;\n";
  const searcherMod = new Module(path.join(dir, "searcher.js"), module);
  searcherMod.filename = path.join(dir, "searcher.js");
  searcherMod.paths = Module._nodeModulePaths(dir);
  searcherMod._compile(searcherSrc, searcherMod.filename);
  const { Searcher, buildSearchArgs } = searcherMod.exports;
  const { searchParallelismForLevel } = require(path.join(dir, "resource-limits.js"));

  const fsSrc = fs.readFileSync(path.join(dir, "sync", "find-sources.js"), "utf8") +
    "\nmodule.exports._searchOptions = _searchOptions;\n";
  const fsMod = new Module(path.join(dir, "sync", "find-sources.js"), module);
  fsMod.filename = path.join(dir, "sync", "find-sources.js");
  fsMod.paths = Module._nodeModulePaths(path.join(dir, "sync"));
  fsMod._compile(fsSrc, fsMod.filename);
  const { _searchOptions } = fsMod.exports;

  // useSearch.js is an ES module importing React: take foldSiteHealth's text.
  const hookSrc = gitShow(rev, "UI-source/src/hooks/useSearch.js");
  const foldText = extract(hookSrc, "export function foldSiteHealth", "\n}\n") + "\n}\n";
  // eslint-disable-next-line no-new-func
  const foldSiteHealth = new Function(`${foldText.replace("export function", "function")}; return foldSiteHealth;`)();

  // runSearch's finalOpts, verbatim from the old hook (s = settingsRef.current).
  const finalOptsText = extract(hookSrc, "    const finalOpts = {", "    };\n") + "    };\n";
  // eslint-disable-next-line no-new-func
  const finalOptsOf = new Function("s", "opts", `${finalOptsText}; return finalOpts;`);

  const out = { tab: [], sync: [], health: [], close: [], lines: [] };

  for (const c of input.tab || []) {
    const finalOpts = finalOptsOf(c.settings, c.opts || {});
    const opts = finalOpts; // main.js search:run received the hook's finalOpts
    const throttledOpts = {
      ...opts,
      searchParallelism: searchParallelismForLevel(opts ? opts.searchParallelism : undefined, c.settings.networkLimit),
    };
    out.tab.push({ shown: JSON.parse(JSON.stringify(finalOpts)), argv: buildSearchArgs(c.query, throttledOpts) });
  }

  for (const c of input.sync || []) {
    const opts = _searchOptions(c.settings);
    out.sync.push({ argv: buildSearchArgs(c.query, opts), multiSource: opts.multiSource === true });
  }

  for (const c of input.health || []) out.health.push(foldSiteHealth(c.prev, c.result, c.now));

  for (const c of input.close || []) {
    let proc;
    fakeSpawn = () => (proc = fakeProc());
    const s = new Searcher({ onLog: () => {} });
    const pr = s.runSearch({ pythonCmd: "python", scriptPath: "aio-dl.py", workingDir: input.tmp, query: "q", opts: {} });
    if (c.cancel) s.cancel();
    if (c.stdout) proc.stdout.emit("data", Buffer.from(c.stdout, "utf8"));
    proc.exitCode = c.exitCode;
    proc.signalCode = c.signal;
    proc.emit("close", c.exitCode, c.signal);
    try {
      out.close.push({ ok: true, value: await pr });
    } catch (e) {
      out.close.push({ ok: false, error: e.message, cancelled: !!e.cancelled });
    }
  }

  const { EngineHost } = require(path.join(REPO, "UI-source", "electron", "core", "engine-host.js"));
  for (const c of input.lines || []) {
    // Old: searcher.js's onLog feed.
    let proc;
    fakeSpawn = () => (proc = fakeProc());
    const old = [];
    const s = new Searcher({ onLog: (_id, line, level) => old.push({ line, level }) });
    const pr = s.runSearch({ pythonCmd: "python", scriptPath: "aio-dl.py", workingDir: input.tmp, query: c.query, opts: c.opts });
    for (const ch of c.chunks) proc.stderr.emit("data", Buffer.from(ch, "utf8"));
    proc.stdout.emit("data", Buffer.from('{"candidates": []}', "utf8"));
    proc.emit("close", 0, null);
    await pr.catch(() => {});
    // Now: engine-host.js streaming the same bytes for a search op.
    const now = [];
    const host = new EngineHost({
      core: { notify: (m, p) => m === "core.engine.lines" && now.push(...p.lines) },
      getSpawnPaths: () => ({ pythonCmd: "python", scriptPath: "aio-dl.py", workingDir: input.tmp }),
      extraEnv: {},
    });
    fakeSpawn = () => (proc = fakeProc());
    const realExists = fs.existsSync;
    fs.existsSync = (p) => (p === "aio-dl.py" ? true : realExists(p));
    let done;
    try {
      done = host._exec({ opId: "x", kind: "search", owner: "search-tab", argv: c.argv, stream: true });
    } finally {
      fs.existsSync = realExists;
    }
    for (const ch of c.chunks) proc.stderr.emit("data", ch);
    proc.emit("close", 0, null);
    await done;
    out.lines.push({ old, now });
  }
  return out;
}

let buf = "";
process.stdin.on("data", (d) => (buf += d));
process.stdin.on("end", () => {
  main(JSON.parse(buf)).then(
    (out) => process.stdout.write(JSON.stringify(out)),
    (e) => {
      process.stderr.write(String(e && e.stack || e));
      process.exit(1);
    },
  );
});
