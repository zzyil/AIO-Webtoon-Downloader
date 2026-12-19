// ============================================================
// One site's entry of a novel in the search results (novels/search.py Hit), shaped like
// the comics' SearchSourceCard. Not that component: its rating is about picture quality,
// which a novel does not have. Here stand the engine's reasons for and against the entry
// (why, lacks) and what its text probe found.
//
// `suggested`: show the badge; NovelResults decides. `fallbackCover`: another entry's.
// ============================================================

import React, { useEffect, useState } from "react";
import { AlertTriangle, BookOpen, Check, Download, Minus } from "lucide-react";
import { Badge, Button } from "@/components/ui/primitives";
import { coverUrl } from "@/lib/fileUrl";
import { cn } from "@/lib/utils";
import { count, hitNotes, probeNote } from "@/lib/novel";

export default function NovelCard({ hit, suggested, fallbackCover, onOpen }) {
  const covers = [hit.cover, fallbackCover].filter(Boolean);
  const [broken, setBroken] = useState(0); // how many of them did not load
  useEffect(() => setBroken(0), [hit.cover, fallbackCover]);
  const cover = covers[broken];
  const { why, lacks } = hitNotes(hit);
  const probe = probeNote(hit.probe);
  const site = hit.label || hit.site;
  const facts = [hit.count > 0 && count(hit.count, hit.form), hit.status].filter(Boolean).join(" · ");
  return (
    <div
      className={cn(
        "flex h-full w-[168px] flex-col overflow-hidden rounded-md border bg-card transition-colors hover:border-primary/40",
        suggested && "border-primary/60"
      )}
    >
      <div
        className="relative flex aspect-[3/4] shrink-0 items-center justify-center overflow-hidden bg-muted"
        title={[hit.title, ...(hit.alt_titles || [])].join("\n")}
      >
        {cover ? (
          <img src={coverUrl(cover)} alt="" loading="lazy" onError={() => setBroken((n) => n + 1)} className="h-full w-full object-cover" />
        ) : (
          <BookOpen className="h-10 w-10 text-muted-foreground/40" />
        )}
        {suggested && (
          <span className="absolute left-1.5 top-1.5 rounded-full bg-primary px-2 py-px text-[10px] font-medium leading-4 text-primary-foreground shadow-sm">
            Suggested
          </span>
        )}
      </div>

      <div className="flex flex-1 flex-col gap-1.5 px-2.5 py-2">
        <div>
          <p className="truncate text-xs font-semibold" title={site}>{site}</p>
          {facts && <p className="text-[11px] leading-tight text-muted-foreground" title="In the translation that has the most">{facts}</p>}
        </div>
        {hit.ai && <div><Badge variant="token-warning" className="text-[10px]">AI translation</Badge></div>}
        {probe && <Probe {...probe} />}
        {why.length + lacks.length > 0 && (
          <ul className="space-y-0.5 text-[11px] leading-tight">
            {why.map((t) => <Reason key={t} icon={Check} tone="text-success">{t}</Reason>)}
            {lacks.map((t) => <Reason key={t} icon={Minus} tone="text-muted-foreground">{t}</Reason>)}
          </ul>
        )}
        <Button
          size="sm"
          className="mt-auto h-7 w-full shrink-0 gap-1 text-[11px]"
          aria-label={`Download ${hit.title} from ${site}${hit.ai ? ", AI translation" : ""}`}
          onClick={() => onOpen(hit)}
        >
          <Download className="h-3 w-3" /> Download
        </Button>
      </div>
    </div>
  );
}

function Reason({ icon: Icon, tone, children }) {
  return (
    <li className="flex items-start gap-1 text-muted-foreground">
      <Icon className={cn("mt-px h-3 w-3 shrink-0", tone)} aria-hidden="true" /> <span>{children}</span>
    </li>
  );
}

function Probe({ text, tone, title }) {
  if (tone === "warning") {
    return (
      <p title={title} className="flex items-start gap-1 rounded border border-warning/30 bg-warning/[.12] px-1.5 py-1 text-[11px] font-medium leading-tight text-warn-fg">
        <AlertTriangle className="mt-px h-3 w-3 shrink-0" aria-hidden="true" /> <span>{text}</span>
      </p>
    );
  }
  return (
    <p title={title} className="flex items-start gap-1 text-[11px] leading-tight text-muted-foreground">
      {tone === "good" && <Check className="mt-px h-3 w-3 shrink-0 text-success" aria-hidden="true" />} <span>{text}</span>
    </p>
  );
}
