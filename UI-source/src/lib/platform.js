// What this host lets the UI offer: electronAPI.platform.caps, the contract's
// CAPABILITIES row for the platform the page runs on (aio_core/contract.py; the
// generated adapter, electron/aio-api.gen.js, sets it). Use it where a member
// exists on both platforms but the UI differs (wording, which controls show);
// where a member exists on one platform only, test the member itself
// for presence, as the components already do.
// An unknown key reads false, and so does everything in a browser dev page
// with no host.

export function platformCaps() {
  return (typeof window !== "undefined" && window.electronAPI?.platform?.caps) || {};
}

export function hasCap(name) {
  return platformCaps()[name] === true;
}

// The platform's own default for a `defaults` key (Android: format "cbz"),
// from the read-only `platformDefaults` the core adds to every settings read
// (aio_core/store/settings_schema.py PLATFORM_DEFAULTS; twin of its
// platform_default). The resolved settings already carry it under any saved
// value, so this is only for code that falls back when a value is missing.
// `fallback` is desktop's literal.
export function platformDefault(settings, key, fallback) {
  const v = settings?.platformDefaults?.defaults?.[key];
  return v === undefined || v === null || v === "" ? fallback : v;
}
