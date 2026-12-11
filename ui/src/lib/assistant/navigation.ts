/**
 * The one writer of the Assistant page's address while on it. A change of
 * chat is a same-page URL change, written through the history API, which
 * Next keeps `useSearchParams` in step with without fetching the page
 * again; coming from another page is an ordinary router navigation to
 * `assistantHref`.
 *
 * The data argument is `null`, never `window.history.state`: a state
 * carrying Next's `__NA` marker makes Next treat the write as its own and
 * leave `useSearchParams` where it was, so the address would change and
 * the screen would not.
 */

import { assistantHref, type AssistantView } from "@/lib/assistant/url";

export function showAssistantView(view: AssistantView, mode: "push" | "replace" = "push"): void {
  const href = assistantHref(view);
  if (mode === "replace") window.history.replaceState(null, "", href);
  else window.history.pushState(null, "", href);
}

/** Chats deleted in this browser whose request still waits out the Undo
 * window: hidden from every list until it is sent or taken back. */
const pendingDeletes = new Map<string, ReturnType<typeof setTimeout>>();
const listeners = new Set<() => void>();

export function isPendingDelete(chatId: string): boolean {
  return pendingDeletes.has(chatId);
}

export function subscribePendingDeletes(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

let snapshot: ReadonlySet<string> = new Set();
export function pendingDeleteSnapshot(): ReadonlySet<string> {
  return snapshot;
}

function changed() {
  snapshot = new Set(pendingDeletes.keys());
  for (const l of listeners) l();
}

/** Holds a delete for `delayMs`, then runs `send`; `cancel` takes it back. */
export function holdDelete(chatId: string, delayMs: number, send: () => void): { cancel: () => void } {
  const timer = setTimeout(() => {
    // `send` takes the row out of the lists first, so it does not show
    // again for the moment between here and the server's answer.
    send();
    pendingDeletes.delete(chatId);
    changed();
  }, delayMs);
  pendingDeletes.set(chatId, timer);
  changed();
  return {
    cancel: () => {
      const held = pendingDeletes.get(chatId);
      if (held === undefined) return;
      clearTimeout(held);
      pendingDeletes.delete(chatId);
      changed();
    },
  };
}
