/**
 * A chat's transcript as this browser holds it: a window of items ending at
 * the newest one, kept current from three sources that may overlap and
 * arrive in any order -- the newest page, catch-up reads (`since_version`)
 * and live `assistant.item` events. Every item carries the chat's change
 * counter from when it was last written, so whichever copy has the higher
 * `version` is the current one, and the order of arrival never matters.
 */

import type { ChatItem, ItemAnswerRequest, ItemsPage, KnownChatItem, SendIdentity } from "@/types/assistant";

export const KNOWN_ITEM_KINDS: ReadonlySet<string> = new Set<KnownChatItem["kind"]>([
  "user_message", "assistant_text", "activity", "receipt", "confirmation", "send_preview",
  "rule_proposal", "secret_request", "connection_test", "summary_divider", "notice",
]);

/** Whether this client knows how to draw the item; anything else is drawn
 * as its `fallback_text`. */
export function isKnownItem(item: ChatItem): item is KnownChatItem {
  return KNOWN_ITEM_KINDS.has(item.kind);
}

export interface TranscriptWindow {
  /** In transcript order (`seq`), always ending at the newest item. */
  items: ChatItem[];
  /** The chat version this window is complete up to: a catch-up asks for
   * what changed after it. Live events do not move it, so items missed
   * between two events are still found by the next catch-up. */
  version: number;
  /** Whether older items exist that are not loaded. */
  hasOlder: boolean;
}

function bySeq(a: ChatItem, b: ChatItem): number {
  return a.seq - b.seq;
}

export function windowFromNewest(page: ItemsPage): TranscriptWindow {
  return { items: [...page.items].sort(bySeq), version: page.version, hasOlder: !!page.has_more };
}

/**
 * The window with `incoming` folded in: an item already held is replaced
 * unless the held copy has a higher version; a new item is inserted in
 * transcript order. A new item older than the window's first one, while
 * older items are not loaded, is left out -- it belongs to the part that
 * paging back will bring, and inserting it would join two runs that are
 * not contiguous. Returns the same window when nothing changed.
 */
export function mergeItems(window: TranscriptWindow, incoming: readonly ChatItem[]): TranscriptWindow {
  if (incoming.length === 0) return window;
  const byId = new Map(window.items.map((item) => [item.id, item]));
  const floor = window.items.length > 0 ? window.items[0].seq : null;
  let changed = false;
  for (const item of incoming) {
    const held = byId.get(item.id);
    if (held) {
      if (held.version >= item.version) continue;
    } else if (window.hasOlder && floor !== null && item.seq < floor) {
      continue;
    }
    byId.set(item.id, item);
    changed = true;
  }
  if (!changed) return window;
  return { ...window, items: [...byId.values()].sort(bySeq) };
}

/** A catch-up read folded in; the window is then complete up to its version. */
export function applyCatchUp(window: TranscriptWindow, page: ItemsPage): TranscriptWindow {
  const merged = mergeItems(window, page.items);
  const version = Math.max(window.version, page.version);
  return merged === window && version === window.version ? window : { ...merged, version };
}

/** An older page (`before_seq`) prepended. */
export function prependOlder(window: TranscriptWindow, page: ItemsPage): TranscriptWindow {
  const floor = window.items.length > 0 ? window.items[0].seq : Infinity;
  const held = new Set(window.items.map((item) => item.id));
  const older = page.items.filter((item) => item.seq < floor && !held.has(item.id));
  return {
    items: [...older, ...window.items].sort(bySeq),
    version: window.version,
    hasOlder: !!page.has_more,
  };
}

/**
 * What the end of the transcript says while a run works: null where the
 * newest item already shows the work going on (an activity line on a step
 * still running, an answer being written), and when nothing runs.
 */
export function workingLine(items: readonly ChatItem[], running: boolean): string | null {
  if (!running) return null;
  const last = items.at(-1);
  if (last && isKnownItem(last)) {
    if (last.kind === "activity" && last.state === "running") return null;
    if (last.kind === "assistant_text" && last.streaming) return null;
  }
  return "Working…";
}

/** Kinds a chat message declines while they wait (the server declines
 * them when the message arrives). */
const DECLINED_BY_MESSAGE: ReadonlySet<string> = new Set(["confirmation", "send_preview", "rule_proposal"]);

/** Whether an item is waiting for the person right now. */
export function isWaiting(item: ChatItem): boolean {
  if (!isKnownItem(item)) return false;
  switch (item.kind) {
    case "confirmation":
    case "send_preview":
    case "rule_proposal":
    case "secret_request":
      return item.state === "open";
    case "notice":
      return (item.actions?.length ?? 0) > 0 && !item.answer;
    default:
      return false;
  }
}

/** Whether sending a message now would decline something waiting. */
export function messageDeclinesWaiting(items: readonly ChatItem[]): boolean {
  return items.some((item) => DECLINED_BY_MESSAGE.has(item.kind) && isWaiting(item));
}

const DECISION_WORDS: Record<string, string> = {
  approve: "Approved",
  approve_selected: "Approved in part",
  decline: "Declined",
  accept: "Accepted",
  // The press, not the outcome: a send can still be cancelled after it.
  send: "Send pressed",
  edit: "Opened in the composer",
  keep: "Kept as a draft",
  cancel: "Cancelled",
  continue: "Continued",
  stop: "Stopped",
  message: "Declined by your message",
};

/** How a waiting item's answer reads once given: "Approved on iPhone,
 * 14:02". A decision this client has no word for reads "Answered". */
export function answerLine(
  answer: { decision: string; at: string; device?: string | null },
  formatTime: (iso: string) => string,
): string {
  const verb = DECISION_WORDS[answer.decision] ?? "Answered";
  const where = answer.device ? ` on ${answer.device}` : "";
  return `${verb}${where}, ${formatTime(answer.at)}`;
}

/** What a send preview says once it is no longer waiting. A state this
 * client has no word for reads as nothing. */
export function sendStateWords(state: string): string {
  switch (state) {
    case "sent":
      return "Sent";
    case "kept_as_draft":
      return "Kept as a draft";
    case "editing":
      return "Opened in the composer";
    case "declined":
      return "Not sent";
    case "cancelled":
      return "Sending cancelled. Nothing was sent.";
    case "expired":
      return "Not answered in time. Nothing was sent.";
    default:
      return "";
  }
}

/** A sender as a value a form control can hold: an identity's id, or the
 * empty string for an account's own address with no identity row. */
export function senderKey(sender: SendIdentity): string {
  return sender.identity_id ?? "";
}

/** The answer to a send preview. `from_identity_id` is named only for a
 * sender other than the one the card showed that has an identity; the
 * account's own address is what a send without it uses. */
export function sendAnswer(decision: string, chosenKey: string, shown: SendIdentity): ItemAnswerRequest {
  if (decision === "send" && chosenKey !== "" && chosenKey !== senderKey(shown)) {
    return { decision, from_identity_id: chosenKey };
  }
  return { decision };
}
