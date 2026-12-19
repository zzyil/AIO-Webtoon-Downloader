"""Settings ownership, migrations and the core-side read resolution.

The file on disk (`<userData>/settings.json` on desktop) stays FLAT with the
key names the Electron app has always used, because an older installed app
reads the same file (plan §13). "Namespaced" therefore means ownership, declared
here, not nesting:

- core keys: everything not listed below. The core resolves their read
  defaults (resolve_for_renderer) and every platform's UI edits them.
- host sections: keys the core stores verbatim but never interprets. The host
  that owns a section validates it before a save and resolves it on read
  (desktop: UI-source/electron/core/host-settings.js; Device Sync:
  UI-source/electron/sync/sync-settings.js SYNC_SETTING_SPECS).
- unknown keys (old or hand-added): kept verbatim, never dropped.
- read-only keys (HOST_READ_ONLY_KEYS): added to reads only, dropped by every
  save, because the renderer saves its whole draft (SettingsTab handleSave).

Platform defaults (plan §16.8): PLATFORM_DEFAULTS[platform] is merged DEEP
under the stored values on read (resolve_for_renderer), so every reader of the
resolved settings (the recipe builders, the forms) sees Android's CBZ without a
platform branch, and a value the user saved always wins. The same table goes
to the renderer as the read-only `platformDefaults` (SettingsTab's Reset puts
it over its DEFAULT_SETTINGS). Code that falls back when a value is missing
asks platform_default(settings, key), which reads that key, so the resolved
settings are the only carrier of "which platform" and nothing is global.

The renderer's DEFAULT_SETTINGS (UI-source/src/components/SettingsTab.jsx) owns
the edit-time defaults; tests/test_aio_core_contract.py checks every key it
declares is classified here.
"""

from __future__ import annotations

from typing import Any

# `settingsSchemaVersion` watermark, same key and numbering as the old
# electron/history.js (retired in P2) so a file it already migrated is not
# migrated twice.
SCHEMA_VERSION = 1
VERSION_KEY = "settingsSchemaVersion"

HOST_SECTIONS: dict[str, frozenset[str]] = {
    # Desktop spawn paths. Saved "" means "use the runtime-resolved default";
    # resolved only on the spawn side (main.js resolveSpawnPaths), never merged
    # into reads — the AppImage/Gatekeeper stale-path story in host-settings.js.
    "desktop": frozenset({"pythonCmd", "scriptPath", "workingDir"}),
    # Device Sync's eight global keys (twin of sync-settings.js SYNC_SETTING_SPECS;
    # the contract test compares the two lists).
    "sync": frozenset({
        "syncEnabled", "syncPromptOnConnect", "syncDeletePolicy", "syncHashMode",
        "syncErrorBudget", "syncSizeWarnPct", "syncChapterPatterns", "syncDiagnosticLog",
    }),
}

# Never stored: added to reads only, dropped by SettingsStore.save.
#   isPackaged         main.js get-settings / Kotlin UiBridge.getSettings
#   libraryDirDefault  Kotlin UiBridge.getSettings (what an empty libraryDir means)
#   platformDefaults   resolve_for_renderer, below
HOST_READ_ONLY_KEYS = frozenset({"isPackaged", "libraryDirDefault", "platformDefaults"})

PLATFORMS = ("desktop", "android")

# What a platform uses where the user saved nothing, in the stored settings'
# own shape (`format` sits inside the nested `defaults`). Desktop has none: its
# fallbacks are the literals below, unchanged since before the core existed.
# D-5 (user 2026-12-09): CBZ on Android, PDF on desktop.
PLATFORM_DEFAULTS: dict[str, dict[str, Any]] = {
    "desktop": {},
    "android": {"defaults": {"format": "cbz"}},
}

# The last resort for a `defaults` key no table and no saved value supplies.
_CORE_FALLBACKS: dict[str, Any] = {"format": "pdf"}


def platform_default(settings: Any, key: str) -> Any:
    """The platform's default for the `defaults` key `key`, read from resolved
    settings (their `platformDefaults`), else the desktop literal. For the
    places that fall back when a value is missing (recipe.py, argv.py,
    downloads.py); `settings` may be None or the stored dict (then: desktop)."""
    pd = settings.get("platformDefaults") if isinstance(settings, dict) else None
    d = pd.get("defaults") if isinstance(pd, dict) else None
    v = d.get(key) if isinstance(d, dict) else None
    return v if v not in (None, "") else _CORE_FALLBACKS[key]


def _deep_under(base: Any, over: Any) -> Any:
    """`over` wins; nested dicts merge key by key. A non-dict on either side
    takes `over` as it is (a corrupt saved `defaults` is not repaired here)."""
    if not isinstance(base, dict) or not isinstance(over, dict):
        return over
    out = dict(base)
    for k, v in over.items():
        out[k] = _deep_under(base[k], v) if k in base else v
    return out


def owner_of(key: str) -> str:
    """'core', or 'host:<section>' for a host-owned key."""
    for section, keys in HOST_SECTIONS.items():
        if key in keys:
            return f"host:{section}"
    return "core"


def migrate(stored: dict[str, Any]) -> bool:
    """Apply one-time fixups in place. Returns True when `stored` changed and
    must be written. Each step runs once per install (watermark above)."""
    try:
        start = int(stored.get(VERSION_KEY) or 0)
    except (TypeError, ValueError):
        start = 0
    if start >= SCHEMA_VERSION:
        return False

    # v1 — appAutoUpdate flipped from opt-IN to opt-OUT and every reader tests
    # `!== false`. The old SettingsTab saved its whole draft, so anyone who ever
    # pressed Save carries an explicit `false` written by the old default; that
    # value carries no intent, so it is dropped once. Explicit true is kept.
    if start < 1 and stored.get("appAutoUpdate") is False:
        del stored["appAutoUpdate"]

    stored[VERSION_KEY] = SCHEMA_VERSION
    return True


def _js_falsy(v: Any) -> bool:
    """JavaScript truthiness for JSON values (`x || default` semantics):
    unlike Python, empty arrays/objects are truthy in JS."""
    if v is None or v is False:
        return True
    if isinstance(v, bool):
        return False
    if isinstance(v, (int, float)):
        return v == 0 or v != v  # 0 or NaN
    if isinstance(v, str):
        return v == ""
    return False


def resolve_for_renderer(stored: dict[str, Any], platform: str = "desktop") -> dict[str, Any]:
    """What a UI reads: the stored keys plus the core keys whose absence has a
    meaning. For desktop, byte-for-byte the rules the old main.js get-settings
    applied, plus the read-only `platformDefaults` ({} there):
    - defaults: `saved.defaults || {}` (the renderer hydrates from its own
      DEFAULT_SETTINGS when empty), with the platform's defaults under it;
    - verboseAlways / appAutoUpdate: opt-OUT, `!== false`;
    - logUpdateInterval: `|| 100`.
    Host keys are added by the host, after this (Device Sync's resolved keys,
    isPackaged, libraryDirDefault)."""
    table = PLATFORM_DEFAULTS[platform]
    out = dict(stored)
    defaults = stored.get("defaults")
    out["defaults"] = {} if _js_falsy(defaults) else defaults
    for key, value in table.items():  # desktop: none, so the rules above are all
        out[key] = _deep_under(value, out[key]) if out.get(key) is not None else value
    out["platformDefaults"] = table
    out["verboseAlways"] = stored.get("verboseAlways") is not False
    out["appAutoUpdate"] = stored.get("appAutoUpdate") is not False
    interval = stored.get("logUpdateInterval")
    out["logUpdateInterval"] = 100 if _js_falsy(interval) else interval
    return out
