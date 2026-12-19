// The app core's banner, above every tab (App.jsx): says when the engine is
// starting slowly, restarting, or down, and offers the one way back.
// State and Retry: hooks/useCoreStatus.js (read its header: the sources differ
// per platform). Nothing shows while the core is up, nor during the first
// second of a start (a normal boot is ready in about a second, plan §16.2).
//
// Android: a boot that hangs holds the host's call thread for up to the core's
// boot limit (aio_core/transport_inproc.py BOOT_ADOPT_TIMEOUT_S), so after
// SLOW_START_MS the banner offers the restart early instead of making the user
// wait out the limit. Desktop never shows "starting" at launch (main opens the
// window only after the core is up; a failed launch is main's error box).

import React, { useEffect, useState } from "react";
import { AlertTriangle, Loader2, RotateCw } from "lucide-react";
import { Button, Card } from "@/components/ui/primitives";
import { useCoreStatus } from "@/hooks/useCoreStatus";

const SHOW_AFTER_MS = 1000;
const SLOW_START_MS = 30000;

export default function CoreStatusBanner() {
  const core = useCoreStatus();
  const android = window.electronAPI?.platform?.name === "android";
  const [elapsed, setElapsed] = useState(0);

  // A clock only while a start is pending: decides when the banner shows and
  // when the early restart is offered.
  useEffect(() => {
    if (core.state !== "checking") {
      setElapsed(0);
      return undefined;
    }
    const t0 = Date.now();
    const id = setInterval(() => setElapsed(Date.now() - t0), 500);
    return () => clearInterval(id);
  }, [core.state]);

  if (core.state === "ready") return null;
  if (core.state === "checking" && elapsed < SHOW_AFTER_MS) return null;

  const retryLabel = android ? "Restart app" : "Retry";
  const failed = core.state === "failed";
  const slow = core.state === "checking" && elapsed >= SLOW_START_MS;
  // A long reason (desktop adds the core's last output lines) shows its first
  // line; the rest is one tap away.
  const [headline, ...details] = (core.error || "").split("\n");

  return (
    <Card
      role="status"
      className={
        failed
          ? "mx-4 mt-3 p-3 border-destructive/30 bg-destructive/[.08] flex items-start gap-3 text-sm"
          : "mx-4 mt-3 p-3 border-info/30 bg-info/[.08] flex items-start gap-3 text-sm"
      }
    >
      {failed ? (
        <AlertTriangle className="w-4 h-4 mt-0.5 text-destructive shrink-0" />
      ) : (
        <Loader2 className="w-4 h-4 mt-0.5 text-info shrink-0 animate-spin motion-reduce:animate-none" />
      )}
      <div className="flex-1 min-w-0">
        {failed && (
          <>
            <p>
              The download engine is not running, so downloads, the library and search are unavailable.
            </p>
            <p className="mt-1 text-xs text-muted-foreground break-words">{headline}</p>
            {details.length > 0 && (
              <details className="mt-1 text-xs text-muted-foreground">
                <summary className="cursor-pointer select-none">Details</summary>
                <pre className="mt-1 max-h-40 overflow-auto whitespace-pre-wrap log-text text-[11px]">{details.join("\n")}</pre>
              </details>
            )}
          </>
        )}
        {core.state === "restarting" && <p>{android ? "Restarting the app…" : "Restarting the download engine…"}</p>}
        {core.state === "checking" && (
          <p>
            Starting the download engine…
            {slow && " This is taking unusually long."}
          </p>
        )}
      </div>
      {(failed || (slow && android)) && (
        <Button size="sm" variant={failed ? "default" : "outline"} onClick={core.retry} className="shrink-0 gap-1.5">
          <RotateCw className="w-3.5 h-3.5" />
          {retryLabel}
        </Button>
      )}
    </Card>
  );
}
