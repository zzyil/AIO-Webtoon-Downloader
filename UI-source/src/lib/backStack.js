// ============================================================
// BACK STACK: what Escape (desktop) and the system Back gesture (Android)
// close, in one ordered list (plan sync-temp/plans/android-shared-ui.md §16.9).
//
// Every open dialog, sheet, popover and panel pushes an entry when it opens and
// removes it when it closes (hooks/useBackHandler.js), so the newest one is on
// top: a Popover inside a Sheet closes before the Sheet, a quit prompt over a
// Sheet closes first. One list for both keys means Escape and Back can never
// disagree about what is "on top", and no two dialogs act on one key press
// (they each had their own window listener before).
//
// An entry pushed with {escape:false} is a sub-page, not an overlay (the
// Library's series page, its inline metadata editor): Back leaves it, Escape
// does not, because on desktop Escape in a half-filled form must not discard
// it. Escape acts only when the TOP entry takes Escape.
//
// Below the entries sits ONE fallback, set by App.jsx: the tab trail (Back
// returns to the previous tab, then to the home tab). Escape never reaches it:
// on desktop Escape only closes things.
//
// Android: WebUiActivity's OnBackPressedCallback evaluates window.__aioBack()
// (UiPage.back; grep __aioBack); a false answer (nothing open, home tab) sends
// the app to the background (moveTaskToBack), as a launcher app's Back does.
//
// Pure module (no React): tests/test_renderer_back_stack.py drives it in Node.
// ============================================================

const entries = [];
let fallback = null;

/**
 * Push `onBack` on top. Returns the remover (idempotent). An entry that
 * declines to close (a busy dialog) still CONSUMES the key: Back must not
 * leave the app behind a dialog that is still showing.
 */
export function pushBack(onBack, { escape = true } = {}) {
  const entry = { onBack, escape };
  entries.push(entry);
  return () => {
    const i = entries.indexOf(entry);
    if (i !== -1) entries.splice(i, 1);
  };
}

/** The tab trail (App.jsx). `fn()` → true when it moved somewhere. */
export function setBackFallback(fn) {
  fallback = typeof fn === "function" ? fn : null;
}

/**
 * Close the top entry. True when it acted. `fromEscape`: only an entry that
 * takes Escape acts (see the header).
 */
export function closeTop(fromEscape = false) {
  const top = entries[entries.length - 1];
  if (!top || (fromEscape && !top.escape)) return false;
  top.onBack();
  return true;
}

/**
 * The system Back: the top entry, else the fallback. False = nothing to go
 * back to (the host then leaves the app). Never throws to the host.
 */
export function goBack() {
  try {
    if (closeTop()) return true;
    return fallback ? fallback() === true : false;
  } catch (e) {
    console.error("[back] handler failed", e);
    return true; // something was open; don't leave the app over a bug
  }
}

/** Open entries (tests). */
export function backDepth() {
  return entries.length;
}

/**
 * The tab trail behind the fallback: the tabs visited, newest last.
 * `visit(from)` is called on every tab change that was not a back step;
 * `back(current, isOpen)` → the tab to show, or null when there is nothing
 * behind (current is home). Tabs that closed since (Sync turned off) are
 * skipped. Consecutive duplicates collapse; the trail keeps the last
 * TRAIL_MAX visits.
 */
export const TRAIL_MAX = 20;
export function makeTabTrail(home) {
  const trail = [];
  return {
    visit(from) {
      if (!from || trail[trail.length - 1] === from) return;
      trail.push(from);
      if (trail.length > TRAIL_MAX) trail.shift();
    },
    back(current, isOpen = () => true) {
      while (trail.length) {
        const t = trail.pop();
        if (t !== current && isOpen(t)) return t;
      }
      return current !== home && isOpen(home) ? home : null;
    },
    size: () => trail.length,
  };
}

// One Escape listener for the whole app. Bubble phase on window, so a field
// that handles Escape itself (cancelling an inline rename) and calls
// preventDefault keeps it; the old per-dialog listeners made the same check.
if (typeof window !== "undefined" && !window.__aioBackStack) {
  window.__aioBackStack = true;
  window.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || e.defaultPrevented) return;
    if (closeTop(true)) {
      e.preventDefault();
      e.stopPropagation();
    }
  });
  // The Android host's Back (UiPage.back). Desktop never calls it.
  window.__aioBack = goBack;
}
