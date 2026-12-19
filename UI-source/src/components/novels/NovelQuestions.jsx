// ============================================================
// "A longer version is on the site": which one to keep, volume by volume. One dialog for
// everything that is open (hooks/useNovelQuestions.js), over any tab. Nothing is ticked
// beforehand, and closing it decides nothing: the user's volume stays until "Replace" is
// chosen here. The novel's page in the Library opens it again (NovelUpdates `onDecide`).
// ============================================================

import React, { useState } from "react";
import { Button } from "@/components/ui/primitives";
import { Dialog } from "@/components/ui/overlay";
import { compareVersions } from "@/lib/novel";
import { cn } from "@/lib/utils";

const id = (q, a) => `${q.folderPath}\n${a.uid}`;

export default function NovelQuestions({ questions, onAnswer, onClose }) {
  const [said, setSaid] = useState(() => new Map()); // id -> "keep" | "replace"
  const all = questions.flatMap((q) => q.asks.map((a) => id(q, a)));
  const decided = all.filter((k) => said.has(k)).length;

  const say = (keys, what) => setSaid((was) => {
    const now = new Map(was);
    keys.forEach((k) => now.set(k, what));
    return now;
  });
  const apply = () => {
    onAnswer(new Map(questions.map((q) => [
      q.folderPath,
      Object.fromEntries(q.asks.filter((a) => said.has(id(q, a))).map((a) => [a.uid, said.get(id(q, a))])),
    ])));
    onClose();
  };

  return (
    <Dialog
      open
      onClose={onClose}
      width={600}
      title={all.length === 1 ? "A longer version is on the site" : `${all.length} longer versions are on the site`}
      description="They are already downloaded. Your volumes stay as they are until you choose to replace them."
      footer={
        <>
          <Button variant="outline" size="sm" onClick={onClose}>Decide later</Button>
          <Button size="sm" disabled={!decided} onClick={apply}>{all.length === 1 || !decided ? "Apply" : `Apply ${decided} of ${all.length}`}</Button>
        </>
      }
    >
      {all.length > 1 && (
        <div className="mb-3 flex flex-wrap gap-2">
          <Button variant="outline" size="sm" className="h-7 text-xs" onClick={() => say(all, "keep")}>Keep all of mine</Button>
          <Button variant="outline" size="sm" className="h-7 text-xs" onClick={() => say(all, "replace")}>Replace all</Button>
        </div>
      )}
      <div className="space-y-4">
        {questions.map((q) => (
          <section key={q.folderPath} aria-label={q.title} className="space-y-2">
            <h3 className="text-xs font-semibold">{q.title}</h3>
            {q.asks.map((a) => (
              <Volume key={a.uid} ask={a} value={said.get(id(q, a))} onSay={(what) => say([id(q, a)], what)} />
            ))}
          </section>
        ))}
      </div>
    </Dialog>
  );
}

function Volume({ ask, value, onSay }) {
  const { rows, lost } = compareVersions(ask);
  const choice = (what, text) => (
    <Button
      variant={value === what ? "default" : "outline"}
      size="sm"
      className="h-8 flex-1 text-xs"
      aria-pressed={value === what}
      aria-label={`${text}: ${ask.label}`}
      onClick={() => onSay(what)}
    >
      {text}
    </Button>
  );
  return (
    <div className="space-y-2 rounded-lg border bg-background/40 p-3">
      <p className="break-words text-xs font-medium">{ask.label}</p>
      <table className="w-full text-[11px]">
        <thead className="text-left text-muted-foreground">
          <tr><th className="font-normal"><span className="sr-only">What</span></th><th className="w-1/4 text-right font-normal">Yours</th><th className="w-1/4 text-right font-normal">The site's</th></tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.what}>
              <th scope="row" className="py-0.5 text-left font-normal text-muted-foreground">{r.what}</th>
              <td className="py-0.5 text-right font-mono">{r.ours}</td>
              <td className={cn("py-0.5 text-right font-mono", r.less && "font-semibold text-warn-fg")}>{r.theirs}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {lost && <p className="text-[11px] text-warn-fg">{lost}</p>}
      <div className="flex gap-2">{choice("keep", "Keep mine")}{choice("replace", "Replace")}</div>
    </div>
  );
}
