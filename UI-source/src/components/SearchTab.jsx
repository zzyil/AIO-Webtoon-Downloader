// ============================================================
// SEARCH TAB
//
// Cross-site search over the seeded handler set. Wraps:
//   - search bar + "go" button
//   - inline filters (multi-source, seeded-only, language)
//   - advanced collapsible (timeout, parallelism, min-match)
//   - live stderr feed during search
//   - results: candidate list, each with source cards
//   - chapter coverage map (multi-source only)
//   - novels: their own rows above the comics (payload `novels`,
//     novels/NovelResults.jsx), each card opening novels/NovelDialog.jsx. What is searched is the Comics | Novels | Both
//     switch (searchOpts.searchKind; aio_core/search.py --search-kind)
//
// Result cards push downloads into the existing queue via the
// onStartDownload callback as a "search" queue recipe
// (lib/queueRecipe.js), so a waiting item picks up Settings saved
// before it starts. The Queue tab handles them like any other item.
// ============================================================

import React, { useState, useMemo, useEffect, useRef } from "react";
import {
  Button, Input, Label, Switch, Slider, Select, SectionHeader, Collapsible, Badge,
  Checkbox, SegmentedControl,
} from "@/components/ui/primitives";
import {
  Search,
  X,
  Loader2,
  Sparkles,
  Play,
  RotateCw,
  Trash2,
  Download,
  SlidersHorizontal,
  Gauge,
  AlertTriangle,
  ArrowRight,
  Info,
} from "lucide-react";
import { cn } from "@/lib/utils";
import { LANGUAGES } from "@/lib/constants";
import { searchDialogInitial } from "@/lib/downloadArgs";
import { applyEdits } from "@/lib/downloadForm";
import { useSiteCapabilities, volumesSupportedForUrl } from "@/lib/siteCapabilities";
import { novelLink } from "@/lib/novel";
import ItemKindSwitch from "./ItemKindSwitch";
import NovelDialog from "./novels/NovelDialog";
import NovelResults from "./novels/NovelResults";
import SearchSourceCard from "./SearchSourceCard";
import { isLocalFileUrl } from "@/lib/fileUrl";
import SearchChapterMap from "./SearchChapterMap";
import FindBanner from "./sync/FindBanner";
import { useBackHandler } from "@/hooks/useBackHandler";

// Detect HTTP/S URLs in the search query — when matched, we cross-reference
// against the resumable list (tmp_* folders) so the user can pick up a
// partial download from where they left off without running a full search.
// Matches anything starting with http(s)://, no further validation; the CLI
// will give a clear error if the URL doesn't resolve to a known handler.
const URL_RE = /^https?:\/\//i;

// Normalize URLs for matching: strip trailing slash, lowercase scheme+host,
// drop query string + fragment. Helps when the user pastes a URL with
// slightly different formatting than what was saved in run_meta.json
// (trailing slash being the most common drift). `whole` keeps both: on some
// novel sites they alone name the series (novelarchive.st/novel?id=…).
function normalizeUrl(u, whole) {
  if (!u) return "";
  try {
    const p = new URL(u);
    return `${p.protocol}//${p.host.toLowerCase()}${p.pathname.replace(/\/+$/, "")}${whole ? p.search + p.hash : ""}`;
  } catch {
    return u.replace(/\/+$/, "").toLowerCase();
  }
}

// LANGUAGES moved to @/lib/constants (shared with DownloadTab + SettingsTab).

// Defaults match aio-dl.py argparse defaults.
//
// `collapseSplits` lived here historically (Phase 3) but moved to top-level
// settings.collapseSplits in 2026-05-08 because the same toggle now affects
// download behavior, not just search-display diagnostics. SearchTab's inline
// toggle below reads/writes settings.collapseSplits directly via
// onSaveSettings, and the core merges it under the tab's opts (aio_core/search.py tab_options).
const DEFAULT_OPTS = {
  searchKind: "comics",     // "comics" | "novels" | "both"; remembered (user decision 2026-12-18)
  searchLanguage: "en",
  seededOnly: true,         // user-facing default ON: faster, cleaner results
  multiSource: false,       // user opts in for the chapter-fallback feature
  multiSourceQualityMin: 0.65,
  searchTimeout: 20,
  searchMinMatch: 0.55,
  searchParallelism: 6,
};

const SEARCH_KINDS = [
  { value: "comics", label: "Comics" },
  { value: "novels", label: "Novels" },
  { value: "both", label: "Both" },
];

const DOWNLOAD_FORMATS = [
  { value: "pdf", label: "PDF" },
  { value: "epub", label: "EPUB" },
  { value: "cbz", label: "CBZ" },
  { value: "none", label: "None" },
];

// ── Slow/down-site recommendation (2026-07-13) ──
// A tracked site is recommended for disabling once it has ≥2 strikes (a merely
// slow site, seen slow in 2+ searches) OR was down/unreachable in the last run
// (down = +2 strikes in one go — see aio_core/search.py fold_site_health). Mirror
// of the ProbeFailureCache threshold: don't nag on a one-off blip.
const RECOMMEND_STRIKE_THRESHOLD = 2;
// Empty-roster guard: block "Disable & re-search" if it would leave fewer than
// this many searchable sites, so a user can't accidentally disable everything.
const MIN_REMAINING_ROSTER = 3;
// Visual full-scale for the per-row latency bar (NOT correctness — just where
// the bar reads as "maxed"). Tuned to the Python soft deadlines so a fan-out
// near the 60 s barrier fills the bar. Cross-file: search_orchestrator.py
// _FANOUT_DEADLINE_S (60) and BaseSiteHandler.PROBE_SOURCE_BUDGET_S (120).
const FANOUT_BUDGET_S = 60;
const PROBE_BUDGET_S = 120;

// Map one rolling-health entry to its callout row presentation: a status label,
// a human latency/reason detail, and the latency-bar fill %. A `down` site maxes
// the bar in red (worse than any slow site); a `slow` site fills proportionally
// to whichever phase dragged. Kept module-level (pure) so it's not rebuilt per render.
//
// Reason vocabulary since the 2026-07-13 reachability refinement (Python side:
// search_orchestrator.py _refine_with_reachability): `unreachable` is the one
// true DOWN bucket (the emit-time liveness GET couldn't reach any host);
// `search_error` is a SLOW verdict — the host is reachable but its search
// endpoint flaked this run (mangakatana's class: fine for downloads), so it
// only crosses the recommend bar after 2 such runs, never instantly.
function healthRowView(h) {
  const down = h.lastStatus === "down";
  const reason = h.lastReason;
  if (down) {
    let detail;
    if (reason === "unreachable") detail = "unreachable";
    else if (reason === "blocked") detail = "blocked · repeated failures";
    else if (reason === "probe_stuck") detail = "probe hung";
    else if (reason === "late_fanout") detail = "timed out";
    else detail = h.lastFanoutS != null ? `error · ${h.lastFanoutS.toFixed(1)}s` : "unreachable";
    return { down, statusLabel: "down", detail, barPct: 100 };
  }
  let detail, barPct;
  if (reason === "search_error") {
    // Reachable host, its search endpoint flaked — not slow, not dead. Show the
    // fail latency (how long it churned before erroring) and size the bar by it.
    const s = h.lastFanoutS != null ? h.lastFanoutS : 0;
    detail = h.lastFanoutS != null ? `search error · ${s.toFixed(1)}s` : "search error";
    barPct = Math.min(100, Math.max(8, (s / FANOUT_BUDGET_S) * 100));
  } else if (reason === "slow_probe" && h.lastProbeS != null) {
    detail = `probe ${h.lastProbeS.toFixed(1)}s`;
    barPct = Math.min(100, Math.max(8, (h.lastProbeS / PROBE_BUDGET_S) * 100));
  } else {
    const s = h.lastFanoutS != null ? h.lastFanoutS : 0;
    detail = `fan-out ${s.toFixed(1)}s`;
    barPct = Math.min(100, Math.max(8, (s / FANOUT_BUDGET_S) * 100));
  }
  return { down, statusLabel: "slow", detail, barPct };
}

export default function SearchTab({
  searchState,
  searchLogs,
  runSearch,
  cancelSearch,
  clearSearchLogs,
  onStartDownload,
  settings,
  onSaveSettings,
  resumable = [],
  onResumeDownload,
  searchSiteHealth = {},
  onManageSources,
  // Device Sync single find (UI pass U4-6): App's request {token, query,
  // folder, targetName, searched, error} or null. The tab runs the search
  // itself (with its own options) once per token, then reports it with
  // onFindSearched(token) so a remount doesn't search again; the banner's
  // ✕ calls onDismissFind. App links any download started meanwhile.
  findFor = null,
  onFindSearched,
  onDismissFind,
}) {
  const [query, setQuery] = useState(() => (findFor ? findFor.query : searchState?.query || ""));
  // The session lives in the core (aio_core/search.py): after a reload or a
  // tab switch the last search's results come back, so its query fills an
  // empty box once it is known.
  useEffect(() => {
    if (searchState?.query) setQuery((q) => q || searchState.query);
  }, [searchState?.query]);
  const [downloadDialog, setDownloadDialog] = useState(null);
  const [novelHit, setNovelHit] = useState(null); // the novel result whose dialog is open
  // Session-only "don't recommend these again" set for the SlowSitesCallout.
  // Persists nothing — a chronically-bad site re-surfaces next session, which
  // is the intended nudge. Cleared implicitly on app restart (fresh state).
  const [dismissedSites, setDismissedSites] = useState(() => new Set());
  // Lazy-initialize from persisted settings.searchOpts (saved by previous
  // sessions). Falls back to DEFAULT_OPTS for first run + any partial state.
  // Spread merge means we pick up new fields gracefully if DEFAULT_OPTS is
  // extended later without breaking older saved state.
  const [opts, setOpts] = useState(() => ({
    ...DEFAULT_OPTS,
    ...(settings?.searchOpts || {}),
  }));
  const inputRef = useRef(null);
  const logFeedRef = useRef(null);

  // When the parent's settings prop loads asynchronously from disk, sync
  // the form state once so user toggles persisted from the previous session
  // appear correctly. Only runs when settings.searchOpts changes (which is
  // typically once on app startup, after the settings load).
  useEffect(() => {
    if (settings?.searchOpts) {
      setOpts((prev) => ({ ...DEFAULT_OPTS, ...prev, ...settings.searchOpts }));
    }
  }, [settings?.searchOpts]);

  // Wrap setOpts to also persist. Settings.json writes go through the app
  // core and a temp+rename on disk — cheap individually, but rapid changes
  // (text inputs in advanced options, slider drags) used to hit one write
  // per character. Debounce so the user-perceived behavior is unchanged
  // (state updates immediately) while disk I/O coalesces to a single
  // write per ~350ms idle window. Switches and sliders trigger persist
  // through the same path; their input rate is naturally bounded so the
  // debounce doesn't materially delay them.
  //
  // pendingOptsRef holds the most recent opts pending a write so the
  // unmount cleanup can flush it synchronously — without this, a tab
  // switch mid-typing would drop the user's last few characters from
  // settings.json (debounced timer cleared but never fired).
  const persistTimerRef = useRef(null);
  const pendingOptsRef = useRef(null);
  const set = (key, value) =>
    setOpts((prev) => {
      const next = { ...prev, [key]: value };
      pendingOptsRef.current = next;
      if (persistTimerRef.current) clearTimeout(persistTimerRef.current);
      persistTimerRef.current = setTimeout(() => {
        onSaveSettings?.({ searchOpts: next });
        persistTimerRef.current = null;
        pendingOptsRef.current = null;
      }, 350);
      return next;
    });

  // Flush pending opts on unmount so a tab switch mid-typing doesn't
  // drop the user's last few characters from settings.json.
  useEffect(() => {
    return () => {
      if (persistTimerRef.current) {
        clearTimeout(persistTimerRef.current);
        persistTimerRef.current = null;
        if (pendingOptsRef.current) {
          onSaveSettings?.({ searchOpts: pendingOptsRef.current });
          pendingOptsRef.current = null;
        }
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  // A Device Sync find links a comic folder, so it never searches novels.
  const kind = findFor ? "comics" : opts.searchKind;
  const isRunning = searchState?.status === "running";
  const hasResults = searchState?.status === "done" && searchState.results;

  // Single find: prefill once per request, and run the find's own search
  // once nothing else is running. A search already running is left to
  // finish (it may be the user's), and the request stays un-searched until
  // its own search starts: App links a download to the device folder only
  // after that (review R13), so results of the OTHER search can't be linked.
  // Two refs on purpose: `prefilled` fires as soon as the request arrives,
  // `ranFor` only when its search starts (possibly a later run, after the
  // running search ends). `ranFor` is what stops React StrictMode's second
  // effect run, whose closure still sees the request un-searched, from
  // starting the same search twice.
  const findToken = findFor && !findFor.searched ? findFor.token : null;
  const prefilled = useRef(null);
  const ranFor = useRef(null);
  useEffect(() => {
    if (findToken == null) return;
    if (prefilled.current !== findToken) {
      prefilled.current = findToken;
      setQuery(findFor.query);
    }
    if (isRunning || ranFor.current === findToken) return;
    ranFor.current = findToken;
    runSearch(findFor.query, { ...opts, searchKind: "comics" });
    onFindSearched?.(findToken);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [findToken, isRunning]);

  // Auto-focus on mount so users can type immediately when they switch tabs.
  useEffect(() => {
    inputRef.current?.focus();
  }, []);

  // Auto-scroll the live log feed during search to keep the latest line
  // visible. Only scrolls while running — once results land, the log
  // moves out of focus and we don't fight the user.
  useEffect(() => {
    if (isRunning && logFeedRef.current) {
      logFeedRef.current.scrollTop = logFeedRef.current.scrollHeight;
    }
  }, [searchLogs.length, isRunning]);

  const handleSubmit = (e) => {
    e?.preventDefault();
    const q = query.trim();
    if (!q || isRunning) return;
    runSearch(q, { ...opts, searchKind: kind });
  };

  const handleClear = () => {
    setQuery("");
    inputRef.current?.focus();
  };

  const openDownloadDialog = (url, args = {}, context = {}) => {
    setDownloadDialog({
      url,
      args,
      source: context.source,
      candidate: context.candidate,
    });
  };

  const closeDownloadDialog = () => setDownloadDialog(null);

  // Queues a "search" recipe (lib/queueRecipe.js): the result's own args plus
  // the dialog's edits. The args are built when the download starts, by
  // aio_core/recipe.py (confirm_search_args) over the settings at that moment.
  const confirmSearchDownload = (dialogEdits) => {
    if (!downloadDialog) return;
    const recipe = {
      kind: "search",
      input: {
        searchArgs: downloadDialog.args || {},
        dialogEdits: dialogEdits || {},
        extraArgs: {},
      },
    };
    onStartDownload?.(downloadDialog.url, { recipe });
    setDownloadDialog(null);
  };

  // Resume detection: if the user's query is a URL, check whether the
  // local tmp_<hid>/ folder cache has a partial download for that URL.
  // Surfaces a banner above the results (or instead of running search)
  // so the user can pick up where they left off — answers user feedback
  // 2026-05-07 "passed a link from MF into search, didn't pick up from
  // where it left off". Matches by normalized URL (strip trailing slash,
  // lowercase host) so tiny formatting drift doesn't miss the cache.
  const sites = useSiteCapabilities();
  const matchedResumable = useMemo(() => {
    const q = (query || "").trim();
    if (!q || !URL_RE.test(q) || !Array.isArray(resumable) || resumable.length === 0) {
      return null;
    }
    const whole = ["only", "path"].includes(novelLink(q, sites));  // never for a comic
    const target = normalizeUrl(q, whole);
    return (
      resumable.find((r) => r.url && normalizeUrl(r.url, whole) === target) || null
    );
  }, [query, resumable, sites]);

  // For each source in each candidate, pre-compute whether THIS site has
  // any official-tagged chapters in the winner_chapter_map. Done once
  // per result render so the source card just receives a string|null.
  // Without this lookup, every card would walk the full chapter map
  // (O(chapters * sources) per render) — way too much work for 1200ch
  // series like One Piece.
  const officialBySite = useMemo(() => {
    const map = {};
    const cm = searchState?.results?.winner_chapter_map;
    if (!cm?.chapters) return map;
    for (const entry of cm.chapters) {
      for (const s of entry.sources || []) {
        if (s.is_official && !map[s.site]) {
          map[s.site] = s.publisher || s.group_name || "Official";
        }
      }
    }
    return map;
  }, [searchState?.results]);

  // Set of currently-disabled handler names (durable setting). A disabled site
  // is already excluded from the fan-out, so it must never be re-recommended.
  const disabledSet = useMemo(
    () => new Set((Array.isArray(settings?.disabledSites) ? settings.disabledSites : [])
      .map((s) => String(s).toLowerCase())),
    [settings?.disabledSites],
  );

  // The recommendation set for the callout: tracked sites that crossed the
  // strike threshold (or went down last run), minus anything already disabled
  // or dismissed this session. Sorted down-first, then by strikes, then by the
  // worst measured latency — the most-worth-disabling site leads.
  const recommendedSites = useMemo(() => {
    const out = [];
    for (const [site, h] of Object.entries(searchSiteHealth || {})) {
      if (!h) continue;
      const recommend = (h.strikes || 0) >= RECOMMEND_STRIKE_THRESHOLD || h.lastStatus === "down";
      if (!recommend) continue;
      if (disabledSet.has(site.toLowerCase())) continue;
      if (dismissedSites.has(site)) continue;
      out.push({ site, ...h });
    }
    out.sort((a, b) => {
      const dr = (a.lastStatus === "down" ? 0 : 1) - (b.lastStatus === "down" ? 0 : 1);
      if (dr) return dr;
      if ((b.strikes || 0) !== (a.strikes || 0)) return (b.strikes || 0) - (a.strikes || 0);
      const la = a.lastFanoutS ?? a.lastProbeS ?? 0;
      const lb = b.lastFanoutS ?? b.lastProbeS ?? 0;
      return lb - la;
    });
    return out;
  }, [searchSiteHealth, disabledSet, dismissedSites]);

  // Add the chosen sites to the durable disabled list, then re-run the SAME
  // search — now faster, since the fan-out skips them. The merged list is
  // passed explicitly in opts (not just saved) so the re-search doesn't race
  // the async settings write (see hooks/useSearch.js runSearch's disabledSites note).
  const handleDisableAndReSearch = (siteNames) => {
    if (!siteNames?.length) return;
    const cur = Array.isArray(settings?.disabledSites) ? settings.disabledSites : [];
    const merged = Array.from(new Set([...cur, ...siteNames]));
    onSaveSettings?.({ disabledSites: merged });
    const q = (searchState?.query || query || "").trim();
    if (q) runSearch(q, { ...opts, searchKind: kind, disabledSites: merged });
  };

  // Dismiss = stop recommending the CURRENTLY-listed sites this session. A
  // different site going bad later still surfaces a fresh callout.
  const handleDismissCallout = () => {
    setDismissedSites((prev) => {
      const next = new Set(prev);
      for (const s of recommendedSites) next.add(s.site);
      return next;
    });
  };

  return (
    <div className="flex flex-col h-full">
      {/* Scrollable content area */}
      <div className="flex-1 min-h-0 overflow-y-auto px-5 py-4 space-y-4">
        <FindBanner findFor={findFor} onDismiss={onDismissFind} />
        {/* ── Search bar ── */}
        <form onSubmit={handleSubmit}>
          <div className="flex items-start justify-between gap-3">
          <Label htmlFor="search-query" className="text-sm font-semibold">
            {/* Hand-kept: the curated count = keys of sites/quality_seed.json that
                are also registered handlers (a listed key with no handler isn't
                searched, so it doesn't count). Update when that file changes. */}
            {kind === "novels"
              ? "Find a light novel or web novel"
              : `Find a ${kind === "both" ? "comic or novel" : "manga"} across ${opts.seededOnly ? "29" : "280+"} sites`}
          </Label>
          {!findFor && (
            <SegmentedControl
              aria-label="What to search for"
              options={SEARCH_KINDS}
              value={kind}
              onChange={(v) => set("searchKind", v)}
              disabled={isRunning}
              className="shrink-0"
            />
          )}
          </div>
          <p className="text-xs text-muted-foreground mt-0.5 mb-2">
            {kind === "novels"
              ? "Searches the sites that have novels. Among the sources of one novel, AI translations come last."
              : "Cross-site search ranks results by title match, measured chapter quality, and DMCA detection."}
          </p>
          <div className="relative flex gap-2">
            <div className="relative flex-1">
              <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-muted-foreground pointer-events-none" />
              <Input
                ref={inputRef}
                id="search-query"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Escape") handleClear();
                }}
                placeholder='e.g. "Frieren", "Witch Hat Atelier", "One Piece"'
                disabled={isRunning}
                className="pl-9 pr-9 h-10 text-sm"
              />
              {query && !isRunning && (
                <button
                  type="button"
                  onClick={handleClear}
                  aria-label="Clear search"
                  className="touch-hit absolute right-2 top-1/2 -translate-y-1/2 p-1 text-muted-foreground hover:text-foreground rounded transition-colors"
                >
                  <X className="w-3.5 h-3.5" />
                </button>
              )}
            </div>
            {isRunning ? (
              <Button
                type="button"
                variant="destructive"
                onClick={cancelSearch}
                className="h-10 px-5 gap-1.5"
              >
                <X className="w-4 h-4" />
                Cancel
              </Button>
            ) : (
              <Button
                type="submit"
                disabled={!query.trim()}
                className="h-10 px-5 gap-1.5"
              >
                <Search className="w-4 h-4" />
                Search
              </Button>
            )}
          </div>
        </form>

        {/* ── Resume banner — only when query is a URL with cached progress ── */}
        {matchedResumable && (
          <div className="flex items-center justify-between gap-4 rounded-lg border border-primary/40 bg-primary/5 px-4 py-3 animate-slide-up">
            <div className="flex items-start gap-3 min-w-0">
              <RotateCw className="w-4 h-4 mt-0.5 text-primary shrink-0" />
              <div className="min-w-0 flex-1">
                <div className="text-sm font-semibold truncate">
                  Resume partial download
                </div>
                <p className="text-xs text-muted-foreground mt-0.5 truncate">
                  {matchedResumable.title || matchedResumable.hid} —{" "}
                  <span className="font-mono tabular-nums">
                    {matchedResumable.cachedChapters}
                  </span>{" "}
                  {matchedResumable.cachedChapters === 1 ? "chapter" : "chapters"}{" "}
                  already cached. Skip the search and pick up where you left off.
                </p>
              </div>
            </div>
            <Button
              size="sm"
              variant="default"
              className="gap-1.5 shrink-0"
              onClick={() => {
                // Pass format + epubLayout from the matched resumable so the
                // resumed run uses the original output format. Without these,
                // useDownloader.resumeDownload would forward `format: undefined`
                // and the core's resume (aio_core/argv.py build_resume_argv →
                // resume_format) would have to re-read the tmp folder's meta
                // files, ending at PDF when they lack it (run_params.json
                // deliberately omits format — see aio-dl.py:get_behavior_params).
                // matchedResumable populates `.format` from run_meta.json which
                // DOES carry the original --format value.
                onResumeDownload?.({
                  url: matchedResumable.url,
                  tmpDir: matchedResumable.tmpDir,
                  format: matchedResumable.format,
                  epubLayout: matchedResumable.epubLayout || undefined,
                  // Name + cached count for the queued resume card.
                  title: matchedResumable.title || matchedResumable.params?.title,
                  cachedChapters: matchedResumable.cachedChapters,
                });
              }}
            >
              <Play className="w-3.5 h-3.5" />
              Resume
            </Button>
          </div>
        )}

        {/* ── Inline filters ── (about comic sites only, like the block below) */}
        {kind !== "novels" && (
        <div className="grid grid-cols-2 gap-3 rounded-lg border bg-card/50 p-3">
          <div className="flex items-center justify-between gap-3">
            <Label htmlFor="opt-language" className="text-xs font-medium">
              Language
            </Label>
            <Select
              id="opt-language"
              value={opts.searchLanguage}
              onChange={(e) => set("searchLanguage", e.target.value)}
              disabled={isRunning}
              className="w-32 h-8 text-xs"
            >
              {LANGUAGES.map((l) => (
                <option key={l.value} value={l.value}>{l.label}</option>
              ))}
            </Select>
          </div>

          <div className="flex items-center justify-between gap-3">
            <div>
              <Label htmlFor="opt-seeded" className="text-xs font-medium block">
                Curated sites only
              </Label>
              <p className="text-[10px] text-muted-foreground mt-0.5">
                ~3× faster, skips long-tail aggregators
              </p>
            </div>
            <Switch
              id="opt-seeded"
              checked={opts.seededOnly}
              onCheckedChange={(v) => set("seededOnly", v)}
              disabled={isRunning}
            />
          </div>

          <div className="flex items-center justify-between gap-3">
            <div>
              <Label htmlFor="opt-multi" className="text-xs font-medium block">
                Multi-source
              </Label>
              <p className="text-[10px] text-muted-foreground mt-0.5">
                Per-chapter fallback when primary fails
              </p>
            </div>
            <Switch
              id="opt-multi"
              checked={opts.multiSource}
              onCheckedChange={(v) => set("multiSource", v)}
              disabled={isRunning}
            />
          </div>

          {/* Collapse split chapters — global setting (settings.collapseSplits),
              moved out of opts in 2026-05-08 because it now affects download
              behavior too. Settings → Search mirrors this same toggle
              (SettingsTab renderSearch); the global state stays in sync
              regardless of which surface the user changes it from. Always visible (not
              gated on multi-source) since downloads are affected too.
              2026-05-27: flipped to OPT-IN — checked = strictly true.
              `=== true` (not `!== false`) so undefined/null defaults to OFF;
              old users who set it true stay opted in. */}
          <div className="flex items-center justify-between gap-3">
            <div>
              <Label htmlFor="opt-collapse-splits" className="text-xs font-medium block">
                Collapse split chapters
              </Label>
              <p className="text-[10px] text-muted-foreground mt-0.5">
                Merge X.1/X.2/X.3 splits and drop source-only .1/.2/.3/.4
                fragment uploads (multi-source only). Chapters below 1 are
                never touched. Default off — opt in if
                aggregators inflate your chapter counts.
              </p>
            </div>
            <Switch
              id="opt-collapse-splits"
              checked={settings?.collapseSplits === true}
              onCheckedChange={(v) => onSaveSettings?.({ collapseSplits: v })}
              disabled={isRunning}
            />
          </div>

          {/* Quality-min slider — only meaningful when multi-source is on,
              since it gates which sources qualify as per-chapter fallbacks. */}
          {opts.multiSource && (
            <div className="col-span-2 animate-slide-up">
              <div className="flex items-center justify-between gap-3 mb-1.5">
                <Label htmlFor="opt-quality-min" className="text-xs font-medium">
                  Alternative quality floor
                </Label>
                <span className="font-mono text-xs tabular-nums text-muted-foreground">
                  {opts.multiSourceQualityMin.toFixed(2)}
                </span>
              </div>
              <Slider
                id="opt-quality-min"
                min={0.3}
                max={0.95}
                step={0.05}
                value={opts.multiSourceQualityMin}
                onValueChange={(v) => set("multiSourceQualityMin", v)}
                disabled={isRunning}
              />
              <p className="text-[10px] text-muted-foreground mt-1">
                Applies to unmeasured sources (their seed rating): below it they
                won't be used as fallbacks. Measured sources that served pages
                qualify at any rating. Default 0.65 keeps unknown-language Madara
                extras out.
              </p>
            </div>
          )}
        </div>

        )}

        {/* ── Advanced (collapsed) ── */}
        {kind !== "novels" && (
        <Collapsible title="Advanced search options">
          <div className="space-y-3 pt-2">
            <div className="flex items-center justify-between gap-3">
              <div>
                <Label htmlFor="opt-timeout" className="text-xs font-medium">
                  Per-site timeout
                </Label>
                <p className="text-[10px] text-muted-foreground">
                  Slow sites self-select out after this. Default 20s.
                </p>
              </div>
              <Input
                id="opt-timeout"
                type="number"
                min={5}
                max={60}
                step={1}
                value={opts.searchTimeout}
                onChange={(e) => set("searchTimeout", parseInt(e.target.value, 10) || 20)}
                disabled={isRunning}
                className="w-20 h-8 text-xs"
              />
            </div>
            <div className="flex items-center justify-between gap-3">
              <div>
                <Label htmlFor="opt-minmatch" className="text-xs font-medium">
                  Min title-match
                </Label>
                <p className="text-[10px] text-muted-foreground">
                  Drop hits below this similarity. Default 0.55.
                </p>
              </div>
              <Input
                id="opt-minmatch"
                type="number"
                min={0.3}
                max={1.0}
                step={0.05}
                value={opts.searchMinMatch}
                onChange={(e) => set("searchMinMatch", parseFloat(e.target.value) || 0.55)}
                disabled={isRunning}
                className="w-20 h-8 text-xs font-mono"
              />
            </div>
            <div className="flex items-center justify-between gap-3">
              <div>
                <Label htmlFor="opt-parallel" className="text-xs font-medium">
                  Parallel sites
                </Label>
                <p className="text-[10px] text-muted-foreground">
                  How many sites to query at once. Default 6.
                </p>
              </div>
              <Input
                id="opt-parallel"
                type="number"
                min={1}
                max={16}
                step={1}
                value={opts.searchParallelism}
                onChange={(e) => set("searchParallelism", parseInt(e.target.value, 10) || 6)}
                disabled={isRunning}
                className="w-20 h-8 text-xs"
              />
            </div>
          </div>
        </Collapsible>
        )}

        {/* ── Live progress feed during search ── */}
        {(isRunning || (searchLogs.length > 0 && !hasResults)) && (
          <div className="rounded-lg border bg-card/50 overflow-hidden animate-slide-up">
            <div className="flex items-center justify-between px-3 py-1.5 border-b bg-muted/30">
              <div className="flex items-center gap-2">
                {isRunning && <Loader2 className="w-3.5 h-3.5 animate-spin text-primary" />}
                <span className="text-xs font-medium">
                  {isRunning ? "Searching…" : "Search log"}
                </span>
              </div>
              <div className="flex items-center gap-2">
                <span className="text-[10px] text-muted-foreground tabular-nums">
                  {searchLogs.length} lines
                </span>
                {/* Clear log feed. Disabled while a search is running so
                    the user doesn't accidentally wipe progress mid-flight
                    — the runSearch effect clears these on its own when a
                    new query starts, so this button is for explicitly
                    discarding the prior search's tail. */}
                {!isRunning && searchLogs.length > 0 && clearSearchLogs && (
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={clearSearchLogs}
                    className="h-5 px-1.5 text-[10px] gap-1"
                    title="Clear search log"
                  >
                    <Trash2 className="w-3 h-3" />
                    Clear
                  </Button>
                )}
              </div>
            </div>
            <div
              ref={logFeedRef}
              className="font-mono text-[10px] leading-relaxed px-3 py-1.5 max-h-32 overflow-y-auto bg-background"
            >
              {searchLogs
                .filter((entry) =>
                  // Verbose toggle (settings.verboseAlways) hides dimmed verbose
                  // lines from the panel — same rule as LogPanel.jsx so the user
                  // gets a consistent experience across both log surfaces.
                  settings?.verboseAlways !== false || entry.level !== "verbose"
                )
                .map((entry, i) => (
                  <div
                    key={i}
                    className={cn(
                      "whitespace-pre-wrap break-all",
                      entry.level === "error" && "text-red-500",
                      entry.level === "warning" && "text-yellow-500",
                      entry.level === "success" && "text-green-500",
                      entry.level === "info" && "text-muted-foreground",
                    )}
                  >
                    {entry.line}
                  </div>
                ))}
            </div>
          </div>
        )}

        {/* ── Error state ── */}
        {searchState?.status === "error" && (
          <div className="rounded-lg border border-destructive/40 bg-destructive/5 px-4 py-3 animate-slide-up">
            <div className="text-sm font-medium text-destructive">Search failed</div>
            <p className="text-xs text-muted-foreground mt-0.5">{searchState.error}</p>
          </div>
        )}

        {/* ── Slow/down-site advisory — slides in above the results. Gated on
            having results so it never competes with the live search feed, and
            on a non-empty recommendation set (strikes ≥ threshold / down, minus
            disabled + dismissed). `key` remounts it — resetting the per-site
            checkboxes to all-checked — whenever the recommended set changes. */}
        {hasResults && recommendedSites.length > 0 && (
          <SlowSitesCallout
            key={recommendedSites.map((s) => s.site).join(",")}
            sites={recommendedSites}
            eligibleCount={searchState?.results?.eligible_count ?? null}
            onDisable={handleDisableAndReSearch}
            onDismiss={handleDismissCallout}
            onManageSources={onManageSources}
          />
        )}

        {/* ── Sites left out for a reason that is not the site's health ── */}
        {hasResults && <SkippedSitesNotice health={searchState.results.site_health} />}

        {/* ── Results ── */}
        {hasResults && (
          <SearchResults
            results={searchState.results}
            opts={searchState.opts}
            officialBySite={officialBySite}
            onQueue={openDownloadDialog}
            onNovel={setNovelHit}
          />
        )}
      </div>
      {novelHit && (
        <NovelDialog
          key={novelHit.url}
          url={novelHit.url}
          title={novelHit.title}
          settings={settings}
          onClose={() => setNovelHit(null)}
          onQueue={(url, recipe) => {
            onStartDownload?.(url, { recipe });
            setNovelHit(null);
          }}
          onStartNow={() => {
            // As the New tab would: it may be a comic after all (NovelDialog.jsx).
            onStartDownload?.(novelHit.url, { recipe: { kind: "newTab", input: { formEdits: {}, urlCount: 1 } } });
            setNovelHit(null);
          }}
        />
      )}
      {downloadDialog && (
        <SearchDownloadOptionsDialog
          pending={downloadDialog}
          settings={settings}
          onClose={closeDownloadDialog}
          onConfirm={confirmSearchDownload}
        />
      )}
    </div>
  );
}

// ────────────────────────────────────────────────────────────
// SKIPPED-SITES NOTICE
//
// One info line per reason a site was left out of this search: another AIO
// process had its browser (site_health status "busy" — today only mangafire;
// grep SiteBusyError in sites/base.py), or it showed a Cloudflare check
// ("needs_check", sites/cf_state.py). Deliberately NOT part of SlowSitesCallout:
// neither is the site's health, so no strike, no checkbox and no "disable" offer
// (aio_core/search.py NOTICE_STATUSES). Renders nothing when no site was left out.
// ────────────────────────────────────────────────────────────
function SkippedSitesNotice({ health }) {
  const named = (status) =>
    (Array.isArray(health) ? health : [])
      .filter((h) => h?.status === status)
      .map((h) => h.display_name || h.site);
  const busy = named("busy");
  const checks = named("needs_check");
  return (
    <>
      {busy.length > 0 && (
        <SkippedLine>
          Skipped {busy.join(", ")}: its browser was in use by another download or update check.
          Search again once that finishes to include it.
        </SkippedLine>
      )}
      {checks.length > 0 && (
        <SkippedLine title={checks.join(", ")}>
          Left out {shortList(checks)}: showing a Cloudflare check that this search did not get
          past. You can still try a download with a link from there.
        </SkippedLine>
      )}
    </>
  );
}

// One search can meet dozens of checks; the full list is in the line's tooltip and the log.
function shortList(names, max = 4) {
  return names.length <= max + 1
    ? names.join(", ")
    : `${names.slice(0, max).join(", ")} and ${names.length - max} more sites`;
}

function SkippedLine({ children, title }) {
  return (
    <div title={title} className="flex items-start gap-2 rounded-lg border border-info/25 bg-info/10 px-3 py-2 text-xs text-info-fg animate-slide-up">
      <Info className="w-3.5 h-3.5 mt-0.5 shrink-0" />
      <span>{children}</span>
    </div>
  );
}

// ────────────────────────────────────────────────────────────
// SLOW-SITES CALLOUT ("pop-up")
//
// Non-blocking inline advisory that slides in above the results when sites were
// slow or unreachable this search. Instrument-panel styling WITHIN the app's
// language: the amber "governed / heads-up" accent (same convention as
// SettingsTab's ManagedBanner), a 3px left accent bar (echoing the App rail +
// Settings nav active indicators), per-site checkboxes, a status pill, and the
// memorable detail — a diagnostic latency bar that turns raw seconds into an
// at-a-glance "this one's dragging" read (full red for down, proportional amber
// for slow). Recommend-only: nothing changes until the user acts.
//
// Props: sites (recommended health entries, pre-sorted), eligibleCount (the
// empty-roster guard denominator), onDisable(names[]), onDismiss(), onManageSources().
// SearchTab remounts this via `key` when the recommended set changes, so the
// per-site checkboxes always start all-checked for a fresh callout.
// ────────────────────────────────────────────────────────────
function SlowSitesCallout({ sites, eligibleCount, onDisable, onDismiss, onManageSources }) {
  const [checked, setChecked] = useState(() => new Set(sites.map((s) => s.site)));
  // Fill the latency bars from 0 → target on mount for a "gauge settling" read.
  const [mounted, setMounted] = useState(false);
  useEffect(() => {
    const t = setTimeout(() => setMounted(true), 30);
    return () => clearTimeout(t);
  }, []);

  const toggle = (site) =>
    setChecked((prev) => {
      const next = new Set(prev);
      if (next.has(site)) next.delete(site);
      else next.add(site);
      return next;
    });

  const checkedNames = sites.map((s) => s.site).filter((s) => checked.has(s));
  const downCount = sites.filter((s) => s.lastStatus === "down").length;

  // Empty-roster guard: disabling the checked sites must leave a workable set.
  // Skipped when eligibleCount is unknown (payload from an older spawn).
  const wouldRemain = eligibleCount != null ? eligibleCount - checkedNames.length : null;
  const rosterTooSmall = wouldRemain != null && wouldRemain < MIN_REMAINING_ROSTER;
  const canDisable = checkedNames.length > 0 && !rosterTooSmall;

  const headline =
    sites.length === 1
      ? "1 site is slowing your searches"
      : `${sites.length} sites are slowing your searches`;

  return (
    <div className="relative overflow-hidden rounded-lg border border-amber-500/30 bg-amber-500/[0.07] animate-slide-up">
      {/* 3px left accent bar — the one distinctive structural touch. */}
      <span aria-hidden="true" className="absolute left-0 top-0 bottom-0 w-[3px] bg-amber-500" />

      <div className="pl-4 pr-3 py-3">
        {/* Header */}
        <div className="flex items-start gap-2.5">
          <span className="mt-0.5 flex items-center justify-center w-7 h-7 rounded-md bg-amber-500/15 text-amber-600 dark:text-amber-400 shrink-0">
            <Gauge className="w-4 h-4" />
          </span>
          <div className="min-w-0 flex-1">
            <div className="text-sm font-semibold text-amber-800 dark:text-amber-200">
              {headline}
            </div>
            <p className="text-[11px] text-amber-700/80 dark:text-amber-300/70 mt-0.5 leading-snug">
              {downCount > 0
                ? "They were unreachable or dragged the probe. Disable them to search faster."
                : "They dragged the search probe. Disable them to search faster."}
            </p>
          </div>
          <button
            type="button"
            onClick={onDismiss}
            aria-label="Dismiss"
            className="touch-hit shrink-0 p-1 rounded text-amber-700/60 hover:text-amber-800 hover:bg-amber-500/10 dark:text-amber-300/50 dark:hover:text-amber-200 transition-colors"
          >
            <X className="w-3.5 h-3.5" />
          </button>
        </div>

        {/* Per-site rows — staggered reveal, matching the results stagger. */}
        <div className="mt-2.5 space-y-0.5">
          {sites.map((h, i) => {
            const view = healthRowView(h);
            const isChecked = checked.has(h.site);
            return (
              <div
                key={h.site}
                className="flex items-center gap-2.5 rounded-md px-1.5 py-1.5 hover:bg-amber-500/[0.06] transition-colors animate-slide-up"
                style={{ animationDelay: `${Math.min(i * 40, 240)}ms` }}
              >
                <Checkbox
                  checked={isChecked}
                  onCheckedChange={() => toggle(h.site)}
                  className={cn(
                    "border-amber-500/60",
                    isChecked && "bg-amber-500 border-amber-500 text-white",
                  )}
                />
                <div className="flex-1 min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="font-mono text-xs font-medium truncate">
                      {h.displayName || h.site}
                    </span>
                    <Badge
                      variant={view.down ? "destructive" : "warning"}
                      className="text-[9px] px-1.5 py-0 leading-tight shrink-0"
                    >
                      {view.statusLabel}
                    </Badge>
                    <span className="ml-auto shrink-0 font-mono text-[10px] tabular-nums text-muted-foreground">
                      {view.detail}
                    </span>
                  </div>
                  {/* Diagnostic latency bar. */}
                  <div className="mt-1 h-1 rounded-full bg-muted/60 overflow-hidden">
                    <div
                      className={cn(
                        "h-full rounded-full transition-all duration-500 ease-out",
                        view.down ? "bg-red-500" : "bg-amber-500",
                      )}
                      style={{ width: mounted ? `${view.barPct}%` : "0%" }}
                    />
                  </div>
                </div>
              </div>
            );
          })}
        </div>

        {/* Empty-roster warning */}
        {rosterTooSmall && (
          <div className="mt-2 flex items-center gap-1.5 text-[10px] text-amber-700 dark:text-amber-300">
            <AlertTriangle className="w-3 h-3 shrink-0" />
            <span>That would leave too few sites to search — uncheck a few.</span>
          </div>
        )}

        {/* Footer actions */}
        <div className="mt-3 flex items-center gap-2">
          <Button
            size="sm"
            onClick={() => onDisable?.(checkedNames)}
            disabled={!canDisable}
            className="gap-1.5 bg-amber-600 text-white hover:bg-amber-600/90"
          >
            <RotateCw className="w-3.5 h-3.5" />
            Disable &amp; re-search
          </Button>
          <Button size="sm" variant="ghost" onClick={onDismiss} className="text-muted-foreground">
            Dismiss
          </Button>
          {onManageSources && (
            <button
              type="button"
              onClick={onManageSources}
              className="ml-auto inline-flex items-center gap-1 text-[11px] text-muted-foreground hover:text-foreground transition-colors"
            >
              Manage in Settings
              <ArrowRight className="w-3 h-3" />
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

// "Download settings" before a search result is queued. Same sparse-edits
// model as the New tab (lib/downloadForm.js header): the dialog keeps only the
// fields the user changed, shows them over searchDialogInitial(settings), and
// hands back just those edits. The queued "search" recipe pins exactly those
// and follows Settings for every other field until the download starts
// (lib/queueRecipe.js). A Settings save while the dialog is open updates the
// unedited fields and leaves the edited ones alone.
//
// CHAPTERS | VOLUMES. When the clicked source's URL is on a site with native
// volumes (MangaFire; lib/siteCapabilities.js), the range field's label
// becomes an ItemKindSwitch (placement chosen by the user 2026-11-06: on the
// field it relabels). Only the clicked source counts, never another source of
// the same result. Volume mode greys out what aio-dl.py forces or ignores for
// volumes (grep "[Volumes] Forcing"): Group, Multi-source, and Keep chapters /
// No final file (shown ticked, since every volume is its own file).
// aio_core/recipe.py search_dialog_args turns it into the args.
function SearchDownloadOptionsDialog({ pending, settings, onClose, onConfirm }) {
  const initial = searchDialogInitial(settings, pending?.args?.multiSource);
  const [edits, setEdits] = useState({});
  const form = { ...initial, ...edits };

  // `volumeMode` is what the job will do: Komikku on means chapters, whatever
  // the switch says (same rule as DownloadTab.jsx volumeMode).
  const sites = useSiteCapabilities();
  const volumesOffered = volumesSupportedForUrl(pending?.url, sites);
  const volumeMode = volumesOffered && !!form.downloadVolumes && !form.komikku;

  // Mounted only while open; Escape / Android Back close it (lib/backStack.js).
  useBackHandler(true, onClose);

  // A value equal to what the dialog shows unedited drops the edit (it then
  // follows Settings again); the side-effect writes go through the same rule.
  const set = (key, value) => {
    setEdits((prev) =>
      applyEdits(
        prev,
        {
          [key]: value,
          ...(key === "format" && value === "none" ? { keepImages: true } : {}),
          ...(key === "keepChapters" && !value ? { noFinalFile: false } : {}),
        },
        initial
      )
    );
  };

  // Hands back the EDITS only; confirmSearchDownload wraps them in a recipe.
  // downloadVolumes rides only when volume mode is actually in effect, so a
  // switch left on Volumes before Komikku was turned on queues chapters.
  const submit = (event) => {
    event?.preventDefault();
    const { downloadVolumes: _dv, ...rest } = edits;
    onConfirm?.(volumeMode ? { ...rest, downloadVolumes: true } : rest);
  };

  const title =
    pending?.source?.title ||
    pending?.candidate?.canonical_title ||
    pending?.source?.site ||
    "Search result";

  return (
    // Sized off the viewport rather than a fixed max-w-lg so it grows with the
    // window: width tracks 60vw between 32rem and 64rem, height caps at 90vh
    // with only the body scrolling (header/footer stay put). The field grid
    // below goes 2→4 columns at lg so the extra width is used, not padded.
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-background/70 backdrop-blur-sm p-4">
      <form
        onSubmit={submit}
        className="flex w-full max-w-[clamp(32rem,60vw,64rem)] max-h-[90vh] flex-col rounded-lg border bg-card shadow-xl animate-slide-up"
      >
        <div className="flex shrink-0 items-center justify-between gap-3 border-b px-4 py-3">
          <div className="flex items-center gap-2 min-w-0">
            <SlidersHorizontal className="w-4 h-4 text-primary shrink-0" />
            <div className="min-w-0">
              <div className="text-sm font-semibold truncate">Download settings</div>
              <div className="text-[11px] text-muted-foreground truncate">
                {pending?.source?.site || "source"} · {title}
              </div>
            </div>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            onClick={onClose}
            className="h-8 w-8 shrink-0"
            title="Close"
          >
            <X className="w-4 h-4" />
          </Button>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto px-4 py-3 space-y-4">
          <div>
            <Label className="text-xs">Format</Label>
            <div className="grid grid-cols-4 gap-2 mt-1">
              {DOWNLOAD_FORMATS.map((format) => (
                <button
                  key={format.value}
                  type="button"
                  onClick={() => set("format", format.value)}
                  className={cn(
                    "h-8 rounded-md border text-xs font-semibold transition-colors",
                    form.format === format.value
                      ? "border-primary bg-primary/10 text-primary"
                      : "border-border hover:border-primary/40 hover:bg-accent/40"
                  )}
                >
                  {format.label}
                </button>
              ))}
            </div>

            {/* Same per-job Komikku toggle as DownloadTab.jsx (grep
                "Komikku-compatible output"); defaults to settings.defaults.komikku
                via searchDialogInitial. --komikku forces CBZ on the Python side,
                so the format buttons above are ignored while it's on. */}
            <div
              className={cn(
                "flex items-center justify-between gap-3 mt-2 rounded-md border p-3 transition-colors",
                form.komikku ? "border-primary/50 bg-primary/5" : "border-border bg-background"
              )}
            >
              <div className="flex-1">
                <Label htmlFor="search-komikku" className="text-xs cursor-pointer">
                  Komikku-compatible output
                </Label>
                <p className="text-[10px] text-muted-foreground mt-0.5 leading-snug">
                  {form.komikku ? (
                    <>
                      Overrides format → <span className="font-mono">CBZ</span>. Writes
                      per-chapter CBZs with their own{" "}
                      <span className="font-mono">ComicInfo.xml</span>, plus{" "}
                      <span className="font-mono">cover.jpg</span> +{" "}
                      <span className="font-mono">details.json</span> at the
                      series-folder root.
                    </>
                  ) : (
                    <>
                      Enable for Mihon/Tachiyomi/Komikku readers. Each chapter
                      becomes its own CBZ with per-chapter metadata, plus
                      series-level cover.jpg + details.json. Forces format=CBZ.
                    </>
                  )}
                </p>
              </div>
              <Switch
                id="search-komikku"
                checked={!!form.komikku}
                onCheckedChange={(value) => set("komikku", value)}
              />
            </div>
          </div>

          {form.format === "epub" && (
            <div className="grid grid-cols-2 gap-2 animate-slide-up">
              {[
                ["vertical", "Vertical"],
                ["page", "Page"],
              ].map(([value, label]) => (
                <button
                  key={value}
                  type="button"
                  onClick={() => set("epubLayout", value)}
                  className={cn(
                    "h-8 rounded-md border text-xs font-medium transition-colors",
                    form.epubLayout === value
                      ? "border-primary bg-primary/10 text-primary"
                      : "border-border hover:border-primary/40 hover:bg-accent/40"
                  )}
                >
                  {label}
                </button>
              ))}
            </div>
          )}

          <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
            <div>
              {volumesOffered ? (
                <ItemKindSwitch
                  compact
                  volumes={volumeMode}
                  disabled={!!form.komikku}
                  onChange={(v) => set("downloadVolumes", v)}
                />
              ) : (
                <Label htmlFor="search-download-chapters" className="text-xs">
                  Chapters
                </Label>
              )}
              <Input
                id="search-download-chapters"
                aria-label={volumeMode ? "Volume range" : "Chapter range"}
                value={form.chapters}
                onChange={(e) => set("chapters", e.target.value)}
                onFocus={(e) => {
                  if (e.target.value === "all") e.target.select();
                }}
                placeholder={volumeMode ? "all, 1-5, 8" : "all, 1-20, 44"}
                className="mt-1 h-8 text-xs font-mono"
              />
            </div>
            <div>
              <Label htmlFor="search-download-language" className="text-xs">
                Language
              </Label>
              <Select
                id="search-download-language"
                value={form.language}
                onChange={(e) => set("language", e.target.value)}
                className="mt-1 h-8 text-xs"
              >
                {LANGUAGES.map((language) => (
                  <option key={language.value} value={language.value}>
                    {language.label}
                  </option>
                ))}
              </Select>
            </div>
            <div className={cn(volumeMode && "opacity-40")}>
              <Label htmlFor="search-download-group" className="text-xs">
                Group
              </Label>
              <Input
                id="search-download-group"
                value={form.group}
                onChange={(e) => set("group", e.target.value)}
                placeholder="optional"
                disabled={volumeMode}
                className="mt-1 h-8 text-xs"
              />
            </div>
            <div>
              <div className="flex items-center justify-between mb-1">
                <Label htmlFor="search-download-quality" className="text-xs">
                  Quality
                </Label>
                <Badge variant="secondary" className="font-mono text-[10px]">
                  {form.quality}
                </Badge>
              </div>
              <Slider
                id="search-download-quality"
                value={form.quality}
                onValueChange={(value) => set("quality", value)}
                min={1}
                max={100}
              />
            </div>
          </div>

          <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
            <div className={cn("flex items-center gap-2", volumeMode && "opacity-40")}>
              <Checkbox
                id="search-keep-chapters"
                checked={volumeMode || form.keepChapters}
                onCheckedChange={(value) => set("keepChapters", value)}
                disabled={volumeMode}
              />
              <Label htmlFor="search-keep-chapters" className="text-xs cursor-pointer">
                Keep chapters
              </Label>
            </div>
            <div className="flex items-center gap-2">
              <Checkbox
                id="search-keep-images"
                checked={form.keepImages}
                onCheckedChange={(value) => set("keepImages", value)}
              />
              <Label htmlFor="search-keep-images" className="text-xs cursor-pointer">
                Keep images
              </Label>
            </div>
            <div className={cn("flex items-center gap-2", volumeMode && "opacity-40")}>
              <Checkbox
                id="search-no-final-file"
                checked={volumeMode || form.noFinalFile}
                onCheckedChange={(value) => set("noFinalFile", value)}
                disabled={volumeMode || !form.keepChapters}
              />
              <Label
                htmlFor="search-no-final-file"
                className={cn("text-xs cursor-pointer", !volumeMode && !form.keepChapters && "opacity-40")}
              >
                No final file
              </Label>
            </div>
            <div className={cn("flex items-center gap-2", volumeMode && "opacity-40")}>
              <Switch
                id="search-multi-source-download"
                checked={!volumeMode && form.multiSource}
                onCheckedChange={(value) => set("multiSource", value)}
                disabled={volumeMode}
              />
              <Label
                htmlFor="search-multi-source-download"
                className="text-xs cursor-pointer"
              >
                Multi-source
              </Label>
            </div>
          </div>

          {volumesOffered && (form.komikku || volumeMode) && (
            <p className="text-[11px] leading-snug text-muted-foreground animate-slide-up">
              {form.komikku ? (
                <span className="text-yellow-500 dark:text-yellow-400">
                  Volumes are unavailable with Komikku output, which is per chapter.
                  Turn Komikku off to download volumes.
                </span>
              ) : (
                <>
                  One file per volume (<span className="font-mono">Title Vol.01</span>) in
                  the series folder, next to any chapters. Group and multi-source
                  don't apply to volumes.
                </>
              )}
            </p>
          )}
        </div>

        <div className="flex shrink-0 items-center justify-end gap-2 border-t px-4 py-3">
          <Button type="button" variant="outline" size="sm" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" size="sm" className="gap-1.5">
            <Download className="w-3.5 h-3.5" />
            Queue
          </Button>
        </div>
      </form>
    </div>
  );
}

// ────────────────────────────────────────────────────────────
// Results renderer — the JSON payload from `aio-dl.py --search`.
// Split out so SearchTab stays readable.
// ────────────────────────────────────────────────────────────

// What to say of the sites that gave no answer about novels, by novels/search.py error().
const NOVEL_ERRORS = {
  slow: (names) => `No answer about novels from ${names}. Search again to include what is missing.`,
  check: (names) => `Left out ${names}: showing a Cloudflare check that this search did not get past. You can still try a download with a link from there.`,
  blocked: (names) => `Left out ${names}: access refused, so nothing could be searched there.`,
  changed: (names) => `Left out ${names}: the answer was not understood. The site may have changed.`,
  unsupported: (names) => `Novels from ${names} can't be downloaded yet.`,
};

function SearchResults({ results, opts, officialBySite, onQueue, onNovel }) {
  const candidates = results?.candidates || [];
  const novels = results?.novels || [];
  const novelErrors = results?.novel_errors || [];
  const comicsSearched = (opts?.searchKind || "comics") !== "novels";
  // A site that did not answer is said, or "no novel" would read as a fact.
  const silent = novelErrors.length > 0 && Object.entries(NOVEL_ERRORS).map(([kind, text]) => {
    const those = novelErrors.filter((e) => e.kind === kind);
    return those.length > 0 && (
      <SkippedLine key={kind} title={those.map((e) => `${e.label}: ${e.message}`).join("\n")}>
        {text(shortList(those.map((e) => e.label)))}
      </SkippedLine>
    );
  });
  // A pasted novel link is about that one novel; no comic was searched for.
  const novelOnly = !!results?.novels && URL_RE.test(results.query);

  if (candidates.length === 0 && novels.length === 0) {
    return (
      <div className="space-y-3">
      {silent}
      <div className="flex flex-col items-center justify-center py-12 text-center animate-slide-up">
        <Sparkles className="w-12 h-12 text-muted-foreground/40 mb-3" />
        <p className="text-sm font-medium">No results for "{results.query}"</p>
        <p className="text-xs text-muted-foreground mt-1 max-w-md">
          {novelOnly
            ? "Search by the title instead."
            : comicsSearched
            ? `Try a shorter query, switch language, or turn off "Curated sites only" to widen the search to the long-tail aggregators.`
            : "Try a shorter query or another of the novel's titles."}
        </p>
      </div>
      </div>
    );
  }

  return (
    <div className="space-y-5">
      {silent}
      {novels.length > 0 && (
        <NovelResults novels={novels} query={results.query} linked={novelOnly} onOpen={onNovel} />
      )}

      {/* Header — count + chapter map (multi-source only) */}
      {comicsSearched && !novelOnly && (
      <div className="flex items-center justify-between">
        <div>
          <span className="text-sm font-semibold">
            {candidates.length} {novels.length > 0 ? "comic" : "result"}{candidates.length !== 1 && "s"}
          </span>
          <span className="text-xs text-muted-foreground ml-2">
            for "{results.query}"
          </span>
        </div>
      </div>
      )}

      {results.winner_chapter_map && (
        <SearchChapterMap chapterMap={results.winner_chapter_map} />
      )}

      {/* Candidate list */}
      <div className="space-y-6">
        {candidates.map((candidate, ci) => (
          <div
            key={`${candidate.canonical_title}-${ci}`}
            className="space-y-2 animate-slide-up"
            style={{ animationDelay: `${Math.min(ci * 50, 400)}ms` }}
          >
            {/* Candidate header */}
            <div className="flex items-baseline gap-2">
              <h3 className="text-sm font-semibold truncate">
                {candidate.canonical_title}
              </h3>
              {candidate.canonical_year && (
                <span className="text-xs text-muted-foreground tabular-nums">
                  · {candidate.canonical_year}
                </span>
              )}
              <span className="text-[10px] text-muted-foreground">
                · {candidate.sources.length} source{candidate.sources.length !== 1 && "s"}
              </span>
            </div>

            {/* Sources — horizontal scroll-snap row for compact density.
                The cards are 160px wide; on a 1280px window we fit ~7
                without scrolling, ~5 on a 960px window. */}
            <div className="flex gap-2.5 overflow-x-auto pb-2 -mx-1 px-1 snap-x">
              {candidate.sources.map((source, si) => (
                <div key={`${source.site}-${si}`} className="snap-start">
                  <SearchSourceCard
                    source={source}
                    officialPublisher={officialBySite[source.site] || null}
                    multiSourceUsed={!!opts?.multiSource}
                    fallbackCover={
                      candidate.sources.find(
                        (s) =>
                          s.url !== source.url &&
                          s.cover &&
                          isLocalFileUrl(s.cover)
                      )?.cover ||
                      candidate.sources.find((s) => s.url !== source.url && s.cover)?.cover ||
                      null
                    }
                    /* Fix B (2026-05-07): pass the full candidate so the card
                       can build a prefetched-alts payload. Without this each
                       card only knows its own source and would still trigger
                       a 291-site re-search inside aio-dl.py. */
                    candidate={candidate}
                    onQueue={onQueue}
                    index={si}
                  />
                </div>
              ))}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
