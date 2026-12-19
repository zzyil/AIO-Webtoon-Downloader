// The Android host's permission state (contract members getPermissions,
// requestPermission, onPermissionsChanged; Kotlin web/HostPermissions.kt).
// Returns null where the host has no such members (desktop, a browser dev
// page): callers render nothing then.
//
// State shape: {storage:{needed, granted}, notifications:{granted}}.
// storage.needed is the host's verdict for the SAVED library folder (outside
// the app's own storage); a folder the user picked but has not saved yet
// carries its own needsAccess in the picker's answer.
// Used by: LibraryTab.jsx (StorageAccessBanner), AndroidLibrarySettings.jsx.

import { useCallback, useEffect, useState } from "react";

export function usePermissions() {
  const api = typeof window !== "undefined" ? window.electronAPI : null;
  const supported = typeof api?.getPermissions === "function";
  const [state, setState] = useState(null);

  useEffect(() => {
    if (!supported) return undefined;
    let alive = true;
    api.getPermissions().then((s) => { if (alive) setState(s); }).catch(() => {});
    const unsub = api.onPermissionsChanged?.((s) => setState(s));
    return () => {
      alive = false;
      unsub?.();
    };
  }, [api, supported]);

  // Resolves with the new state after the user comes back from the system
  // screen; the change event usually lands first, this is the backstop.
  const request = useCallback(async (name) => {
    if (!supported) return null;
    try {
      const s = await api.requestPermission(name);
      if (s) setState(s);
      return s;
    } catch {
      return null;
    }
  }, [api, supported]);

  return supported ? { state, request } : null;
}
