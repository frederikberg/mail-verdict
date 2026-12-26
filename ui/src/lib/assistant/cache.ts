/**
 * Where the assistant's data lives in the query cache, and how the five
 * live events change it. Items are written straight into the open chat's
 * window (each event carries the whole item); rows straight into the chat
 * list; the rest is read again.
 */

import type { InfiniteData, QueryClient } from "@tanstack/react-query";

import type {
  AssistantChatDeletedEvent,
  AssistantChatEvent,
  AssistantItemEvent,
  AssistantSecretsEvent,
  ChatDetail,
  ChatList,
  ChatSummary,
} from "@/types/assistant";
import { removeChat, upsertChat } from "@/lib/assistant/chats";
import { mergeItems, type TranscriptWindow } from "@/lib/assistant/items";

export const assistantKeys = {
  all: ["assistant"] as const,
  state: ["assistant", "state"] as const,
  chatLists: ["assistant", "chats"] as const,
  chats: (q: string) => ["assistant", "chats", q] as const,
  chat: (chatId: string) => ["assistant", "chat", chatId] as const,
  notes: ["assistant", "notes"] as const,
  /** Outside the ["assistant"] prefix and not persisted (query-persister.ts):
   * a long chat's window grows with every item. */
  items: (chatId: string) => ["assistant-items", chatId] as const,
  details: (itemId: string) => ["assistant-items", "details", itemId] as const,
  adminUsers: ["admin", "assistant-users"] as const,
};

type ChatPages = InfiniteData<ChatList, string | null>;

/** The count of waiting chats is the server's, read again on every change
 * of a chat's row: the rows held here cannot say whether it moved, since
 * the list may not be loaded, or may have been read again already. */
function rereadState(qc: QueryClient): void {
  qc.invalidateQueries({ queryKey: assistantKeys.state });
}

/** The unfiltered list rewritten by `edit`, which sees and returns every
 * loaded row. The rows are kept together in the first page; the later
 * pages keep only their cursors, so loading more still continues where the
 * server left off. */
function editList(qc: QueryClient, edit: (all: ChatSummary[]) => ChatSummary[]): void {
  qc.setQueryData<ChatPages>(assistantKeys.chats(""), (data) => {
    if (!data || data.pages.length === 0) return data;
    const all = edit(data.pages.flatMap((p) => p.chats));
    return {
      ...data,
      pages: data.pages.map((page, i) => ({ ...page, chats: i === 0 ? all : [] })),
    };
  });
}

export function applyChatEvent(qc: QueryClient, event: AssistantChatEvent): void {
  editList(qc, (all) => upsertChat(all, event.chat));
  // A filtered list cannot tell whether the row now matches: read it again.
  qc.invalidateQueries({
    queryKey: assistantKeys.chatLists,
    predicate: (q) => q.queryKey[2] !== "",
  });
  qc.setQueryData<ChatDetail>(assistantKeys.chat(event.chat.id), (detail) =>
    detail && detail.version <= event.chat.version ? { ...detail, ...event.chat } : detail,
  );
  rereadState(qc);
}

export function applyChatDeletedEvent(qc: QueryClient, event: AssistantChatDeletedEvent): void {
  editList(qc, (all) => removeChat(all, event.chat_id));
  qc.invalidateQueries({ queryKey: assistantKeys.chatLists, predicate: (q) => q.queryKey[2] !== "" });
  qc.removeQueries({ queryKey: assistantKeys.chat(event.chat_id) });
  qc.removeQueries({ queryKey: assistantKeys.items(event.chat_id) });
  rereadState(qc);
}

/** An item written into the chat's window, if this browser holds one. A
 * chat nobody has open is read whole when it is opened. */
export function applyItemEvent(qc: QueryClient, event: AssistantItemEvent): void {
  qc.setQueryData<TranscriptWindow>(assistantKeys.items(event.chat_id), (window) =>
    window ? mergeItems(window, [event.item]) : window,
  );
}

export function applySecretsEvent(qc: QueryClient, event: AssistantSecretsEvent): void {
  qc.setQueryData<ChatDetail>(assistantKeys.chat(event.chat_id), (detail) =>
    detail ? { ...detail, secrets: event.secrets } : detail,
  );
}

export function applyNotesEvent(qc: QueryClient): void {
  qc.invalidateQueries({ queryKey: assistantKeys.notes });
}
