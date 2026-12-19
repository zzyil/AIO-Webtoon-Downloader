// Oracle for the P3 S4 port of the chapter update check: runs the ORIGINAL
// JavaScript (main.js _checkSeriesUpdates + _volumeLabelsOnDisk, library.js,
// series-ledger.js and update-check-record.js as of git 1d8e8b5, the last
// commit before the move to aio_core) on recorded `--list-chapters` output.
//
// Used by tests/test_aio_core_update_check.py (and the real-library tape fold
// it runs when AIO_UPDATE_TAPES is set). Input on stdin, JSON:
//   { rev, tmp, cases: [{folderPath, peerFolders?, includeVolumes?, collapseSplits?,
//                        settings}],
//     tapes: { <JSON of the argv after "-u aio-dl.py">: {code, stdout, stderr} },
//     rows?: [{base, result}], groups?: {entries, ranks} }
// Output: { results: [{result, argvs}], rows: [resultRow…], groups: [...] }.
// `spawn` is faked from the tapes (no tape → exit 1, "no tape for …"), so the
// old code's own argv decisions are recorded and compared too.
"use strict";
const { execFileSync } = require("child_process");
const { EventEmitter } = require("events");
const fs = require("fs");
const path = require("path");

const REPO = path.resolve(__dirname, "..", "..");

function gitShow(rev, file) {
  return execFileSync("git", ["show", `${rev}:${file}`], { cwd: REPO, encoding: "utf8", maxBuffer: 64 << 20 });
}

function main(input) {
  const rev = input.rev || "1d8e8b5";
  // The old modules, written beside each other so their relative requires work.
  const dir = fs.mkdtempSync(path.join(input.tmp, "old-electron-"));
  for (const f of ["library.js", "series-ledger.js", "update-check-record.js"]) {
    fs.writeFileSync(path.join(dir, f), gitShow(rev, `UI-source/electron/${f}`));
  }
  const library = require(path.join(dir, "library.js"));
  const seriesLedger = require(path.join(dir, "series-ledger.js"));
  const { resultRow } = require(path.join(dir, "update-check-record.js"));

  const mainSrc = gitShow(rev, "UI-source/electron/main.js");
  const start = mainSrc.indexOf("  async function _volumeLabelsOnDisk(");
  const end = mainSrc.indexOf("  // ── Which sites offer native volumes ──");
  if (start < 0 || end < start) throw new Error("could not find _checkSeriesUpdates in the old main.js");
  const src = mainSrc.slice(start, end);

  let argvs = [];
  let settings = {};
  function spawn(_cmd, args) {
    // Node validates every argument before spawning (ERR_INVALID_ARG_TYPE),
    // thrown inside the old runList's Promise executor → a rejected check.
    args.forEach((v, i) => {
      if (typeof v === "string") return;
      const got = v === null ? "Received null"
        : typeof v === "object" ? `Received an instance of ${Array.isArray(v) ? "Array" : "Object"}`
        : `Received type ${typeof v} (${String(v)})`;
      throw new TypeError(`The "args[${i}]" argument must be of type string. ${got}`);
    });
    const argv = args.slice(2); // drop "-u", scriptPath
    argvs.push(argv);
    const tape = input.tapes[JSON.stringify(argv)];
    const proc = new EventEmitter();
    proc.stdout = new EventEmitter();
    proc.stderr = new EventEmitter();
    proc.kill = () => {};
    setImmediate(() => {
      if (!tape) {
        proc.stderr.emit("data", Buffer.from(`no tape for ${JSON.stringify(argv)}`));
        proc.emit("close", 1);
        return;
      }
      if (tape.stdout) proc.stdout.emit("data", Buffer.from(tape.stdout, "utf8"));
      if (tape.stderr) proc.stderr.emit("data", Buffer.from(tape.stderr, "utf8"));
      proc.emit("close", tape.code);
    });
    return proc;
  }
  const scriptPath = path.join(dir, "library.js"); // exists: the no_script check passes
  const check = new Function(
    "require", "path", "fs", "spawn", "history", "resolveSpawnPaths", "buildPythonEnv", "seriesLedger",
    "getChaptersOnDevice", "getImageChaptersOnDevice",
    `${src}\nreturn _checkSeriesUpdates;`,
  )(
    require, path, fs, spawn, { getSettings: () => settings },
    () => ({ pythonCmd: "python", scriptPath, workingDir: dir }), () => ({}), seriesLedger,
    library.getChaptersOnDevice, library.getImageChaptersOnDevice,
  );

  return (async () => {
    const results = [];
    for (const c of input.cases || []) {
      argvs = [];
      settings = c.settings || {};
      const result = await check(c.folderPath, {
        collapseSplits: !!c.collapseSplits,
        includeVolumes: !!c.includeVolumes,
        peerFolders: c.peerFolders || [],
      });
      results.push({ result, argvs });
    }
    const rows = (input.rows || []).map((x) => resultRow(x.base, x.result));
    let groups = [];
    if (input.groups) {
      // groupEntriesBySeries sorts a multi-member group with naturalCompare,
      // i.e. Intl.Collator — the same collator the Python side is handed.
      groups = library.groupEntriesBySeries(input.groups.entries).map((g) => ({
        key: g.key, primary: g.primary.folderPath, members: g.members.map((m) => m.folderPath),
      }));
    }
    fs.rmSync(dir, { recursive: true, force: true });
    return { results, rows, groups };
  })();
}

let data = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (d) => { data += d; });
process.stdin.on("end", () => {
  main(JSON.parse(data)).then(
    (out) => process.stdout.write(JSON.stringify(out)),
    (err) => { process.stderr.write(String(err && err.stack || err)); process.exit(1); },
  );
});
