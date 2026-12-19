// ============================================================
// LONG-PRESS TITLES: on a touch screen nothing hovers, so the `title=` text
// that names an icon button or completes a truncated label never shows. One
// document-level listener (installed by src/main.jsx) shows that text in a
// small popover when a finger holds still on an element with a title (plan
// android-shared-ui §16.9). One listener instead of a Tooltip component on
// every control: the app has well over a hundred titles, and they all work
// the same way.
//
// Touch only (pointerType "touch"): mouse and pen keep the browser's own
// tooltip. The press that showed a tip does not also activate the control:
// the click that may follow its release is swallowed, and the WebView's own
// long-press menu (text selection, "copy link") is suppressed for it.
// Styling: globals.css `.aio-touch-tip`.
// ============================================================

const HOLD_MS = 500;
const MOVE_PX = 10; // more than this between down and the hold = a scroll, not a press
const SHOW_MS = 4000; // a shown tip hides after this, or at the next touch/scroll
const SWALLOW_MS = 600; // window after a tip's release in which a click is dropped

const EDITABLE = 'input, textarea, select, [contenteditable=""], [contenteditable="true"]';

let installed = false;

/**
 * The text a long press on `target` shows, and the element it belongs to:
 * the nearest ancestor with a non-empty title, or null. Exported for tests.
 */
export function titleTarget(target) {
  let el = target && target.nodeType === 1 ? target : target?.parentElement;
  while (el && el !== document.body) {
    const t = el.getAttribute?.("title");
    if (t && t.trim()) return { el, text: t.trim() };
    el = el.parentElement;
  }
  return null;
}

/**
 * Where the tip goes: above the element if it fits, else below; clamped to
 * the viewport with an 8 px margin. Pure (tests). `rect` is the element's,
 * `tip` the tip's {width, height}, `view` the viewport's {width, height}.
 */
export function placeTip(rect, tip, view) {
  const GAP = 8;
  const M = 8;
  let top = rect.top - tip.height - GAP;
  if (top < M) top = Math.min(rect.bottom + GAP, view.height - tip.height - M);
  let left = rect.left + rect.width / 2 - tip.width / 2;
  left = Math.max(M, Math.min(left, view.width - tip.width - M));
  return { top: Math.max(M, top), left };
}

export function installLongPressTitles() {
  if (installed || typeof document === "undefined") return;
  installed = true;

  let timer = null;
  let start = null; // {x, y, id} of the pending press
  let tip = null; // the shown element
  let hideTimer = null;
  let shownForPointer = null; // pointerId whose release must not click
  let swallowUntil = 0;
  let anchor = null; // the element whose tip shows (or whose click is swallowed)

  const cancelPending = () => {
    clearTimeout(timer);
    timer = null;
    start = null;
  };
  const hide = () => {
    clearTimeout(hideTimer);
    tip?.remove();
    tip = null;
  };
  // Only a scroll that moves the tip's control hides it: a log panel that
  // auto-scrolls new lines (LogPanel, the Search log) fires scroll events too.
  const onScroll = (e) => {
    if (!tip) return;
    const t = e.target;
    if (t === document || t === document.documentElement || !anchor || (t?.contains && t.contains(anchor))) hide();
  };
  const show = (found) => {
    hide();
    tip = document.createElement("div");
    tip.className = "aio-touch-tip";
    tip.setAttribute("role", "tooltip");
    tip.textContent = found.text;
    anchor = found.el;
    tip.style.visibility = "hidden";
    document.body.appendChild(tip);
    const pos = placeTip(
      found.el.getBoundingClientRect(),
      { width: tip.offsetWidth, height: tip.offsetHeight },
      { width: window.innerWidth, height: window.innerHeight },
    );
    tip.style.top = `${pos.top}px`;
    tip.style.left = `${pos.left}px`;
    tip.style.visibility = "";
    hideTimer = setTimeout(hide, SHOW_MS);
  };

  document.addEventListener(
    "pointerdown",
    (e) => {
      hide();
      cancelPending();
      // A new press: the last long press's click either came already or never
      // will (Chromium may send none after a long press); don't eat this tap's.
      swallowUntil = 0;
      if (e.pointerType !== "touch" || !e.isPrimary) return;
      // A field keeps its own long press (select, paste).
      if (e.target?.closest?.(EDITABLE)) return;
      const found = titleTarget(e.target);
      if (!found) return;
      start = { x: e.clientX, y: e.clientY, id: e.pointerId };
      timer = setTimeout(() => {
        timer = null;
        shownForPointer = start?.id ?? null;
        start = null;
        show(found);
      }, HOLD_MS);
    },
    { capture: true, passive: true },
  );
  document.addEventListener(
    "pointermove",
    (e) => {
      if (!start || e.pointerId !== start.id) return;
      if (Math.hypot(e.clientX - start.x, e.clientY - start.y) > MOVE_PX) cancelPending();
    },
    { capture: true, passive: true },
  );
  const release = (e) => {
    if (start && e.pointerId === start.id) cancelPending();
    if (shownForPointer !== null && e.pointerId === shownForPointer) {
      shownForPointer = null;
      swallowUntil = Date.now() + SWALLOW_MS;
    }
  };
  document.addEventListener("pointerup", release, { capture: true, passive: true });
  document.addEventListener("pointercancel", release, { capture: true, passive: true });
  // The press that showed a tip is not also a tap on the control.
  document.addEventListener(
    "click",
    (e) => {
      if (Date.now() < swallowUntil && (!anchor || anchor.contains(e.target))) {
        swallowUntil = 0;
        e.preventDefault();
        e.stopPropagation();
      }
    },
    { capture: true },
  );
  // A long press opens the WebView's menu (select text, copy link): not over a
  // titled control whose tip is showing or about to.
  document.addEventListener(
    "contextmenu",
    (e) => {
      if (tip || timer || shownForPointer !== null) e.preventDefault();
    },
    { capture: true },
  );
  window.addEventListener("scroll", onScroll, { capture: true, passive: true });
}
