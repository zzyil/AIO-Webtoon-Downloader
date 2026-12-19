// ============================================================
// How a novel is cut into EPUB files: {group, split, keep} (novels/job.py layout).
// Controlled; used for the app-wide setting (SettingsTab), a new novel
// (NovelDialog) and "Change files" of a saved one (NovelUpdates).
// A light novel has no choice: the site lists volumes, and each is one book.
// ============================================================

import React from "react";
import { Checkbox, Input, Label, Select } from "@/components/ui/primitives";
import { cn } from "@/lib/utils";
import { isVolumes, splitFrom, splitShown } from "@/lib/novel";

const GROUPS = [
  { value: "book", label: "One book that grows", desc: "New chapters are added to the same EPUB." },
  { value: "split", label: "Several books", desc: "A new EPUB starts after a number of chapters or a size." },
  { value: "chapter", label: "One book per chapter", desc: "For readers that show a folder of chapters." },
];

export default function NovelFiles({ value, form, onChange, idPrefix = "novel" }) {
  if (isVolumes(form)) {
    return <p className="text-xs text-muted-foreground">One book per volume.</p>;
  }
  const split = value.split || ["ch", 100];
  const set = (patch) => {
    const next = { ...value, ...patch };
    onChange({
      group: next.group,
      split: next.group === "split" ? next.split || ["ch", 100] : null,
      keep: next.group !== "chapter" && !!next.keep,
    });
  };
  return (
    <div className="space-y-2">
      <div role="radiogroup" aria-label="Files" className="grid grid-cols-1 gap-2 sm:grid-cols-3">
        {GROUPS.map((g) => {
          const on = value.group === g.value;
          return (
            <button
              key={g.value}
              type="button"
              role="radio"
              aria-checked={on}
              onClick={() => set({ group: g.value })}
              className={cn(
                "rounded-md border p-2.5 text-left transition-colors",
                on ? "border-primary bg-primary/10" : "border-border hover:border-primary/40 hover:bg-accent/40"
              )}
            >
              <span className={cn("block text-xs font-semibold", on && "text-primary")}>{g.label}</span>
              <span className="mt-0.5 block text-[10px] leading-snug text-muted-foreground">{g.desc}</span>
            </button>
          );
        })}
      </div>
      {value.group === "split" && (
        <div className="flex items-center gap-2">
          <Label htmlFor={`${idPrefix}-split`} className="text-xs">New book every</Label>
          <Input
            id={`${idPrefix}-split`}
            type="number"
            min={1}
            value={splitShown(split)}
            onChange={(e) => set({ split: splitFrom(split[0], e.target.value) })}
            className="h-8 w-20 text-xs"
          />
          <Select
            aria-label="Split by"
            value={split[0]}
            onChange={(e) => set({ split: splitFrom(e.target.value, e.target.value === "size" ? 5 : 100) })}
            className="h-8 w-28 text-xs"
          >
            <option value="ch">chapters</option>
            <option value="size">MB</option>
          </Select>
        </div>
      )}
      {value.group !== "chapter" && (
        <div className="flex items-center gap-2">
          <Checkbox id={`${idPrefix}-keep`} checked={!!value.keep} onCheckedChange={(v) => set({ keep: !!v })} />
          <Label htmlFor={`${idPrefix}-keep`} className="cursor-pointer text-xs">Also save every chapter as its own file</Label>
        </div>
      )}
    </div>
  );
}
