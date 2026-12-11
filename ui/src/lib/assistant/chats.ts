/**
 * The chat list as rows: grouped by when each chat last moved, kept in
 * order as `assistant.chat` events change rows, and the words for what a
 * row's state means.
 */

import type { ChatSummary } from "@/types/assistant";

export interface ChatGroup {
  label: string;
  chats: ChatSummary[];
}

function startOfDay(date: Date): number {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
}

/** Today, This week (the six days before), Earlier -- in local time. */
export function groupChats(chats: readonly ChatSummary[], now: Date): ChatGroup[] {
  const today = startOfDay(now);
  const weekStart = today - 6 * 24 * 60 * 60 * 1000;
  const groups: ChatGroup[] = [
    { label: "Today", chats: [] },
    { label: "This week", chats: [] },
    { label: "Earlier", chats: [] },
  ];
  for (const chat of chats) {
    const at = new Date(chat.updated_at).getTime();
    groups[at >= today ? 0 : at >= weekStart ? 1 : 2].chats.push(chat);
  }
  return groups.filter((group) => group.chats.length > 0);
}

function newestFirst(a: ChatSummary, b: ChatSummary): number {
  return b.updated_at.localeCompare(a.updated_at) || b.id.localeCompare(a.id);
}

/** The list with `chat` in it once, at its place by last activity. A row
 * event older than the row already held (by `version`) changes nothing. */
export function upsertChat(chats: readonly ChatSummary[], chat: ChatSummary): ChatSummary[] {
  const held = chats.find((c) => c.id === chat.id);
  if (held && held.version > chat.version) return chats as ChatSummary[];
  return [...chats.filter((c) => c.id !== chat.id), chat].sort(newestFirst);
}

export function removeChat(chats: readonly ChatSummary[], chatId: string): ChatSummary[] {
  return chats.filter((c) => c.id !== chatId);
}

/** Whether a row change can move the count of chats waiting for the
 * person -- the dot on the sidebar entry. */
export function changesWaitingCount(before: ChatSummary | undefined, after: ChatSummary): boolean {
  return (before?.status === "waiting") !== (after.status === "waiting");
}

/** How a chat started, in words, for the icon's label. */
export function starterLabel(kind: string): string {
  switch (kind) {
    case "setup_mail":
    case "setup_dav":
    case "fix_account":
      return "Account setup";
    case "rule":
      return "Rule";
    case "mail":
      return "About a mail";
    default:
      return "Chat";
  }
}
