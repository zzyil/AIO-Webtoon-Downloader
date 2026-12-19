// ============================================================
// HOST MIRROR OF CORE STATE (synchronous reads)
//
// The core (aio_core) owns settings; main.js and Device Sync read them
// synchronously on hot paths (every spawn, the sync busy guard, the updater at
// start-up), so they read this copy instead of awaiting the core. Filled by
// electron/core/client.js: reset() from `core.settings.stored` on every
// (re)connect, apply() from save replies and `settings.changed` events. `seq`
// orders them: a reply and its event carry the same seq, so whichever arrives
// second is a no-op, and a stale event can never roll the copy back. A
// restarted core starts counting again, which is why reconnects use reset().
// ============================================================

class CoreMirror {
  constructor() {
    this._settings = null;
    this._seq = -1;
  }

  reset(stored, seq) {
    this._settings = stored && typeof stored === "object" ? stored : {};
    this._seq = Number.isInteger(seq) ? seq : 0;
  }

  apply(stored, seq) {
    if (!Number.isInteger(seq) || seq <= this._seq) return false;
    this._settings = stored && typeof stored === "object" ? stored : {};
    this._seq = seq;
    return true;
  }

  /** True once the first snapshot arrived (main reads settings only after that). */
  get filled() {
    return this._settings !== null;
  }

  /**
   * Shallow copy of the stored settings (what settings.json holds), the drop-in
   * for the old HistoryManager.getSettings(). Callers may mutate the copy's top
   * level; nested objects are shared, so treat them as read-only.
   */
  settings() {
    if (this._settings === null) throw new Error("settings read before the app core was ready");
    return { ...this._settings };
  }
}

module.exports = { CoreMirror };
