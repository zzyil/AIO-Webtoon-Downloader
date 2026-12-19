// ============================================================
// Novels in the renderer: words, selection and the queue recipe.
//
// The engine's listing (electronAPI.previewNovel → novels/run.py list_json) and a
// check row's `novel` block (aio_core/library/update_check.py diff_novel) name a
// chapter as {uid, sid, label, volume?, is, why?, ignored?, met?, parts?}. `is`, `why`,
// `met` and `parts` are novels/plan.py's. A chapter is known by `uid` ONLY: labels repeat, may be
// empty and are no numbers, so nothing here sorts or compares them.
// The other input is a search result: the `novels` of --search-json, one
// novels/search.py Hit each (novelRows, probeNote, hitNotes).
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

// What a link is, by the rows of --site-capabilities (sites.handler_capabilities): "only"
// or "path" = a novel, "maybe" = known when the site is read, null = not a novel. Hosts
// are compared whole. Twin: novels/sources/registry.py is_novel_link.
export function novelLink(url, sites) {
  let u;
  try {
    u = new URL(String(url).trim());
  } catch {
    return null;
  }
  const host = u.hostname.toLowerCase().replace(/^www\./, "");
  const s = (Array.isArray(sites) ? sites : []).find((x) => x.novels && (x.domains || []).includes(host));
  if (!s) return null;
  const under = s.novel_path;
  return under && !(u.pathname.startsWith(under) && u.pathname !== under) ? null : s.novels;
}

// A site's name for people, from its stored handler name.
export const siteLabel = (name, sites) => (Array.isArray(sites) ? sites : []).find((s) => s.name === name)?.display_name || name;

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
// A download fetches it only when it is named (plan.py todo `named`): the list calls it
// open but its page looked locked, or the site had no text for it. Never ticked by itself.
export const askable = (u) => !u.ignored && (u.is === "empty" || (u.is === "locked" && !!u.met));
const day = (seconds) => new Date(seconds * 1000).toLocaleDateString("en-GB", { day: "numeric", month: "short" });

// The word beside a chapter, or null: {text, tone}.
export function unitTag(u) {
  if (u.ignored && crossable(u)) return { text: "crossed out", tone: "muted" };
  switch (u.is) {
    case "held":
      if (u.ask) return { text: "in your book, a longer version waits for your decision", tone: "warning" };
      return u.nopic ? { text: "in your book, pictures missing", tone: "warning" } : { text: "in your book", tone: "muted" };
    case "waiting": return { text: "downloaded, not in a book yet", tone: "info" };
    case "locked": return { text: u.met ? `looked locked on ${day(u.met)}` : "locked on the site", tone: "muted" };
    case "empty": return { text: "no text on the site", tone: "muted" };
    case "retired": return { text: "replaced on the site", tone: "muted" };
    case "recheck":
      if (u.why === "grown") return { text: `the site has ${u.parts[1]} parts, yours ${u.parts[0]}`, tone: "info" };
      return { text: "unproven here, the site has it", tone: "warning" };
    default:
      if (u.why === "failed") return { text: "failed last time", tone: "warning" };
      if (u.why === "lost") return { text: "its file is gone", tone: "warning" };
      if (u.why === "unlocked") return { text: "open now", tone: "info" };
      if (u.why === "again") return { text: "looked locked before", tone: "info" };
      return null;
  }
}

// What the ticks stand for, in the list's order: the offered chapters, less `off`, and
// the `askable` ones in `on`. Both are Sets of uids; a uid of neither kind counts for
// nothing, so a Set may outlive the list it was made for.
export const chosen = (units, off, on = new Set()) =>
  units.filter((u) => (offered(u) ? !off.has(u.uid) : askable(u) && on.has(u.uid)));

// Every offered chapter from one row to another, inclusive. `b` is the row that was just
// pressed; `a` can be gone from the list since (a search, another list), then it is `b` alone.
export function between(units, a, b) {
  const j = units.findIndex((u) => u.uid === b);
  if (j < 0) return [];
  const i = units.findIndex((u) => u.uid === a);
  const from = i < 0 ? j : i;
  return units.slice(Math.min(from, j), Math.max(from, j) + 1).filter(offered).map((u) => u.uid);
}

// The ticks when exactly the rows from `a` to `b` stay, as {off, on} for `chosen`; null when
// `a` is not in the list any more: to go on would untick everything. The two ends were
// pressed by hand, so an `askable` one is ticked; those inside are not.
export function onlyBetween(units, a, b) {
  if (!units.some((u) => u.uid === a)) return null;
  const keep = new Set(between(units, a, b));
  return {
    off: new Set(units.filter((u) => offered(u) && !keep.has(u.uid)).map((u) => u.uid)),
    on: new Set(units.filter((u) => askable(u) && (u.uid === a || u.uid === b)).map((u) => u.uid)),
  };
}

// What the ticks mean for a job. Everything ticked = no list: the run then also takes
// what the site adds before it starts. `off`: Set of unticked uids. `on`: Set of ticked
// uids among the `askable` ones; with any of them the list is always written out.
export function jobUnits(units, off, on = new Set()) {
  const all = units.every((u) => (offered(u) ? !off.has(u.uid) : !(askable(u) && on.has(u.uid))));
  return all ? undefined : named(chosen(units, off, on));
}
const named = (units) => units.map((u) => ({ uid: u.uid, sid: u.sid, label: u.label }));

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

// What the user said to longer versions of volumes, {uid: "replace" | "keep"}: they are
// here already, so this is a local run too (novels/job.py answers).
export function answerRecipe({ hid, site, folderPath, title, answers }) {
  return novelRecipe({ job: { local: true, hid, answers }, site, folderPath, title });
}

// One open question. A version that has grown again since is a new one.
export const questionKey = (q, ask) => [q.folderPath, ask.uid, ask.theirs?.words].join("\n");

// The two versions side by side (novels/run.py _has), as {rows: [{what, ours, theirs,
// less}], lost: text | null}. less: the site's version has less of it. Lines that are zero
// on both sides are left out.
export function compareVersions(ask) {
  const { ours, theirs } = ask;
  const num = (x) => (x ?? 0).toLocaleString("en-US");
  const kinds = [
    ["words", "Words", null], ["pictures", "Pictures", "pictures"],
    ["italics", "Paragraphs with italics or bold", "italics"], ["breaks", "Scene breaks", "scene breaks"],
  ];
  const rows = kinds.filter(([k]) => k === "words" || ours?.[k] || theirs?.[k]).map(([k, what]) => ({
    what, ours: ours ? num(ours[k]) : "?", theirs: num(theirs?.[k]), less: !!ours && (theirs?.[k] ?? 0) < ours[k],
  }));
  const gone = kinds.filter(([k, , name]) => name && ours?.[k] > 0 && !theirs?.[k]).map(([, , name]) => name);
  const list = gone.length > 1 ? `${gone.slice(0, -1).join(", ")} and ${gone[gone.length - 1]}` : gone[0];
  const lost = !ours ? "Your book could not be read for the comparison." : gone.length ? `The site's version has no ${list}.` : null;
  return { rows, lost };
}

export const isNovelEntry = (entry) => (entry?.trackedKinds || []).includes("novel");

// The badge number and the panel's count.
export const novelNew = (n) => (n ? (n.new || 0) + (n.recheck || 0) : 0);

// What the button of one check row does, from the uids unticked there (`off`) and the
// askable ones ticked there (`on`; a check row names none, listPlan's lists do):
//   finish: nothing to download, chapters wait to go into the book
//   count:  chapters it downloads; units: their list, undefined = all the site has
//   named:  the row names every new chapter (update_check.py names 50 at most); only
//           then can the ticks be obeyed
// A row that was queued or dismissed no longer names what it offered (n.partial,
// update_check.py resolve_row), so "all the site has" would bring that back: its
// chapters are always listed.
export function rowPlan(n, off, on) {
  const total = novelNew(n);
  const items = n.items || [];
  const complete = items.filter(offered).length === total;
  if (!complete) return { named: false, count: total, finish: false };
  const gone = off || new Set();
  const picked = chosen(items, gone, on);
  if (total === 0 && !picked.length) return { named: true, count: 0, finish: !n.busy && ((n.waiting || 0) > 0 || !!n.unfinished) };
  const units = n.partial ? named(picked) : jobUnits(items, gone, on);
  return { named: true, count: picked.length, units, finish: false };
}

// The same for a whole list (NovelDialog, NovelUpdates), which names every chapter.
export function listPlan(listing, off, on) {
  const items = listing?.units || [];
  const n = (is) => items.filter((u) => u.is === is).length;
  return rowPlan({ new: items.filter(offered).length, waiting: n("waiting"), unfinished: listing?.unfinished, busy: listing?.busy, items }, off, on);
}

// What a whole list says of the chapters a download leaves alone, then, when nothing is
// offered, what that means: {facts: [text], none: text | null}. `none` never claims that
// the book is complete while one chapter is locked, empty or crossed out.
export function listNotes(listing) {
  const units = listing?.units || [];
  const n = (test) => units.filter(test).length;
  const num = (x) => x.toLocaleString("en-US");
  const crossed = n((u) => u.ignored && crossable(u));
  const locked = n((u) => u.is === "locked" && !u.met);
  const met = n((u) => u.is === "locked" && u.met);
  const empty = n((u) => u.is === "empty");
  const facts = [];
  if (locked) facts.push(`${num(locked)} locked on the site`);
  if (met) facts.push(`${num(met)} looked locked when last read`);
  if (empty) facts.push(`${num(empty)} without text on the site`);
  if (crossed) facts.push(`${num(crossed)} crossed out`);
  let none = null;
  if (!units.some(offered)) {
    if (!facts.length) none = units.some((u) => u.is === "waiting") ? "Nothing new on the site" : "Everything the site offers is in your book";
    else none = units.some((u) => u.is === "held" || u.is === "waiting") ? "Nothing else can be downloaded now" : "Nothing can be downloaded now";
  }
  return { facts, none };
}

// One check row's novel block in words: what can be done, then what cannot.
export function novelFacts(n) {
  if (!n) return [];
  const out = [];
  if (n.new) out.push(count(n.new, n.form, "new"));
  if (n.opened) out.push(`${n.opened} no longer locked`);
  const grown = n.grown || 0;
  if (n.recheck > grown) out.push(`${n.recheck - grown} to replace with the site's text`);
  if (grown) out.push(`${grown} with more text on the site`);
  if (n.waiting) out.push(`${n.waiting} waiting to go into the book`);
  if (!n.waiting && n.unfinished) out.push("a book is not finished");
  if (n.locked) out.push(`${n.locked} locked`);
  if (n.ignored) out.push(`${n.ignored} crossed out`);
  return out;
}

// What a finished run left undone, for its card (progress.novel, aio_core/progress.py).
// [] when everything asked for is in the books. Without a noun: the numbers do not say
// whether they count chapters or volumes.
export function runNotes(progress) {
  const n = progress?.novel;
  const out = [];
  if (!n) return out;
  const num = (x) => x.toLocaleString("en-US");
  const are = (x) => (x === 1 ? "is" : "are");
  if (n.missed) out.push(`${num(n.saved)} saved, ${num(n.missed)} could not be downloaded. Start it again to retry.`);
  if (n.locked) {
    out.push(n.saved || n.missed
      ? `${n.missed ? "" : `${num(n.saved)} saved. `}${num(n.locked)} more ${are(n.locked)} locked on the site.`
      : `Nothing was downloaded: ${num(n.locked)} ${are(n.locked)} locked on the site.`);
  }
  if (n.empty) out.push(`${num(n.empty)} ${n.empty === 1 ? "has" : "have"} no text on the site.`);
  if (n.asks) out.push(`${num(n.asks)} longer ${n.asks === 1 ? "version waits" : "versions wait"} for your decision. Yours ${n.asks === 1 ? "stays" : "stay"} until then.`);
  if (n.unasked) out.push(`${num(n.unasked)} behind them ${n.unasked === 1 ? "was" : "were"} not asked for. Start it again to go on.`);
  if (n.vanished) out.push(`${n.vanished} chosen ${n.vanished === 1 ? "chapter is" : "chapters are"} no longer listed on the site.`);
  return out;
}

// ── Search results ──

// The results as rows, {main, loose: [{title, light, hits}]}, all in the order given:
// novels/search.py _arrange has sorted them and numbered the rows (`story`). A hit without
// a number (a pasted link, an older result) is a row of its own. loose: no title in the row
// fits what was asked. light: the site lists volumes and the title does not say otherwise.
export function novelRows(hits) {
  const rows = [];
  for (const h of hits || []) {
    const last = rows[rows.length - 1];
    if (last && h.story != null && last.story === h.story) last.hits.push(h);
    else rows.push({ story: h.story ?? null, title: h.title, hits: [h] });
  }
  for (const r of rows) r.light = r.hits.some((h) => isVolumes(h.form)) && !/\b(?:wn|web\s*novel)\b/i.test(r.title);
  const loose = (r) => r.hits.every((h) => h.fit === 0);
  return { main: rows.filter((r) => !loose(r)), loose: rows.filter(loose) };
}

// "3 sources"; a site can have two entries of one story (a human and a machine translation).
export function sourcesText(hits) {
  const sites = new Set(hits.map((h) => h.site)).size;
  const of = `${sites} source${sites === 1 ? "" : "s"}`;
  return sites === hits.length ? of : `${hits.length} entries from ${of}`;
}

// What speaks for and against one result. A pasted link comes without either list.
export function hitNotes(hit) {
  const lacks = hit.lacks?.length ? hit.lacks : hit.locked > 0 ? [`${hit.locked.toLocaleString("en-US")} locked`] : [];
  return { why: hit.why || [], lacks };
}

// From this share of missing words on, the text probe is a warning.
export const PROBE_WARN = 0.02;

// The text probe of one result (novels/search.py Hit.probe) in words, or null when it
// saw nothing: {text, tone: "warning" | "muted" | "good", title}. Every verdict says that
// only samples were read.
export function probeNote(probe) {
  if (!probe) return null;
  if (!probe.checkable) {
    return {
      text: "Sampled text: not checkable",
      tone: "muted",
      title: "Sampled chapters are checked for missing words. This site does not say how many words a chapter should have.",
    };
  }
  if (!probe.sampled || probe.missing == null) return null;  // not reached in time
  const n = probe.sampled;
  const read = `${n} sampled chapter${n === 1 ? "" : "s"}`;
  if (probe.missing <= 0) {
    return {
      text: `${read} complete`,
      tone: "good",
      title: `${n === 1 ? "It has" : "They have"} as many words as the site says. The other chapters were not read.`,
    };
  }
  const share = probe.missing * 100;
  const pct = share >= 10 ? Math.round(share) : Math.round(share * 10) / 10;
  return {
    text: `${pct}% of a sampled chapter is missing`,
    tone: probe.missing >= PROBE_WARN ? "warning" : "muted",
    title: `The worst of ${read}: the site says it has more words than arrived. The other chapters were not read.`,
  };
}
