import React, { useState, useEffect } from "react";
import { Button, Card, Badge } from "@/components/ui/primitives";
import { X, Trash2, Clock, Loader2, RotateCw, Zap, Pause, Play, ArrowUp } from "lucide-react";
import { hasCap } from "@/lib/platform";
import { cn, formatDuration, formatEta } from "@/lib/utils";
import { filesText, localRecipe, runNotes } from "@/lib/novel";

// 1s heartbeat so the elapsed-time readout advances even while a download is
// quiet. The parent only re-renders on log/progress flushes, and those stall
// for minutes during a single slow chapter fetch — without this the clock
// would visibly freeze. Disabled when nothing is running, so an idle Queue tab
// costs zero timers.
function useElapsedTick(active) {
  const [, setTick] = useState(0);
  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => setTick((n) => n + 1), 1000);
    return () => clearInterval(t);
  }, [active]);
}

// ── Elapsed + "time left" row under the active card's progress bar ──
//
// etaMs / etaSamples are stamped per chapter tick in the ENGINE process
// (aio_core/progress.py Reducer._eta, run in aio-dl.py's --events-jsonl sink)
// and ride the existing download-progress payload. Three display states:
//   - cached prefix draining (the chapter ticks are "already processed,
//     collecting files", which take ~0ms and are deliberately NOT sampled):
//     say so in words instead of showing a number that would be fiction.
//   - exactly 2 samples — the minimum the estimator publishes at: render at
//     reduced opacity. The estimate is real, but it's young.
//   - 3+ samples, or no total chapter count at all: plain, or nothing.
//
// The transition sits on the SPAN as a whole rather than on the digits, and
// the readout is tabular-nums font-mono, so a value changing at the 100ms
// flush cadence can't strobe or reflow the row.
function TimingRow({ dl }) {
  const p = dl.progress || {};
  const elapsed = dl.startedAt ? formatDuration(Date.now() - dl.startedAt) : "";
  const eta = (p.etaSamples || 0) >= 2 && p.etaMs > 0 ? formatEta(p.etaMs) : "";
  const draining = !eta && p.chapterCached === true;

  if (!elapsed && !eta && !draining) return null;

  return (
    <div className="flex items-baseline justify-between gap-3 mt-1.5">
      <span className="text-[10px] text-muted-foreground tabular-nums font-mono">
        {elapsed}
      </span>
      <span
        className={cn(
          "text-[10px] tabular-nums font-mono transition-opacity duration-300",
          eta ? "text-foreground/75" : "text-muted-foreground",
          eta && p.etaSamples === 2 && "opacity-60",
        )}
      >
        {eta ? `~${eta} left` : draining ? "Resuming cached chapters…" : ""}
      </span>
    </div>
  );
}

function ProgressBar({ value, max, indeterminate, className }) {
  const percent = max > 0 ? Math.min(100, (value / max) * 100) : 0;
  return (
    <div className={cn("h-2 rounded-full bg-secondary overflow-hidden", className)}>
      {indeterminate ? (
        // Animated bar that slides back and forth when we don't know the total
        <div className="h-full w-1/3 rounded-full bg-primary animate-pulse" />
      ) : (
        <div
          className="h-full rounded-full bg-primary transition-all duration-500 ease-out"
          style={{ width: `${percent}%` }}
        />
      )}
    </div>
  );
}

function phaseLabel(phase) {
  const labels = {
    starting: "Starting…",
    downloading: "Downloading chapters…",
    resuming: "Resuming download…",
    retrying: "Retrying missed chapters…",
    building: "Building final file…",
    saving: "Saving output…",
    finishing: "Finishing up…",
    done: "Complete",
  };
  return labels[phase] || phase || "Preparing…";
}

// The paused banner's sentence, by who paused (aio_core/queue.py set_paused
// reason). "android-timeout" is the tablet's 6-hour foreground-service limit.
function pausedText(reason) {
  if (reason === "android-timeout") return "Paused by Android's 6-hour limit for background downloads.";
  return "Queue paused. Nothing starts until you resume; new downloads wait in the queue.";
}

// "Vol." for a --download-volumes run, "Ch." otherwise. itemKind is stamped
// on progress by the app core (aio_core/queue.py QueueModel.records).
function itemAbbr(dl) {
  return dl?.progress?.itemKind === "volume" ? "Vol." : "Ch.";
}

const isNovel = (dl) => dl?.progress?.itemKind === "novel" || !!dl?.args?.novel;

// args.novel (aio_core/recipe.py novel_display_args): {local, units, layout, edition, answers}.
function NovelBadges({ novel }) {
  if (!novel) return null;
  const chip = (text) => <Badge variant="secondary" className="max-w-[24rem]"><span className="truncate">{text}</span></Badge>;
  return (
    <>
      {chip("Novel")}
      {novel.local && chip(novel.layout ? `Files: ${filesText(novel.layout)}` : novel.answers ? "Your choice of versions" : "Finish the book")}
      {novel.edition && chip(novel.edition)}
      {novel.units != null && chip(`${novel.units} chosen`)}
    </>
  );
}

// What a finished novel run left undone. A book that was open in another program
// keeps its chapters downloaded beside it; Finish puts them in without the site.
function NovelOutcome({ dl, onFinish }) {
  const [sent, setSent] = useState(false);
  const p = dl.progress || {};
  const notes = runNotes(p);
  const open = p.openFiles || [];
  if (!notes.length && !open.length) return null;
  return (
    <div className="mt-1.5 space-y-1 text-xs text-warn-fg">
      {notes.map((n) => <p key={n}>{n}</p>)}
      {open.length > 0 && (
        <div className="flex items-center gap-2">
          <p className="min-w-0 flex-1">
            {open.length === 1 ? `"${open[0]}" is` : `${open.length} books are`} open in another program. Close
            {open.length === 1 ? " it" : " them"}, then finish: nothing is downloaded again.
          </p>
          <Button variant="outline" size="sm" className="h-7 shrink-0 text-xs" disabled={sent} onClick={() => { setSent(true); onFinish(dl); }}>
            {p.novel?.waiting ? `Put ${p.novel.waiting} in the book` : "Finish"}
          </Button>
        </div>
      )}
    </div>
  );
}

export default function QueueTab({
  activeDownloads,
  queue,
  currentDownloadId,
  onCancel,
  onRemoveFromQueue,
  onStartQueuedNow,
  onClearCompleted,
  paused,
  pausedReason,
  onSetPaused,
  onStartDownload,
  onRetry,
}) {
  const [pauseBusy, setPauseBusy] = useState(false);
  const alongside = hasCap("startAlongside"); // false on Android: one download at a time
  const togglePaused = async () => {
    setPauseBusy(true);
    try {
      await onSetPaused?.(!paused);
    } catch (err) {
      console.error("Could not change the queue's pause:", err);
    } finally {
      setPauseBusy(false);
    }
  };
  const finishNovel = (dl) => onStartDownload?.(Array.isArray(dl.url) ? dl.url[0] : dl.url, {
    recipe: localRecipe({ hid: dl.progress.hid, folderPath: dl.args?.seriesDir, title: dl.progress.title }),
  });

  const running = [];
  const completed = [];

  for (const [id, dl] of Object.entries(activeDownloads || {})) {
    if (dl.status === "running") {
      running.push({ id, ...dl });
    } else {
      completed.push({ id, ...dl });
    }
  }

  useElapsedTick(running.length > 0);

  return (
    <div className="flex flex-col h-full">
      <div className="flex-1 min-h-0 overflow-y-auto px-5 py-4 space-y-4">
      {/* Active Downloads, with the queue-wide Pause / Resume */}
      <div>
        <div className="flex items-center justify-between mb-3">
          <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
            Active Downloads
          </h3>
          {onSetPaused && (
            <Button
              variant="outline"
              size="sm"
              className="h-7 text-xs gap-1"
              disabled={pauseBusy}
              onClick={togglePaused}
              title={paused
                ? "Resume the queue; stopped downloads continue where they left off"
                : "Stop the running downloads and start nothing until you resume; they continue where they left off"}
            >
              {paused ? <Play className="w-3 h-3" /> : <Pause className="w-3 h-3" />}
              {paused ? "Resume queue" : "Pause queue"}
            </Button>
          )}
        </div>

        {paused && (
          <Card className="p-3 mb-3 border-warning/30 bg-warning/[.08] flex items-center gap-2 text-sm">
            <Pause className="w-4 h-4 text-warn-fg shrink-0" />
            <span className="flex-1">{pausedText(pausedReason)}</span>
          </Card>
        )}

        {running.length === 0 && (queue || []).length === 0 && !paused && (
          <Card className="p-6 text-center text-sm text-muted-foreground">
            <p>No active downloads</p>
            <p className="text-xs mt-1">Start a new download from the New tab</p>
          </Card>
        )}

        {running.map((dl) => (
          <Card key={dl.id} className="p-4 mb-2 animate-slide-up">
            <div className="flex items-start justify-between mb-2">
              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-2">
                  {dl.pausing
                    ? <Pause className="w-4 h-4 text-warn-fg shrink-0" />
                    : <Loader2 className="w-4 h-4 animate-spin text-primary shrink-0" />}
                  <span className="font-semibold text-sm truncate">
                    {dl.progress?.title || dl.displayUrl || dl.url || "Downloading…"}
                  </span>
                  {/* Show "Batch ×3" badge for multi-URL downloads */}
                  {Array.isArray(dl.url) && dl.url.length > 1 && (
                    <Badge variant="secondary" className="text-[10px] shrink-0">
                      Batch ×{dl.url.length}
                    </Badge>
                  )}
                </div>
                <p className="text-xs text-muted-foreground mt-1">
                  {dl.pausing ? "Pausing… it goes back to the head of the queue" : phaseLabel(dl.progress?.phase)}
                  {/* Batch progress: "2/5 completed" from the Python coordinator */}
                  {dl.progress?.batchCurrent > 0 && dl.progress?.batchTotal > 0 && (
                    <span className="ml-1">
                      — {dl.progress.batchCurrent}/{dl.progress.batchTotal} titles done
                    </span>
                  )}
                  {/* Chapter progress for non-batch or within batch */}
                  {dl.progress?.processedChapters > 0 && !dl.progress?.batchCurrent && (
                    <span className="ml-1">
                      {dl.progress.totalChapters > 0
                        ? `— ${isNovel(dl) ? "" : `${itemAbbr(dl)} `}${dl.progress.processedChapters}/${dl.progress.totalChapters}`
                        : `— ${dl.progress.processedChapters} ${itemAbbr(dl).toLowerCase()} processed`}
                    </span>
                  )}
                  {/* Show current chapter number */}
                  {/* A novel's chapters have names, not numbers. */}
                  {isNovel(dl) && dl.progress?.chapterLabel && <span className="ml-1">· {dl.progress.chapterLabel}</span>}
                  {dl.progress?.currentChapter > 0 && !dl.progress?.processedChapters && !isNovel(dl) && (
                    <span className="ml-1">— {itemAbbr(dl)} {dl.progress.currentChapter}</span>
                  )}
                </p>
              </div>
              {/* No Stop while pausing: the host already stops it, and a second
                  kill would not reach the core (runs-host.js _cancel kills once).
                  Remove the queued resume job instead once it is back. */}
              {!dl.pausing && (
                <div className="flex gap-1 ml-2">
                  <Button variant="ghost" size="icon" onClick={() => onCancel(dl.id)} title="Stop download">
                    <X className="w-4 h-4" />
                  </Button>
                </div>
              )}
            </div>

            {/* Progress bar — determinate if we know total, indeterminate otherwise */}
            {dl.progress?.processedChapters > 0 ? (
              <ProgressBar
                value={dl.progress.processedChapters}
                max={dl.progress.totalChapters || 0}
                indeterminate={!dl.progress.totalChapters}
              />
            ) : dl.progress?.phase && dl.progress.phase !== "starting" ? (
              <ProgressBar indeterminate />
            ) : null}

            <TimingRow dl={dl} />

            <div className="flex gap-1.5 mt-2 flex-wrap">
              {dl.args?.format && <Badge variant="secondary">{dl.args.format.toUpperCase()}</Badge>}
              {dl.args?.quality && <Badge variant="secondary">Q{dl.args.quality}</Badge>}
              <NovelBadges novel={dl.args?.novel} />
              {dl.progress?.itemKind === "volume"
                ? <Badge variant="secondary">Volumes</Badge>
                : dl.args?.keepChapters && <Badge variant="secondary">Chapters</Badge>}
            </div>
          </Card>
        ))}
      </div>

      {/* Queued Downloads */}
      {(queue || []).length > 0 && (
        <div>
          <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground mb-3">
            Queued ({(queue || []).length})
          </h3>
          {(queue || []).map((item) => {
            // Resume jobs (type:"resume") and fresh downloads share the queue;
            // distinguish them at a glance with icon + a "Resume" badge.
            const isResume = item.type === "resume";
            const TypeIcon = isResume ? RotateCw : Clock;
            return (
              <Card key={item.id} className="p-3 mb-2 border-dashed animate-slide-up">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2 min-w-0">
                    <TypeIcon className="w-4 h-4 text-muted-foreground shrink-0" />
                    <span className="text-sm truncate text-muted-foreground">
                      {item.displayUrl || item.url}
                    </span>
                  </div>
                  {/* Right cluster: promote-to-parallel ("start alongside") + remove */}
                  <div className="flex items-center gap-1 shrink-0">
                    {/* Android runs one download at a time (caps.startAlongside false): the same
                        call only moves the item to the front (aio_core/queue.py start_now). */}
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-7 text-xs gap-1 transition-all active:scale-[0.97]"
                      onClick={() => onStartQueuedNow?.(item.id)}
                      title={alongside
                        ? "Start now, in parallel with the current download"
                        : "Start next, after the current download"}
                    >
                      {alongside ? <Zap className="w-3 h-3" /> : <ArrowUp className="w-3 h-3" />}
                      {alongside ? "Start alongside" : "Move to front"}
                    </Button>
                    <Button
                      variant="ghost"
                      size="icon"
                      className="h-7 w-7"
                      onClick={() => onRemoveFromQueue(item.id)}
                      title="Remove from queue"
                    >
                      <X className="w-4 h-4" />
                    </Button>
                  </div>
                </div>
                <div className="flex gap-1.5 mt-1.5 ml-6 flex-wrap">
                  {isResume && <Badge variant="default">Resume</Badge>}
                  {/* Stopped by Pause queue (aio_core/queue.py _requeue_paused). */}
                  {/* item.paused outlives the pause (aio_core/queue.py: it is the
                      requeue insert point); the badge is for a paused queue only. */}
                  {paused && item.paused && <Badge variant="token-warning">Paused</Badge>}
                  {/* Carried over from the previous session (the core's
                      queue snapshot, aio_core/resumable.py restore_items). Badged so the
                      auto-start on launch isn't mysterious; the dashed border
                      echoes the queued card's own, tying "not yet started" to
                      "carried over". */}
                  {item.restored && (
                    <Badge variant="secondary" className="border-dashed">
                      Restored
                    </Badge>
                  )}
                  {isResume && item.cachedChapters > 0 && (
                    <Badge variant="secondary">{item.cachedChapters} ch cached</Badge>
                  )}
                  {isResume
                    ? item.format && <Badge variant="secondary">{item.format.toUpperCase()}</Badge>
                    : item.args?.format && <Badge variant="secondary">{item.args.format.toUpperCase()}</Badge>}
                  {item.args?.quality && <Badge variant="secondary">Q{item.args.quality}</Badge>}
                  <NovelBadges novel={item.args?.novel} />
                </div>
              </Card>
            );
          })}
        </div>
      )}

      {/* Completed / Failed */}
      {completed.length > 0 && (
        <div>
          <div className="flex items-center justify-between mb-3">
            <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
              Recent
            </h3>
            <Button variant="ghost" size="sm" onClick={onClearCompleted}>
              <Trash2 className="w-3 h-3 mr-1" />
              Clear
            </Button>
          </div>
          {completed.map((dl) => (
            <Card
              key={dl.id}
              className={cn(
                "p-3 mb-2",
                dl.status === "completed" && "border-green-500/20",
                dl.status === "failed" && "border-red-500/20",
                dl.status === "cancelled" && "border-yellow-500/20"
              )}
            >
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2 min-w-0">
                  <span className={cn("text-sm", dl.status === "completed" && "text-green-600 dark:text-green-400")}>
                    {dl.status === "completed" ? "✓" : dl.status === "failed" ? "✗" : "⏸"}
                  </span>
                  <span className="text-sm font-medium truncate">
                    {dl.progress?.title || dl.displayUrl || dl.url || "Download"}
                  </span>
                  <Badge
                    variant={dl.status === "completed" ? "success" : dl.status === "failed" ? "destructive" : "warning"}
                  >
                    {dl.status}
                  </Badge>
                </div>
                {dl.result?.duration && (
                  <span className="text-xs text-muted-foreground">{formatDuration(dl.result.duration)}</span>
                )}
              </div>
              {/* A known engine refusal (e.g. "no volumes") in plain words;
                  set by aio_core/progress.py (FAILURE_TEXT). */}
              {dl.status === "failed" && (dl.result?.failureReason || dl.progress?.failureReason) && (
                <p className="text-xs text-destructive mt-1">
                  {dl.result?.failureReason || dl.progress?.failureReason}
                </p>
              )}
              {dl.result?.canRetry && onRetry && (
                <Button variant="outline" size="sm" className="mt-1.5 h-7 text-xs" onClick={() => onRetry(dl.id)}>Retry</Button>
              )}
              <NovelOutcome dl={dl} onFinish={finishNovel} />
            </Card>
          ))}
        </div>
      )}
      </div>
    </div>
  );
}
