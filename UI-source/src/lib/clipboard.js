// copyText(text) → Promise<boolean>: put text on the system clipboard from a
// click, on both platforms (Electron's Chromium and Android's WebView, plan
// android-shared-ui §16.9). Used by LogPanel's Copy.
//
// The async Clipboard API first: it needs a secure context (Electron's app
// page and the WebView's https://appassets host both are) and a user gesture.
// A WebView build or policy that refuses it gets the old selection copy
// (document.execCommand("copy")), which WebView has always supported. Neither
// path can carry an unbounded string on Android: the system clipboard crosses
// a Binder transaction (~1 MB), which is why the caller's text is the visible
// log, not every line ever kept.

export async function copyText(text) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fall through to the selection copy
  }
  return selectionCopy(text);
}

function selectionCopy(text) {
  if (typeof document === "undefined") return false;
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  // Off screen, and not focusable by a screen reader's virtual cursor.
  ta.style.cssText = "position:fixed;top:-1000px;left:-1000px;opacity:0";
  ta.setAttribute("aria-hidden", "true");
  const prevFocus = document.activeElement;
  document.body.appendChild(ta);
  try {
    ta.select();
    return document.execCommand("copy") === true;
  } catch {
    return false;
  } finally {
    ta.remove();
    if (prevFocus && typeof prevFocus.focus === "function") prevFocus.focus({ preventScroll: true });
  }
}
