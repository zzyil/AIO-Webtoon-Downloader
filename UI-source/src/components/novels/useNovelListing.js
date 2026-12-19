// ============================================================
// One novel link's chapter list, through electronAPI.previewNovel (one engine run,
// up to 3 minutes; a newer one ends an older: aio_core/ops.py _preview_start).
//
// status: "idle" | "loading" | "ready" | "comic" | "error". An answer counts only for
// the newest load() of this component. The last listing stays while another loads (a
// change of translation keeps the list of translations on screen). The running read is
// ended when the component goes away.
// `code` is the engine's error code (novels/run.py Stop). `accepted`: the user said a
// list that lost over half its chapters is right; it must go into the recipe too
// (accept_list), or the download refuses the same list again.
// ============================================================

import { useCallback, useEffect, useRef, useState } from "react";

const IDLE = { status: "idle", listing: null, error: null, code: null, accepted: false };

export function useNovelListing() {
  const [state, setState] = useState(IDLE);
  const turn = useRef(0);
  const reading = useRef(false);

  const load = useCallback(async (url, { folderPath, edition, accept = false } = {}) => {
    const mine = ++turn.current;
    reading.current = true;
    setState((s) => ({ ...s, status: "loading", error: null, code: null, accepted: accept }));
    let r;
    try {
      r = await window.electronAPI.previewNovel(url, folderPath || null, edition ?? null, accept);
    } catch (e) {
      r = { ok: false, message: e?.message || String(e) };
    }
    if (mine !== turn.current) return;
    reading.current = false;
    if (!r?.ok) setState((s) => ({ ...s, status: "error", error: r?.message || "The chapter list could not be read.", code: r?.error || null }));
    else if (!r.novel) setState({ ...IDLE, status: "comic" });
    else setState({ ...IDLE, status: "ready", listing: r.listing, accepted: accept });
  }, []);

  // After a cross-out was saved.
  const markIgnored = useCallback((uids, on) => {
    const set = new Set(uids);
    setState((s) => (s.listing
      ? { ...s, listing: { ...s.listing, units: s.listing.units.map((u) => (set.has(u.uid) ? { ...u, ignored: on } : u)) } }
      : s));
  }, []);

  useEffect(() => () => {
    turn.current += 1;
    if (!reading.current) return;
    reading.current = false;
    Promise.resolve(window.electronAPI?.cancelNovelPreview?.()).catch(() => {});
  }, []);

  return { ...state, load, markIgnored };
}
