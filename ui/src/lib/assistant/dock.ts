/**
 * The assistant docked beside the page on wide screens: whether it is
 * open (remembered), and which chat or draft it shows (not remembered --
 * a reload starts at the chat list, with the dock still open).
 */

import { atom } from "jotai";

import type { AssistantView } from "@/lib/assistant/url";
import type { DraftStarter } from "@/lib/assistant/starters";
import { userAtomWithStorage } from "@/lib/user-storage";

export const assistantDockOpenAtom = userAtomWithStorage<boolean>("mv.assistant-dock-open", false);

export const assistantDockViewAtom = atom<AssistantView>({ kind: "none" });

/** Where a chat started from `draft` opens: the dock on a wide screen
 * (the page under it, and the mail in it, stay put), the Assistant page
 * otherwise. */
export function launchTarget(wide: boolean, draft: DraftStarter): { kind: "dock"; view: AssistantView } | { kind: "page" } {
  return wide ? { kind: "dock", view: { kind: "draft", draft } } : { kind: "page" };
}

/** What the dock shows when it is opened from its toggle: whatever it
 * showed last, and with nothing yet, a question about the mail open on the
 * page. */
export function viewOnOpen(current: AssistantView, openMailId: string | null): AssistantView {
  if (current.kind !== "none" || !openMailId) return current;
  return { kind: "draft", draft: { kind: "mail", messageId: openMailId, intent: "ask" } };
}
