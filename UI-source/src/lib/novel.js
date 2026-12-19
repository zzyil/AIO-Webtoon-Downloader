// ============================================================
// Novels in the renderer: words, selection and the queue recipe.
//
// The engine's listing (electronAPI.previewNovel → novels/run.py list_json) and a
// check row's `novel` block (aio_core/library/update_check.py diff_novel) name a
// chapter as {uid, sid, label, volume?, is, why?, ignored?}. `is` and `why` are
// novels/plan.py's classes. A chapter is known by `uid` ONLY: labels repeat, may be
// empty and are no numbers, so nothing here sorts or compares them.
//
// Consumers: components/novels/*, SearchTab, DownloadTab, LibraryTab, UpdatesCenter,
// QueueTab, ResumeBar, SettingsTab. No imports (tests/test_novel_ui_twin.py runs it
// in bare node).
// ============================================================

// settings.novelFiles; twin: aio_core/recipe.py NOVEL_FILES.
export const NOVEL_FILES = Object.freeze({ group: "book", split: null, keep: false });

export function novelFiles(settings) {
  const v = settings?.novelFiles;
  return v && typeof v === "object" && !Array.isArray(v) ? { ...NOVEL_FILES, ...v } : { ...NOVEL_FILES };
}

// A size split is stored and sent in bytes (novels/job.py Job.layout), shown in MB.
export const MB = 1048576;
const inMB = (bytes) => Math.round((bytes / MB) * 100) / 100;

// The number field of a split, and back.
export const splitShown = ([how, n]) => (how === "size" ? inMB(n) : n);
export function splitFrom(how, text) {
  const n = Math.max(1, parseInt(text, 10) || 1);
  return [how, how === "size" ? n * MB : n];
}

export const isVolumes = (form) => form === "light_novel";

export function count(n, form, word = "") {
  const noun = isVolumes(form) ? "volume" : "chapter";
  return `${Number(n || 0).toLocaleString("en-US")} ${word ? `${word} ` : ""}${noun}${n === 1 ? "" : "s"}`;
}

export function filesText(files, form) {
  if (isVolumes(form)) return "One book per volume";
  const f = { ...NOVEL_FILES, ...(files || {}) };
  if (f.group === "chapter") return "One book per chapter";
  const text = f.group === "split" && f.split
    ? f.split[0] === "size" ? `A new book every ${splitShown(f.split)} MB` : `A new book every ${f.split[1]} chapters`
    : "One book that grows";
  return f.keep ? `${text}, and each chapter as its own file` : text;
}

// Same meaning, whatever the key order (and null / missing split).
export function sameFiles(a, b) {
  const key = (f) => JSON.stringify([f?.group, f?.group === "split" ? f.split : null, f?.group !== "chapter" && !!f?.keep]);
  return key(a) === key(b);
}

// Crossing out means something only for a chapter a download could fetch.
export const crossable = (u) => u.is === "new" || u.is === "recheck";
// A download would fetch it (novels/plan.py todo).
export const offered = (u) => crossable(u) && !u.ignored;

// The word beside a chapter, or null: {text, tone}.
export function unitTag(u) {
  if (u.ignored && crossable(u)) return { text: "crossed out", tone: "muted" };
  switch (u.is) {
    case "held": return u.nopic ? { text: "in your book, pictures missing", tone: "warning" } : { text: "in your book", tone: "muted" };
    case "waiting": return { text: "downloaded, not in a book yet", tone: "info" };
    case "locked": return { text: "locked on the site", tone: "muted" };
    case "retired": return { text: "replaced on the site", tone: "muted" };
    case "recheck": return { text: "unproven here, the site has it", tone: "warning" };
    default:
      if (u.why === "failed") return { text: "failed last time", tone: "warning" };
      if (u.why === "lost") return { text: "its file is gone", tone: "warning" };
      if (u.why === "unlocked") return { text: "open now", tone: "info" };
      return null;
  }
}

// Every chapter from one row to another, inclusive, that can be ticked.
export function between(units, a, b) {
  const i = units.findIndex((u) => u.uid === a);
  const j = units.findIndex((u) => u.uid === b);
  if (i < 0 || j < 0) return [];
  return units.slice(Math.min(i, j), Math.max(i, j) + 1).filter(offered).map((u) => u.uid);
}

// What the ticks mean for a job. Everything ticked = no list: the run then also takes
// what the site adds before it starts. `off`: Set of unticked uids.
export function jobUnits(units, off) {
  const can = units.filter(offered);
  const picked = can.filter((u) => !off.has(u.uid));
  return picked.length === can.length ? undefined : picked.map((u) => ({ uid: u.uid, sid: u.sid }));
}

// A "novel" recipe (aio_core/recipe.py novel_args); undefined fields are left out.
export function novelRecipe({ job = {}, site, folderPath, title, editionName }) {
  const clean = (o) => Object.fromEntries(Object.entries(o).filter(([, v]) => v !== undefined && v !== null));
  return { kind: "novel", input: clean({ job: clean(job), site, folderPath, title, editionName }) };
}

// Put downloaded chapters into the books, or with a `layout` rearrange them: nothing
// is downloaded (novels/job.py local).
export function localRecipe({ hid, site, folderPath, title, layout }) {
  return novelRecipe({ job: { local: true, hid, layout }, site, folderPath, title });
}

export const isNovelEntry = (entry) => (entry?.trackedKinds || []).includes("novel");

// The badge number and the panel's count.
export const novelNew = (n) => (n ? (n.new || 0) + (n.recheck || 0) : 0);

// What the button of one check row does, from the uids unticked there:
//   finish: nothing to download, chapters wait to go into the book
//   count:  chapters it downloads; units: their list, undefined = all the site has
//   named:  the row names every new chapter (update_check.py names 50 at most); only
//           then can the ticks be obeyed
// A row that was queued or dismissed no longer names what it offered (n.partial,
// update_check.py resolve_row), so "all the site has" would bring that back: its
// chapters are always listed.
export function rowPlan(n, off) {
  const total = novelNew(n);
  const can = (n.items || []).filter(offered);
  const named = can.length === total;
  if (total === 0) return { named, count: 0, finish: !n.busy && ((n.waiting || 0) > 0 || !!n.unfinished) };
  if (!named) return { named, count: total, finish: false };
  const gone = off || new Set();
  const picked = can.filter((u) => !gone.has(u.uid));
  const units = n.partial ? picked.map((u) => ({ uid: u.uid, sid: u.sid })) : jobUnits(can, gone);
  return { named, count: picked.length, units, finish: false };
}

// One check row's novel block in words: what can be done, then what cannot.
export function novelFacts(n) {
  if (!n) return [];
  const out = [];
  if (n.new) out.push(count(n.new, n.form, "new"));
  if (n.opened) out.push(`${n.opened} no longer locked`);
  if (n.recheck) out.push(`${n.recheck} to replace with the site's text`);
  if (n.waiting) out.push(`${n.waiting} waiting to go into the book`);
  if (!n.waiting && n.unfinished) out.push("a book is not finished");
  if (n.locked) out.push(`${n.locked} locked`);
  if (n.ignored) out.push(`${n.ignored} crossed out`);
  return out;
}

// What a finished run left undone, for its card (progress.novel, aio_core/progress.py).
// [] when everything asked for is in the books.
export function runNotes(progress) {
  const n = progress?.novel;
  const out = [];
  if (!n) return out;
  if (n.missed) out.push(`${n.saved} saved, ${n.missed} could not be downloaded. Start it again to retry.`);
  if (n.vanished) out.push(`${n.vanished} chosen ${n.vanished === 1 ? "chapter is" : "chapters are"} no longer listed on the site.`);
  return out;
}
