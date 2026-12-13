// ============================================================
// RESOURCE LIMITS, main-process copy (Device Sync's CPU level)
//
// cpuPercentForLevel resolves the "Max CPU usage" level ("unlimited" | "high" |
// "balanced" | "low") for sync/service.js, its only consumer. The source of
// truth for all preset tables is aio_core/argv.py.
// Downloads, resumes (P2) and searches (P3 S5) stopped reading this file: the
// app core applies the same tables in aio_core/argv.py (apply_resource_limits,
// resume_throttle_flags) and aio_core/search.py (capped_parallelism), and their
// JS versions were deleted here.
//
// SEMANTICS = HARD OVERRIDE. When a level is active (!= "unlimited") the preset
// REPLACES the manual concurrency knobs entirely (not a min()/ceiling);
// "unlimited" is a true no-op that leaves the user's manual knobs alone.
//   - Network level  → --image-concurrency / --image-workers /
//                       --image-prefetch-parallel / --image-prefetch-depth
//                       (download) + --search-parallelism (search).
//   - CPU level      → --max-cpu-percent (aio-dl.py:_cpu_pool_budget).
//
// KEEP IN SYNC with aio_core/argv.py (the source of truth) and
// ../src/lib/resourceLimits.js (what Settings shows). Drift guard:
// tests/test_aio_core_argv.py. The network tables here are read only by it.
// ============================================================

// Python argparse defaults for the network knobs (aio-dl.py --image-*). Kept
// equal to aio_core/argv.py NET_DEFAULTS by the drift guard (its resume flags
// use them when a manual knob is unset).
const NET_DEFAULTS = Object.freeze({
  imageConcurrency: 8,
  imageWorkers: 3,
  imagePrefetchParallel: 2,
  imagePrefetchDepth: 2,
  searchParallelism: 6,
});

// Hard-override presets. A level != "unlimited" REPLACES these knobs.
// Numbers are starting points (tunable). MUST match src/lib/resourceLimits.js.
const NETWORK_PRESETS = Object.freeze({
  high: { imageConcurrency: 6, imageWorkers: 3, imagePrefetchParallel: 2, imagePrefetchDepth: 2, searchParallelism: 5 },
  balanced: { imageConcurrency: 4, imageWorkers: 2, imagePrefetchParallel: 1, imagePrefetchDepth: 1, searchParallelism: 3 },
  low: { imageConcurrency: 2, imageWorkers: 1, imagePrefetchParallel: 1, imagePrefetchDepth: 1, searchParallelism: 2 },
});

// Max-CPU presets → --max-cpu-percent value. 100 == prior behaviour (the pool
// budget equals os.cpu_count()). MUST match src/lib/resourceLimits.js.
const CPU_PRESETS = Object.freeze({ high: 75, balanced: 50, low: 25 });

// Normalize any stored level to a known key; unrecognized/absent → "unlimited".
function _normLevel(level) {
  const v = typeof level === "string" ? level.toLowerCase() : "unlimited";
  return v === "high" || v === "balanced" || v === "low" ? v : "unlimited";
}

// Max-CPU level → percent. Downloads emit maxCpuPercent only when < 100 (now
// aio_core/argv.py apply_resource_limits; the old main.js start-download did) so
// default (unlimited) spawns stay clean.
function cpuPercentForLevel(level) {
  const lvl = _normLevel(level);
  return lvl === "unlimited" ? 100 : CPU_PRESETS[lvl];
}

module.exports = {
  NET_DEFAULTS,
  NETWORK_PRESETS,
  CPU_PRESETS,
  cpuPercentForLevel,
};
