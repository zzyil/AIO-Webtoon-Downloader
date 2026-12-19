// ============================================================
// The "Updates" block of a novel's page in the Library (LibraryTab DetailView), in
// place of the comic UpdateSection.
//
// What the last run knew comes from entry.seriesMeta.novel (novels/run.py _ledger).
// "Check for updates" reads the site's whole list, so every chapter can be picked,
// crossed out or seen as locked. What the button below that list does is lib/novel.js
// listPlan: the rule of the Updates panel's rows (rowPlan) over the whole list. Cross-outs
// go through useUpdateCheck setRowIgnored (kind "novel"), which keeps the Updates panel
// in step. "Change files" and "Finish" work on the books alone (novels/job.py local) and
// ask the site for nothing.
// ============================================================

import React, { useState } from "react";
import { AlertTriangle, BookOpen, Download, Globe, Loader2, RefreshCw } from "lucide-react";
import { Badge, Button } from "@/components/ui/primitives";
import { Dialog } from "@/components/ui/overlay";
import { askable, count, filesText, isVolumes, listNotes, listPlan, localRecipe, novelFiles, novelRecipe, offered, sameFiles, siteLabel } from "@/lib/novel";
import { cn } from "@/lib/utils";
import { useSiteCapabilities } from "@/lib/siteCapabilities";
import ListError from "./ListError";
import NovelFiles from "./NovelFiles";
import UnitPicker, { AskHint } from "./UnitPicker";
import { useNovelListing } from "./useNovelListing";

export default function NovelUpdates({ entry, settings, onStartDownload, onSwitchTab, onSetChaptersIgnored, onDecide }) {
  const meta = entry.seriesMeta || {};
  const block = meta.novel || {};
  const { status, listing, error, code, accepted, load, markIgnored } = useNovelListing();
  const [off, setOff] = useState(() => new Set()); // unticked, of what is offered
  const [on, setOn] = useState(() => new Set()); // ticked, of what is only asked for by name (lib/novel.js askable)
  const [busy, setBusy] = useState(false);
  const [saveError, setSaveError] = useState(null);
  const [changing, setChanging] = useState(false);
  const sites = useSiteCapabilities();

  if (!meta.url || !meta.hid) {
    return (
      <p className="rounded-lg border border-border/50 bg-card/30 p-4 text-xs text-muted-foreground">
        The first download of this novel stopped before a book was saved. Resume it from the bar at the bottom, or paste its
        link in the New tab.
      </p>
    );
  }

  const form = listing?.form || block.form;
  const files = listing?.files || block.files || null;
  const units = listing?.units || [];
  const can = units.filter(offered);
  const ask = units.some(askable);
  const plan = listPlan(listing, off, on);
  const notes = listNotes(listing);
  const waiting = units.filter((u) => u.is === "waiting").length;
  const nopic = units.filter((u) => u.nopic && !u.ignored);
  const checking = status === "loading";
  const editionName = listing?.editions?.find((e) => e.id === listing.edition)?.name || block.edition_name;
  // From what the last run wrote down; a listing names the chapters themselves.
  const missing = listing ? 0 : block.missing || 0;
  const away = listing ? [] : [
    block.locked > 0 && count(block.locked, form, "locked"),
    block.empty > 0 && `${count(block.empty, form)} without text`,
  ].filter(Boolean);
  const unproven = (listing ? listing.unproven : block.unproven) || 0;

  const start = (recipe) => {
    onStartDownload(meta.url, { recipe });
    onSwitchTab("queue");
  };
  const where = { site: meta.site, folderPath: entry.folderPath, title: entry.title };
  const download = () => start(novelRecipe({ job: { units: plan.units, accept_list: accepted || undefined }, ...where, editionName }));
  const again = () => start(novelRecipe({ job: { units: nopic.map((u) => ({ uid: u.uid, sid: u.sid })), accept_list: accepted || undefined }, ...where, editionName }));
  const local = (layout) => start(localRecipe({ hid: meta.hid, layout, ...where }));

  const check = (accept) => {
    setOff(new Set());
    setOn(new Set());
    load(meta.url, { folderPath: entry.folderPath, accept });
  };

  const cross = async (uids, on) => {
    setBusy(true);
    setSaveError(null);
    const r = await onSetChaptersIgnored?.(entry.folderPath, uids, on, "novel");
    setBusy(false);
    if (r?.ok) markIgnored(uids, on);
    else setSaveError(r?.error || "The change could not be saved.");
  };

  return (
    <div className="space-y-3 rounded-lg border border-border/50 bg-card/30 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2 text-xs text-muted-foreground">
          <Globe className="h-3.5 w-3.5 shrink-0" />
          <span className="truncate" title={meta.url}>{siteLabel(meta.site, sites)}</span>
          {editionName && <><span>&middot;</span><span className="truncate">{editionName}</span></>}
          {block.ai && <Badge variant="token-warning" className="text-[10px]">AI translation</Badge>}
        </div>
        <Button
          variant="outline"
          size="sm"
          className="gap-1.5 text-xs"
          disabled={checking}
          onClick={() => check()}
        >
          {checking ? <Loader2 className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
          {checking ? "Checking…" : "Check for updates"}
        </Button>
      </div>

      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        <BookOpen className="h-3.5 w-3.5" />
        {/* No `files`: a library entry written before they were kept there. */}
        <span>{entry.noBook ? "No book yet" : files ? filesText(files, form) : "Check for updates to see how it is cut into files"}</span>
        {!entry.noBook && !isVolumes(form) && (
          <Button variant="ghost" size="sm" className="h-7 px-2 text-xs" onClick={() => setChanging(true)}>Change files…</Button>
        )}
      </div>

      {block.asks?.length > 0 && onDecide && (
        <div className="flex items-center justify-between gap-2 rounded-md border border-warning/30 bg-warning/[.08] px-3 py-2 text-xs">
          <span>The site has a longer version of {count(block.asks.length, form)}. Yours {block.asks.length === 1 ? "stays" : "stay"} until you choose.</span>
          <Button variant="outline" size="sm" className="h-7 shrink-0 text-xs" onClick={onDecide}>Choose…</Button>
        </div>
      )}
      {unproven > 0 && (
        <Warn>{count(unproven, form)} in your book {unproven === 1 ? "is" : "are"} unproven: nothing shows that the text belongs there.</Warn>
      )}
      {missing > 0 && <Warn>{count(missing, form)} could not be downloaded last time. Check for updates to get {missing === 1 ? "it" : "them"}.</Warn>}
      {away.length > 0 && <p className="text-xs text-muted-foreground">At the last download the site had {away.join(" and ")}.</p>}
      {saveError && <p className="text-xs text-destructive">{saveError}</p>}
      {error && <ListError error={error} code={code} accepted={accepted} onRetry={() => check()} onAccept={() => check(true)} />}
      {status === "comic" && <p className="text-xs text-destructive">The link of this novel does not lead to a novel any more.</p>}

      {listing && (
        <div className="space-y-2">
          {listing.busy ? (
            <p className="text-xs text-muted-foreground">A download of this novel is running.</p>
          ) : status === "error" ? (
            <p className="text-xs text-muted-foreground">This is still the list of the check before.</p>
          ) : can.length > 0 ? (
            <p className="text-xs font-semibold text-orange-600 dark:text-orange-400">{count(can.length, form)} to download</p>
          ) : waiting > 0 || listing.unfinished ? (
            <p className="text-xs font-semibold text-orange-600 dark:text-orange-400">Downloaded chapters are waiting to go into the book</p>
          ) : (
            <p className={cn("text-xs", notes.facts.length ? "text-muted-foreground" : "text-success")}>
              {notes.facts.length ? notes.none : "Nothing new on the site"}
            </p>
          )}
          <p className="text-[11px] text-muted-foreground">
            {[
              `${count(listing.units_total, form)} on the site`,
              `${listing.held.toLocaleString("en-US")} in your book`,
              waiting > 0 && `${waiting} waiting for the book`,
              ...notes.facts,
            ].filter(Boolean).join(" · ")}
          </p>
          {listing.remarks?.map((r) => <p key={r} className="text-[11px] text-muted-foreground">{r}</p>)}
          {ask && <AskHint />}
          {nopic.length > 0 && !listing.busy && (
            <div className="flex items-center justify-between gap-2 text-xs text-warn-fg">
              <span>{count(nopic.length, form)} in your book {nopic.length === 1 ? "is" : "are"} without some pictures.</span>
              <Button variant="outline" size="sm" className="h-7 shrink-0 text-xs" disabled={status !== "ready"} onClick={again}>Try the pictures again</Button>
            </div>
          )}
          <UnitPicker units={units} off={off} onOff={setOff} on={on} onOn={setOn} onCross={cross} busy={busy || checking} />
          {!listing.busy && (can.length > 0 || plan.count > 0 || plan.finish) && (
            <Button
              size="sm"
              className="w-full gap-1.5 text-xs"
              disabled={status !== "ready" || !(plan.count > 0 || plan.finish)}
              onClick={() => (plan.finish ? local() : download())}
            >
              <Download className="h-3 w-3" />
              {plan.finish ? "Finish the book" : plan.count === 0 ? "Tick chapters to download" : `Download ${count(plan.count, form)}`}
            </Button>
          )}
        </div>
      )}

      {changing && (
        <ChangeFiles before={files} settings={settings} form={form} onClose={() => setChanging(false)} onApply={local} />
      )}
    </div>
  );
}

function ChangeFiles({ before, settings, form, onClose, onApply }) {
  const [files, setFiles] = useState(() => ({ ...novelFiles(settings), ...before }));
  return (
    <Dialog
      open
      onClose={onClose}
      width={600}
      title="Change files"
      description="Rearranges this novel's books. Nothing is downloaded, and your own edits stay."
      footer={
        <>
          <Button variant="outline" size="sm" onClick={onClose}>Cancel</Button>
          <Button size="sm" disabled={sameFiles(files, before)} onClick={() => onApply(files)}>Rearrange</Button>
        </>
      }
    >
      <NovelFiles value={files} form={form} onChange={setFiles} idPrefix="novel-change" />
      <p className="mt-3 text-[11px] text-muted-foreground">
        The present files are replaced by others, so a reader app may lose your place.
      </p>
    </Dialog>
  );
}

function Warn({ children }) {
  return (
    <p className="flex items-start gap-2 rounded-md border border-warning/30 bg-warning/[.08] px-3 py-2 text-xs">
      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-warn-fg" /> <span>{children}</span>
    </p>
  );
}
