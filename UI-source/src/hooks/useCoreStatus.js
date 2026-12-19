// useCoreStatus(): is the app core (aio_core) up, and the banner's Retry.
// Read by components/CoreStatusBanner.jsx (plan android-shared-ui §16.2, S7).
//
// Two sources, because the platforms differ:
//  - electronAPI.coreReady(): the adapter's own "aio:ready" wait
//    (electron/aio-api.gen.js whenReady), the same promise every held call
//    waits on, so the banner can never disagree with the calls. On Android this
//    is the whole story: the core boots once per process and is then up or
//    failed for good. It answers late when the boot is slow (the boot holds the
//    host's call thread), which is what "starting" shows.
//  - electronAPI.onCoreState (desktop only): the core restarted, came back or
//    gave up mid-session (electron/core/client.js states, forwarded by main.js
//    grep "aio:core-state"). Needed because the adapter caches a resolved
//    ready: coreReady() keeps answering true after a mid-session failure.
//
// retry() = contract restartCore: desktop starts the core again and answers
// once it is up or failed again; Android restarts the app process (the page
// dies with it, so "restarting" is the last thing this page shows).
//
// state: "checking" (asked, no answer yet: the banner waits 1 s before
// showing it) | "ready" | "restarting" | "failed" (error: the host's reason).

import { useCallback, useEffect, useRef, useState } from "react";

const READY = { state: "ready", error: null };

function reason(e) {
  const msg = e && e.message ? e.message : String(e || "");
  return msg.replace(/^app core unavailable:\s*/, "") || "the app core did not start";
}

export function useCoreStatus() {
  const api = typeof window !== "undefined" ? window.electronAPI : null;
  const [status, setStatus] = useState(() => (api?.coreReady ? { state: "checking", error: null } : READY));
  const asked = useRef(0); // only the newest question may answer

  const check = useCallback(() => {
    if (!api?.coreReady) return;
    const n = ++asked.current;
    setStatus((s) => (s.state === "ready" ? s : { state: "checking", error: null }));
    api.coreReady().then(
      () => n === asked.current && setStatus(READY),
      (e) => n === asked.current && setStatus({ state: "failed", error: reason(e) }),
    );
  }, [api]);

  useEffect(() => {
    check();
    const unsub = api?.onCoreState?.((m) => {
      asked.current++; // a pushed state is newer than any question still out
      if (m?.state === "ready") setStatus(READY);
      else if (m?.state === "restarting") setStatus({ state: "restarting", error: null });
      else if (m?.state === "failed") setStatus({ state: "failed", error: m.error || "the app core stopped" });
    });
    return () => unsub?.();
  }, [api, check]);

  const retry = useCallback(async () => {
    if (!api?.restartCore) return;
    asked.current++;
    setStatus({ state: "restarting", error: null });
    let r;
    try {
      r = await api.restartCore();
    } catch (e) {
      r = { ok: false, error: e?.message || String(e) };
    }
    if (!r?.ok) setStatus({ state: "failed", error: r?.error || "the restart failed" });
    // Android: the process is going away; keep showing "restarting".
    else if (r.restarted && api.platform?.name === "android") return;
    // Desktop answered after the handshake (client.js retry); an unchanged
    // core (restarted false) is re-asked.
    else if (r.restarted) setStatus(READY);
    else check();
  }, [api, check]);

  return { ...status, retry };
}
