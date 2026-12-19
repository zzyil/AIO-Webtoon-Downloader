// ============================================================
// A novel's chapters as a list to tick and cross out.
//
// Not ChapterChips: labels are text that repeats or is empty, and a list can be
// thousands long. Only the rows in view are in the DOM (fixed height, so the window
// is a division). Rows are known by `uid`; ticks are held as the UNticked set
// (`off`), so a chapter that appears later comes ticked. Classes and words:
// lib/novel.js. A tick is for this download only; a cross-out (onCross) is saved.
//
// Without `onOff` nothing can be ticked (UpdatesCenter, when a row names only some of
// the new chapters).
//
// `on` / `onOn`: the chapters that are asked for only when they are named (lib/novel.js
// askable: their page looked locked, or had no text). They start unticked, so they are
// held the other way round. Each is ticked by hand: "All", Shift and what lies inside
// "From – to" pass them by, while whatever unticks takes them along. Without `onOn`
// they have no box.
//
// "From – to" replaces the typed range of comics: labels are no numbers, and a touch
// screen has no Shift key.
// ============================================================

import React, { useLayoutEffect, useMemo, useRef, useState } from "react";
import { Search, Undo2, X } from "lucide-react";
import { Badge, Button, Checkbox, Input } from "@/components/ui/primitives";
import { cn } from "@/lib/utils";
import { askable, between, chosen, crossable, offered, onlyBetween, unitTag } from "@/lib/novel";

const ROW = 36; // px; the row's h-9
const SPARE = 6; // rows kept above and below the view
const NONE = new Set();
const TONE = { muted: "token-muted", info: "token-info", warning: "token-warning" };

// Beside a list with askable chapters (NovelDialog, NovelUpdates), also while it is closed.
export function AskHint() {
  return (
    <p className="mt-1 text-[11px] text-muted-foreground">
      What looked locked or had no text is not asked for again by itself. To try it once more, tick it in the list.
    </p>
  );
}

export default function UnitPicker({ units, off, onOff, on = NONE, onOn, onCross, busy, height = 288 }) {
  const [query, setQuery] = useState("");
  const [top, setTop] = useState(0);
  const [range, setRange] = useState(null); // null | "start" | the first row's uid
  const last = useRef(null);
  const box = useRef(null);

  const tickable = (u) => !!onOff && (offered(u) || (!!onOn && askable(u)));
  const ticked = (u) => (offered(u) ? !off.has(u.uid) : on.has(u.uid));

  // Open at the first chapter there is to download: an update adds a few rows below
  // hundreds already held. Only once, or a tick would move the list.
  useLayoutEffect(() => {
    const i = units.some(offered) ? units.findIndex(offered) : units.findIndex(tickable);
    if (i > 0 && box.current) box.current.scrollTop = (i - 1) * ROW;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return q ? units.filter((u) => `${u.volume || ""} ${u.label}`.toLowerCase().includes(q)) : units;
  }, [units, query]);
  const can = useMemo(() => (onOff ? shown.filter(offered) : []), [shown, onOff]);
  const picked = useMemo(() => chosen(units, off, on).length, [units, off, on]);
  const extra = useMemo(() => shown.filter((u) => askable(u) && on.has(u.uid)).map((u) => u.uid), [shown, on]);

  // Offered chapters only.
  const tick = (uids, yes) => {
    const next = new Set(off);
    for (const uid of uids) {
      if (yes) next.delete(uid);
      else next.add(uid);
    }
    onOff(next);
  };
  const ask = (uids, yes) => {
    const next = new Set(on);
    for (const uid of uids) {
      if (yes) next.add(uid);
      else next.delete(uid);
    }
    onOn(next);
  };
  const clear = () => {
    tick(can.map((u) => u.uid), false);
    if (extra.length) ask(extra, false);
  };

  const press = (u, shift) => {
    if (!tickable(u)) return;
    // Exactly the range stays: the usual wish is "only 400 to 450". None yet, or one whose
    // first row is gone: this press is the first one.
    const only = range && onlyBetween(units, range, u.uid);
    if (range && !only) {
      setRange(u.uid);
    } else if (only) {
      onOff(only.off);
      onOn?.(only.on);
      setRange(null);
    } else if (!offered(u)) {
      ask([u.uid], !on.has(u.uid));
    } else {
      const to = off.has(u.uid);
      tick(shift && last.current ? between(shown, last.current, u.uid) : [u.uid], to);
    }
    last.current = u.uid;
  };

  const first = Math.max(0, Math.floor(top / ROW) - SPARE);
  const view = shown.slice(first, first + Math.ceil(height / ROW) + 2 * SPARE);

  return (
    <div className="rounded-md border">
      <div className="flex flex-wrap items-center gap-1.5 border-b px-2 py-1.5">
        <div className="relative min-w-[8rem] flex-1">
          <Search className="pointer-events-none absolute left-2 top-1/2 h-3 w-3 -translate-y-1/2 text-muted-foreground" />
          <Input
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setTop(0);
              if (box.current) box.current.scrollTop = 0;
            }}
            placeholder="Find a chapter"
            aria-label="Find a chapter"
            className="h-7 pl-7 text-xs"
          />
        </div>
        {onOff && (
        <>
        <Button type="button" variant="ghost" size="sm" className="h-7 px-2 text-xs" disabled={!can.length} onClick={() => tick(can.map((u) => u.uid), true)}>
          {query ? "Tick found" : "All"}
        </Button>
        <Button type="button" variant="ghost" size="sm" className="h-7 px-2 text-xs" disabled={!can.length && !extra.length} onClick={clear}>
          {query ? "Untick found" : "None"}
        </Button>
        <Button
          type="button"
          variant={range ? "secondary" : "ghost"}
          size="sm"
          className="h-7 px-2 text-xs"
          disabled={!can.length}
          aria-pressed={!!range}
          onClick={() => setRange(range ? null : "start")}
        >
          From – to
        </Button>
        <span className="ml-auto font-mono text-xs tabular-nums text-muted-foreground">{picked.toLocaleString("en-US")} ticked</span>
        </>
        )}
      </div>
      {range && (
        <p className="border-b bg-primary/5 px-2.5 py-1 text-[11px] text-primary" role="status">
          {range === "start" ? "Choose the first chapter." : "Now choose the last one. Only what lies between them stays ticked."}
        </p>
      )}
      <div ref={box} onScroll={(e) => setTop(e.currentTarget.scrollTop)} style={{ maxHeight: height }} className="overflow-y-auto">
        <div style={{ height: shown.length * ROW, position: "relative" }}>
          {view.map((u, i) => {
            const tag = unitTag(u);
            return (
              <div
                key={u.uid}
                style={{ position: "absolute", top: (first + i) * ROW, left: 0, right: 0 }}
                className={cn(
                  "flex h-9 items-center gap-2 border-b border-border/40 px-2.5 text-xs",
                  tickable(u) && "cursor-pointer hover:bg-accent/40",
                  !offered(u) && !(tickable(u) && ticked(u)) && "text-muted-foreground",
                  range === u.uid && "bg-primary/10"
                )}
                onClick={(e) => press(u, e.shiftKey)}
              >
                {/* The whole row is the target; the box serves the keyboard and screen readers. */}
                <span className="flex w-4 shrink-0" onClick={(e) => e.stopPropagation()}>
                  {tickable(u) && (
                    <Checkbox
                      checked={ticked(u)}
                      aria-label={offered(u) || !tag ? u.label : `${u.label}, ${tag.text}`}
                      onCheckedChange={() => press(u, false)}
                    />
                  )}
                </span>
                <span className={cn("min-w-[5.5rem] flex-1 truncate", u.ignored && crossable(u) && "line-through")} title={u.label}>
                  {u.volume && u.volume !== u.label ? `${u.volume} · ` : ""}{u.label}
                </span>
                {/* On a phone the tag gives way before the label's number does. */}
                {tag && <Badge variant={TONE[tag.tone]} className="min-w-0 text-[10px]" title={tag.text}><span className="truncate">{tag.text}</span></Badge>}
                {onCross && crossable(u) && (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={(e) => {
                      e.stopPropagation();
                      onCross([u.uid], !u.ignored);
                    }}
                    title={u.ignored ? "Offer this chapter again" : "Cross out: never offer this chapter again"}
                    aria-label={`${u.ignored ? "Restore" : "Cross out"} ${u.label}`}
                    className="touch-hit shrink-0 rounded p-1 text-muted-foreground hover:bg-accent hover:text-foreground disabled:opacity-40"
                  >
                    {u.ignored ? <Undo2 className="h-3 w-3" /> : <X className="h-3 w-3" />}
                  </button>
                )}
              </div>
            );
          })}
        </div>
        {shown.length === 0 && <p className="px-3 py-4 text-center text-xs text-muted-foreground">No chapter matches.</p>}
      </div>
    </div>
  );
}
