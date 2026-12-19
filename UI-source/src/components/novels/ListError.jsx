// ============================================================
// Why a novel's chapter list could not be read, with what can be done about it.
// Used by NovelDialog and NovelUpdates; state from useNovelListing. `error` is the
// engine's own sentence and always shown.
// ============================================================

import React from "react";
import { AlertTriangle, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/primitives";

// `onAccept` is offered once: an EMPTY list is refused even then (novels/identity.py
// sync), and asking again would never end. "novel_list_moved" (the chapters of the list
// are not the ones the book has in those places) has no such button on purpose: to accept
// it would put chapters under wrong names, so nothing changes until the site does.
export default function ListError({ error, code, accepted, onRetry, onAccept }) {
  return (
    <div className="space-y-2">
      <p className="flex items-start gap-2 text-xs text-destructive">
        <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" /> <span>{error}</span>
      </p>
      <div className="flex flex-wrap gap-2">
        <Button type="button" variant="outline" size="sm" className="h-7 gap-1.5 text-xs" onClick={onRetry}>
          <RefreshCw className="h-3 w-3" /> Try again
        </Button>
        {code === "novel_list_shrank" && !accepted && (
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-7 text-xs"
            title="Chapters in your book stay there"
            onClick={onAccept}
          >
            The site really has this few now
          </Button>
        )}
      </div>
    </div>
  );
}
