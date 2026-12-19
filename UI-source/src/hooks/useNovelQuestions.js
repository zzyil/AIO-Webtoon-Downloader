// ============================================================
// The questions downloads have left open: a site has a longer version of a novel's
// volume, and only the user may put it in place of the one in the library (decision of
// 2026-12-19; novels/run.py _ask).
//
// The core reads them from disk (electronAPI.novelQuestions,
// aio_core/library/questions.py), so they outlive the app. This hook asks at the start and
// after every run, hides what was answered until its run is over, opens the dialog for what
// is new, and has the host light the app up in the taskbar.
//
// Used once, by App.jsx; shown by components/novels/NovelQuestions.jsx.
// ============================================================

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { answerRecipe, questionKey } from "@/lib/novel";

const api = () => (typeof window !== "undefined" ? window.electronAPI : undefined);

// The folders whose answers wait in the queue or are carried out right now
// (aio_core/recipe.py novel_display_args `answers`).
function answering(queue, active) {
  const live = Object.values(active || {}).filter((d) => d.status === "running");
  return [...(queue || []), ...live].filter((d) => d.args?.novel?.answers).map((d) => d.args.seriesDir).sort().join("\n");
}

export function useNovelQuestions({ queue, activeDownloads, onStart }) {
  const [found, setFound] = useState([]);
  const [answered, setAnswered] = useState(() => new Set()); // folders, until their run is over
  const [open, setOpen] = useState(false);
  const seen = useRef(new Set()); // keys the dialog has already come up for

  const load = useCallback(async () => {
    if (!api()?.novelQuestions) return;
    try {
      const list = await api().novelQuestions();
      if (Array.isArray(list)) setFound(list);
    } catch (err) {
      console.error("Failed to read the open questions:", err); // the next run asks again
    }
  }, []);

  useEffect(() => {
    load();
    const subs = [
      api()?.onDownloadComplete?.(() => load()),
      api()?.onCoreState?.((m) => m?.state === "ready" && load()),
      api()?.onResync?.(() => load()),
    ];
    return () => subs.forEach((off) => off?.());
  }, [load]);

  const busy = answering(queue, activeDownloads);
  const before = useRef("");
  useEffect(() => {
    const now = new Set(busy.split("\n"));
    const over = before.current.split("\n").filter((f) => f && !now.has(f));
    before.current = busy;
    if (!over.length) return;
    // Read first: the list at hand still has what was just answered.
    load().then(() => setAnswered((was) => new Set([...was].filter((f) => !over.includes(f)))));
  }, [busy, load]);

  const questions = useMemo(() => {
    const hidden = new Set([...answered, ...busy.split("\n")]);
    return found.filter((q) => !hidden.has(q.folderPath));
  }, [found, answered, busy]);

  useEffect(() => {
    const fresh = questions.flatMap((q) => q.asks.map((a) => questionKey(q, a))).filter((k) => !seen.current.has(k));
    if (!fresh.length) return;
    fresh.forEach((k) => seen.current.add(k));
    setOpen(true);
    api()?.requestAttention?.().catch(() => {}); // desktop only; nothing happens when the window is in front
  }, [questions]);

  // answers: Map of folderPath -> {uid: "replace" | "keep"}. One local run per novel. What
  // was not answered in it comes back once that run is over.
  const answer = useCallback(async (answers) => {
    for (const q of found) {
      const said = answers.get(q.folderPath);
      if (!said || !Object.keys(said).length) continue;
      setAnswered((was) => new Set(was).add(q.folderPath));
      try {
        await onStart(q.url, { recipe: answerRecipe({ ...q, answers: said }) });
      } catch (err) {
        console.error("The answer could not be queued:", err);
        setAnswered((was) => new Set([...was].filter((f) => f !== q.folderPath)));
      }
    }
  }, [found, onStart]);

  return { questions, open: open && questions.length > 0, show: useCallback(() => setOpen(true), []), hide: useCallback(() => setOpen(false), []), answer };
}
