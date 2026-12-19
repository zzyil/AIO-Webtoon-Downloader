// ============================================================
// DESKTOP HOST SETTINGS RULES
//
// The core (aio_core/store/settings.py) stores the desktop host section
// (pythonCmd, scriptPath, workingDir; aio_core/store/settings_schema.py
// HOST_SECTIONS) verbatim and never interprets it. This file holds the
// desktop's own rules for that section:
//   - bootstrapSpawnSettings: the one read of settings.json that happens before
//     the core exists (Node needs pythonCmd to start the core). Read-only; the
//     core is the only writer.
//   - filterVolatilePaths: validation applied before a save is forwarded.
// Used by: main.js (grep bootstrapSpawnSettings, filterVolatilePaths).
// ============================================================

const fs = require("fs");
const path = require("path");

const PATH_KEYS = ["pythonCmd", "scriptPath", "workingDir"];

/**
 * The saved spawn-path keys, read straight from <userData>/settings.json.
 * Missing/unreadable file → {} (the caller falls back to its runtime defaults,
 * exactly as resolveSpawnPaths does for empty values).
 */
function bootstrapSpawnSettings(userDataDir) {
  try {
    const raw = fs.readFileSync(path.join(userDataDir, "settings.json"), "utf8").replace(/^﻿/, "");
    const all = JSON.parse(raw);
    const out = {};
    if (all && typeof all === "object") for (const k of PATH_KEYS) if (typeof all[k] === "string") out[k] = all[k];
    return out;
  } catch {
    return {};
  }
}

/**
 * Drop volatile spawn-path values from a settings save (defense in depth).
 *
 * The bug guarded against (2026-05-13): AppImage mounts at a random
 * `/tmp/.mount_<name><random>/` per launch; macOS Gatekeeper App
 * Translocation runs a fresh .app from a rotating
 * `/private/var/folders/.../AppTranslocation/<UUID>/`; a .app launched from a
 * DMG lives under /Volumes. If such a path round-trips from the renderer into
 * settings.json, every spawn ENOENTs on the next launch. The structural fix is
 * that get-settings never merges resolved paths (main.js get-resolved-paths);
 * this filter catches a future regression. Other keys pass through.
 */
function filterVolatilePaths(newSettings) {
  const VOLATILE_PATH_PATTERNS = [
    /^\/tmp\/\.mount_/,
    /\/AppTranslocation\/[0-9A-F-]+\//,
    /\/Volumes\/[^/]+\.app\//,
  ];
  const filtered = { ...newSettings };
  for (const key of PATH_KEYS) {
    const value = filtered[key];
    if (typeof value !== "string" || value === "") continue;
    // Patterns are POSIX-form; normalise backslashes once.
    const normalized = value.replace(/\\/g, "/");
    for (const pattern of VOLATILE_PATH_PATTERNS) {
      if (pattern.test(normalized)) {
        console.warn(
          `[settings] Rejecting volatile-path write for ${key}: ${value} ` +
            `(matched ${pattern}). Path will fall back to the runtime-resolved default.`,
        );
        delete filtered[key];
        break;
      }
    }
  }
  return filtered;
}

module.exports = { bootstrapSpawnSettings, filterVolatilePaths, PATH_KEYS };
