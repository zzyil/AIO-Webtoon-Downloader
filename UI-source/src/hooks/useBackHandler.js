// useBackHandler(active, onBack): while `active`, Escape and Android's Back
// call `onBack` when this is the newest open surface (lib/backStack.js owns the
// order and the one key listener). Used by ui/overlay.jsx (Dialog, Sheet,
// Popover) and the hand-rolled panels (ConfirmQuitDialog, UpdatesCenter,
// LibraryFilterPanel, SearchTab's options dialog). The latest `onBack` is
// called, so callers need not memoize it; the entry's PLACE in the stack is
// fixed when `active` turns true (opening order, not render order).
// `{escape:false}`: a sub-page that Android's Back leaves but desktop Escape
// does not (see lib/backStack.js); read once, when the entry is pushed.

import { useEffect, useRef } from "react";
import { pushBack } from "@/lib/backStack";

export function useBackHandler(active, onBack, { escape = true } = {}) {
  const ref = useRef(onBack);
  ref.current = onBack;
  useEffect(() => {
    if (!active) return undefined;
    return pushBack(() => ref.current?.(), { escape });
    // eslint-disable-next-line react-hooks/exhaustive-deps -- escape is fixed per entry
  }, [active]);
}
