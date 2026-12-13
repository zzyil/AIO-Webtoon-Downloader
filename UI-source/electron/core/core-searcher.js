// ============================================================
// CORE SEARCHER: Device Sync's find-sources searches, run by the app core.
//
// sync/find-sources.js takes a searcher from makeSearcher (sync/service.js);
// main.js injects this one (grep CoreSearcher). Each find(query) is
// `core.search.find`: the core resolves the options (find-sources' old
// _searchOptions rule: the saved Search-tab options, seeded-only unless turned
// off, collapseSplits, disabledSites, the Resource Limits network cap), queues
// the search on its "sync-search" lane (admitted only while no update sweep and
// no Search-tab search exists) and answers on the host-only `search.found`
// event. So there is one search argv builder (aio_core/search.py), one process
// table (core/engine-host.js) and one wait rule (aio_core/engine.py), as the
// plan asked (sync-temp/plans/android-shared-ui.md §15.7).
//
// Cancel kills the process HERE at once (engineHost.cancelOwner) and tells the
// core to drop what it still holds queued; cancelNow is the synchronous kill
// for app "quit" (Device Sync shutdownNow). A core restart or failure rejects
// every waiting find (the core that held it is gone): find-sources marks the
// row as an error, the user searches again. Cost of the design: Find sources
// cannot search while the core is down.
//
// Interface (find-sources' searcher): find(query) → Promise<{result,
// multiSource}> (rejects an Error, err.cancelled for a cancel), cancel(),
// cancelAndWait({timeoutMs}), cancelNow(), isRunning().
//
// Depends on: core/client.js (call, notify, events), core/engine-host.js.
// ============================================================

const OWNER = "sync"; // aio_core/search.py SYNC_OWNER

class CoreSearcher {
  /**
   * @param {object} o
   * @param {import("./client").CoreClient} o.core
   * @param {import("./engine-host").EngineHost} o.engineHost
   */
  constructor({ core, engineHost }) {
    this._core = core;
    this._host = engineHost;
    this._n = 0;
    this._waiting = new Map(); // opId → {resolve, reject}
    core.on("event", (method, p) => {
      if (method !== "search.found" || !p) return;
      const w = this._waiting.get(p.opId);
      if (!w) return;
      this._waiting.delete(p.opId);
      if (p.ok) {
        w.resolve({ result: p.result, multiSource: p.multiSource === true });
      } else {
        const err = new Error(p.error || "Search failed");
        if (p.cancelled) err.cancelled = true;
        w.reject(err);
      }
    });
    core.on("state", (state) => {
      if (state === "restarting" || state === "failed") this._failAll("the app core restarted; please try again");
    });
  }

  find(query) {
    const opId = `find_${++this._n}_${Date.now().toString(36)}`;
    return new Promise((resolve, reject) => {
      this._waiting.set(opId, { resolve, reject }); // before the call: search.found may beat its reply
      this._core.call("core.search.find", { opId, query }).catch((e) => {
        if (!this._waiting.delete(opId)) return;
        reject(e instanceof Error ? e : new Error(String(e)));
      });
    });
  }

  isRunning() {
    return this._waiting.size > 0;
  }

  /** Kill the running search now; the core drops queued ones. True if one was waiting. */
  cancel() {
    if (!this._waiting.size) return false;
    this._host.cancelOwner(OWNER).catch(() => {});
    this._core.call("core.search.cancelFind", {}).catch(() => {});
    return true;
  }

  /**
   * cancel(), then wait until every waiting find has settled (its process is
   * dead and the core answered), ≤ timeoutMs. For reinstall-python, which must
   * not delete the environment under a live python.exe. Never rejects.
   */
  async cancelAndWait({ timeoutMs = 5000 } = {}) {
    if (!this._waiting.size) return { wasRunning: false };
    const settled = [...this._waiting.keys()].map(
      (id) => new Promise((r) => {
        const w = this._waiting.get(id);
        const done = () => r();
        this._waiting.set(id, {
          resolve: (v) => { w.resolve(v); done(); },
          reject: (e) => { w.reject(e); done(); },
        });
      }),
    );
    this._core.call("core.search.cancelFind", {}).catch(() => {});
    await Promise.race([
      Promise.all([this._host.cancelOwner(OWNER).catch(() => {}), ...settled]),
      new Promise((r) => setTimeout(r, timeoutMs)),
    ]);
    return { wasRunning: true };
  }

  /** Synchronous kill for app "quit". */
  cancelNow() {
    try {
      this._core.notify("core.search.cancelFind", {});
    } catch {}
    return this._host.cancelOwnerNow(OWNER);
  }

  _failAll(message) {
    const all = [...this._waiting.values()];
    this._waiting.clear();
    for (const w of all) w.reject(new Error(message));
  }
}

module.exports = { CoreSearcher };
