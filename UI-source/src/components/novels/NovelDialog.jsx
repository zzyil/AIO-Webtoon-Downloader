// ============================================================
// Download options of one novel link: translation, files, chapters.
//
// Opened by a novel search result (SearchTab) and by Start on a pasted link of a
// site that also has novels (DownloadTab). The link is read first, and until the
// answer is here nothing starts: the first download settles the translation and the
// files. "Start now" takes the app's choices instead (user decision 2026-12-18). A
// link that turns out to be a comic (a "novel" of scanned pages) goes back to the
// caller (onComic); without onComic the dialog says so and offers onStartNow, whose
// recipe must therefore suit both.
//
// props: url, title?, settings, onClose(), onQueue(url, recipe), onStartNow(),
// onComic?(). Mounted only while open.
// ============================================================

import React, { useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, Download, Loader2 } from "lucide-react";
import { Badge, Button, Checkbox } from "@/components/ui/primitives";
import { Dialog } from "@/components/ui/overlay";
import { cn } from "@/lib/utils";
import { count, filesText, jobUnits, novelFiles, novelRecipe, offered } from "@/lib/novel";
import ListError from "./ListError";
import NovelFiles from "./NovelFiles";
import UnitPicker from "./UnitPicker";
import { useNovelListing } from "./useNovelListing";

export default function NovelDialog({ url, title, settings, onClose, onQueue, onStartNow, onComic }) {
  const { status, listing, error, code, accepted, load } = useNovelListing();
  const [edition, setEdition] = useState(null); // asked for; null = the engine's pick
  const [chosenFiles, setFiles] = useState(null); // null = not touched
  const [off, setOff] = useState(() => new Set());
  const [picking, setPicking] = useState(false);
  const [discard, setDiscard] = useState(false);

  useEffect(() => {
    load(url);
  }, [load, url]);
  const comic = status === "comic" && !onComic;
  const told = useRef(false);
  useEffect(() => {
    if (status !== "comic" || told.current) return;
    told.current = true;
    onComic?.();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [status]);

  const choose = (id) => {
    setEdition(id);
    setOff(new Set());
    setDiscard(false);
    load(url, { edition: id });
  };

  const units = useMemo(() => listing?.units || [], [listing]);
  const can = useMemo(() => units.filter(offered), [units]);
  const form = listing?.form;
  const shown = edition ?? listing?.edition;
  const other = !!listing && listing.saved_edition != null && listing.saved_edition !== shown;
  const fixed = other && listing.fixed === "text";
  const waits = other && listing.fixed === "waiting";
  // The layout is settled once a book has text; before that, an earlier run's choice is
  // only where the choosing starts.
  const saved = !!listing?.files && listing.fixed === "text";
  const files = chosenFiles ?? { ...novelFiles(settings), ...listing?.files };
  const picked = can.filter((u) => !off.has(u.uid)).length;
  const waiting = units.filter((u) => u.is === "waiting").length;
  const locked = units.filter((u) => u.is === "locked").length;
  const finishing = can.length === 0 && waiting > 0;
  const nameOf = (id) => listing?.editions.find((e) => e.id === id)?.name || "another translation";
  const ready = status === "ready" && !fixed && (!waits || discard) && !listing.busy && (picked > 0 || finishing);

  const queue = () => {
    onQueue(url, novelRecipe({
      job: {
        edition: listing.edition,
        units: jobUnits(units, off),
        layout: saved ? undefined : files,
        discard: waits || undefined,
        accept_list: accepted || undefined,
      },
      site: listing.site,
      folderPath: listing.folder,
      title: listing.title,
      editionName: nameOf(listing.edition),
    }));
  };

  return (
    <Dialog
      open
      onClose={onClose}
      width={660}
      title={listing?.title || title || "Novel"}
      description={listing ? [listing.authors?.join(", "), listing.site, listing.status].filter(Boolean).join(" · ") : url}
      footer={
        <>
          {status !== "ready" && status !== "comic" && !listing && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="mr-auto"
              title="Takes the translation with the most chapters and the files from Settings"
              onClick={onStartNow}
            >
              Start now without choosing
            </Button>
          )}
          <Button type="button" variant="outline" size="sm" onClick={onClose}>Cancel</Button>
          <Button type="button" size="sm" className="gap-1.5" disabled={!ready && !comic} onClick={comic ? onStartNow : queue}>
            <Download className="h-3.5 w-3.5" />
            {comic ? "Download as a comic" : status !== "ready" ? "Download" : finishing ? `Put ${count(waiting, form)} in the book` : `Download ${count(picked, form)}`}
          </Button>
        </>
      }
    >
      {status === "error" && (
        <div className="pb-3">
          <ListError
            error={error}
            code={code}
            accepted={accepted}
            onRetry={() => load(url, { edition })}
            onAccept={() => load(url, { edition, accept: true })}
          />
        </div>
      )}
      {comic && (
        <p className="py-4 text-sm">
          The site lists this as a novel, but its chapters are pictures of pages, not text. It can be downloaded like a comic,
          with your comic settings.
        </p>
      )}
      {!listing && !comic && status !== "error" && (
        <div className="flex flex-col items-center gap-2 py-10 text-xs text-muted-foreground" role="status">
          <Loader2 className="h-5 w-5 animate-spin" />
          Reading the chapter list…
          <span className="max-w-sm text-center text-[11px]">
            The first download settles the translation, so you choose it before anything starts.
          </span>
        </div>
      )}
      {listing && (
        <div className={cn("space-y-5", status === "loading" && "opacity-60")} aria-busy={status === "loading"}>
          {listing.busy && <Note>A download of this novel is running. Wait for it to end.</Note>}

          <section>
            <Head>Translation</Head>
            <div role="radiogroup" aria-label="Translation" className="space-y-1.5">
              {listing.editions.map((e) => (
                <button
                  key={e.id}
                  type="button"
                  role="radio"
                  aria-checked={e.id === shown}
                  disabled={status === "loading"}
                  onClick={() => e.id !== shown && choose(e.id)}
                  className={cn(
                    "flex w-full items-center gap-2 rounded-md border px-3 py-2 text-left text-xs transition-colors",
                    e.id === shown ? "border-primary bg-primary/10" : "border-border hover:border-primary/40 hover:bg-accent/40"
                  )}
                >
                  <span className="min-w-0 flex-1">
                    <span className="flex items-center gap-1.5">
                      <span className="truncate font-semibold">{e.name}</span>
                      {e.ai && <Badge variant="token-warning" className="text-[10px]">AI translation</Badge>}
                      {e.id === listing.saved_edition && <Badge variant="token-muted" className="text-[10px]">yours</Badge>}
                    </span>
                    <span className="block truncate text-[11px] text-muted-foreground" title={`${e.first}\n${e.last}`}>
                      {e.count > 1 ? `${e.first} – ${e.last}` : e.first}
                    </span>
                  </span>
                  <span className="shrink-0 font-mono tabular-nums text-muted-foreground">{count(e.count, form)}</span>
                </button>
              ))}
            </div>
            {fixed && (
              <Note>
                This novel is saved in {nameOf(listing.saved_edition)}, and a novel keeps one translation. To start over in
                this one, delete the novel in the Library first.
              </Note>
            )}
            {waits && (
              <div className="mt-2 flex items-start gap-2 text-xs">
                <Checkbox id="novel-discard" checked={discard} onCheckedChange={(v) => setDiscard(!!v)} />
                <label htmlFor="novel-discard" className="cursor-pointer">
                  Throw away the chapters already downloaded from {nameOf(listing.saved_edition)}. They are not in a book yet,
                  and a novel keeps one translation.
                </label>
              </div>
            )}
            {listing.editions.length > 1 && !other && (
              <p className="mt-1.5 text-[11px] text-muted-foreground">
                A novel is saved in one translation. Chapters that only another group has are not added.
              </p>
            )}
          </section>

          <section>
            <Head>Files</Head>
            {saved ? (
              <p className="text-xs text-muted-foreground">{filesText(listing.files, form)}. Change it on the novel's page in the Library.</p>
            ) : (
              <NovelFiles value={files} form={form} onChange={setFiles} idPrefix="novel-dialog" />
            )}
          </section>

          <section>
            <div className="mb-1.5 flex items-center justify-between gap-2">
              <Head flush>{form === "light_novel" ? "Volumes" : "Chapters"}</Head>
              {can.length > 0 && (
                <Button type="button" variant="ghost" size="sm" className="h-7 text-xs" aria-expanded={picking} onClick={() => setPicking(!picking)}>
                  {picking ? "Hide the list" : "Choose…"}
                </Button>
              )}
            </div>
            <p className="text-xs text-muted-foreground">
              {[
                can.length === 0
                  ? waiting > 0 ? "Nothing new on the site" : "Everything the site offers is in your book"
                  : picked === can.length
                  ? `All ${count(can.length, form, listing.held > 0 ? "missing" : "")}`
                  : `${picked.toLocaleString("en-US")} of ${count(can.length, form)}`,
                listing.held > 0 && `${listing.held.toLocaleString("en-US")} in your book`,
                waiting > 0 && `${waiting.toLocaleString("en-US")} downloaded, not in a book yet`,
                locked > 0 && `${locked.toLocaleString("en-US")} locked on the site`,
              ].filter(Boolean).join(" · ")}
            </p>
            {picking && <div className="mt-2"><UnitPicker units={units} off={off} onOff={setOff} /></div>}
          </section>

          <p className="text-[11px] text-muted-foreground">
            Novels are saved as EPUB. Tsundoku and e-book readers show them; Komikku cannot show the text.
          </p>
        </div>
      )}
    </Dialog>
  );
}

function Head({ children, flush }) {
  return <h3 className={cn("text-xs font-semibold uppercase tracking-wider text-muted-foreground", !flush && "mb-1.5")}>{children}</h3>;
}

function Note({ children }) {
  return (
    <p className="mt-2 flex items-start gap-2 rounded-md border border-warning/30 bg-warning/[.08] px-3 py-2 text-xs">
      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-warn-fg" /> <span>{children}</span>
    </p>
  );
}
