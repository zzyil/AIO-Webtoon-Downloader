// ============================================================
// One novel in the search results (novels/search.py Hit). Not a SearchSourceCard:
// that one is about picture quality, which a novel does not have.
// ============================================================

import React, { useState } from "react";
import { BookOpen, Download } from "lucide-react";
import { Badge, Button } from "@/components/ui/primitives";
import { coverUrl } from "@/lib/fileUrl";
import { count, isVolumes } from "@/lib/novel";

export default function NovelCard({ hit, onOpen }) {
  const [broken, setBroken] = useState(false);
  return (
    <div className="flex gap-3 rounded-lg border bg-card p-2.5">
      <div className="flex h-24 w-16 shrink-0 items-center justify-center overflow-hidden rounded bg-muted">
        {hit.cover && !broken ? (
          <img src={coverUrl(hit.cover)} alt="" loading="lazy" onError={() => setBroken(true)} className="h-full w-full object-cover" />
        ) : (
          <BookOpen className="h-5 w-5 text-muted-foreground/50" />
        )}
      </div>
      <div className="flex min-w-0 flex-1 flex-col">
        <h4 className="line-clamp-2 text-xs font-semibold leading-tight" title={[hit.title, ...(hit.alt_titles || [])].join("\n")}>
          {hit.title}
        </h4>
        <p className="mt-0.5 truncate text-[11px] text-muted-foreground">{[hit.authors?.join(", "), hit.year].filter(Boolean).join(" · ")}</p>
        <div className="mt-1 flex flex-wrap gap-1">
          {hit.count > 0 && (
            <Badge variant="token-muted" className="text-[10px]" title="In the translation that has the most">{count(hit.count, hit.form)}</Badge>
          )}
          {isVolumes(hit.form) && <Badge variant="token-info" className="text-[10px]">Light novel</Badge>}
          {hit.ai && <Badge variant="token-warning" className="text-[10px]">AI translation</Badge>}
          {hit.status && <Badge variant="token-muted" className="text-[10px]">{hit.status}</Badge>}
        </div>
        <div className="mt-auto flex items-center justify-between gap-2 pt-1.5">
          <span className="truncate text-[11px] text-muted-foreground">{hit.site}</span>
          <Button size="sm" className="h-7 shrink-0 gap-1 px-2 text-[11px]" onClick={() => onOpen(hit)}>
            <Download className="h-3 w-3" /> Download
          </Button>
        </div>
      </div>
    </div>
  );
}
