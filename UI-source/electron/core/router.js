// ============================================================
// RENDERER → CORE ROUTER
//
// Two IPC channels the generated adapter (electron/aio-api.gen.js) uses:
//   "aio:ready"  resolves {ok:true} once the core is up and the settings mirror
//                is filled, or {ok:false, error} when it failed (the adapter
//                then rejects held calls with that reason).
//   "aio:core"   {method, params} → the core, limited to the core methods the
//                contract lets the renderer call (contract.gen.js
//                RENDERER_CORE_METHODS). Host-owned renderer calls never come
//                here: they keep their own channels and main.js handlers.
// ============================================================

const { RENDERER_CORE_METHODS } = require("./contract.gen");

const ALLOWED = new Set(RENDERER_CORE_METHODS);

function registerCoreRouter(ipcMain, coreClient) {
  ipcMain.handle("aio:ready", () => coreClient.whenReady());
  ipcMain.handle("aio:core", async (_event, msg) => {
    const method = msg && msg.method;
    if (!ALLOWED.has(method)) throw new Error(`renderer may not call core method ${method}`);
    const ready = await coreClient.whenReady();
    if (!ready.ok) throw new Error(`app core unavailable: ${ready.error}`);
    return coreClient.call(method, (msg && msg.params) || {});
  });
}

module.exports = { registerCoreRouter };
