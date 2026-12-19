// ============================================================
// The novels of a search (SearchTab): one row per story, its sites side by side, as the
// comics' candidates are. The order is the engine's and stays as it is (novels/search.py
// _arrange); the rows are lib/novel.js novelRows. Rows whose titles do not fit the search
// wait in a closed list at the end.
//
// props: novels (the payload's hits, not empty), query, linked (the query is a link to
// this one novel), onOpen(hit)
// ============================================================

import React, { useEffect, useId, useMemo, useState } from "react";
import { ChevronDown } from "lucide-react";
import { Badge, Button } from "@/components/ui/primitives";
import { cn } from "@/lib/utils";
import { novelRows, sourcesText } from "@/lib/novel";
import NovelCard from "./NovelCard";

export default function NovelResults({ novels, query, linked, onOpen }) {
  const { main, loose } = useMemo(() => novelRows(novels), [novels]);
  const [open, setOpen] = useState(false);
  useEffect(() => setOpen(false), [novels]); // another search
  const id = useId();
  return (
    <section className="space-y-4 animate-slide-up" aria-label="Novels">
      <div className="break-words">
        <span className="text-sm font-semibold">{main.length ? `${main.length} novel${main.length === 1 ? "" : "s"}` : "No close match"}</span>
        <span className="ml-2 text-xs text-muted-foreground">{linked ? "from your link" : `for "${query}"`}</span>
      </div>
      <Rows rows={main} onOpen={onOpen} />
      {loose.length > 0 && (
        <div className="space-y-4">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="-ml-2 gap-1.5 px-2 text-xs text-muted-foreground"
            aria-expanded={open}
            aria-controls={id}
            onClick={() => setOpen(!open)}
          >
            <ChevronDown className={cn("h-3.5 w-3.5 transition-transform", !open && "-rotate-90")} />
            Looser matches ({loose.length})
          </Button>
          <div id={id} hidden={!open}>{open && <Rows rows={loose} onOpen={onOpen} />}</div>
        </div>
      )}
    </section>
  );
}

function Rows({ rows, onOpen }) {
  return (
    <div className="space-y-6">
      {rows.map((r, i) => {
        const first = (key) => r.hits.find((h) => (Array.isArray(h[key]) ? h[key].length : h[key]))?.[key];
        const facts = [sourcesText(r.hits), first("authors")?.join(", "), first("year")].filter(Boolean).join(" · ");
        return (
          <article key={`${r.hits[0].site} ${r.hits[0].url} ${i}`} className="space-y-2" aria-label={r.title}>
            <div>
              <h3 className="line-clamp-2 break-words text-sm font-semibold leading-snug" title={r.title}>{r.title}</h3>
              <p className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-muted-foreground">
                <span className="min-w-0 break-words">{facts}</span>
                {r.light && <Badge variant="token-info" className="text-[10px]" title="The site lists whole volumes; each becomes a book of its own">Light novel</Badge>}
              </p>
            </div>
            <div className="-mx-1 flex snap-x scroll-px-1 gap-2.5 overflow-x-auto px-1 pb-2">
              {/* A site can send one entry twice: the place makes the key unique. */}
              {r.hits.map((h, n) => (
                <div key={`${h.site} ${h.url} ${n}`} className="shrink-0 snap-start">
                  <NovelCard
                    hit={h}
                    suggested={!!h.suggested && r.hits.length > 1}
                    fallbackCover={r.hits.find((x) => x !== h && x.cover)?.cover}
                    onOpen={onOpen}
                  />
                </div>
              ))}
            </div>
          </article>
        );
      })}
    </div>
  );
}
