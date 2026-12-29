/** Queries and writes of the assistant: its state, the chat list, one chat
 * and its transcript, the person's notes, and the admin's per-user view. */

import { useCallback, useMemo, useRef } from "react";
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";

import { api } from "@/lib/api";
import { aiProviderKeys } from "@/hooks/use-ai-providers";
import { assistantKeys } from "@/lib/assistant/cache";
import {
  applyCatchUp,
  mergeItems,
  prependOlder,
  windowFromNewest,
  type TranscriptWindow,
} from "@/lib/assistant/items";
import type { AdminAssistantUserUpdate, AssistantNotesUpdate, ChatItem, ChatSummary } from "@/types/assistant";

/** Items asked for when a chat is opened, and per page back. */
const PAGE_SIZE = 100;
/** Changes asked for in one catch-up; more than this reads the newest page
 * afresh instead. */
const CATCH_UP_LIMIT = 500;

export function useAssistantState(options: { enabled?: boolean } = {}) {
  return useQuery({
    queryKey: assistantKeys.state,
    queryFn: () => api.assistant.state(),
    staleTime: 60_000,
    // The sidebar and every assistant screen read it: a mount reads it again
    // only once it is stale. Every chat event does too (lib/assistant/cache.ts).
    refetchOnMount: true,
    retry: false,
    enabled: options.enabled ?? true,
  });
}

/** The chat list, newest activity first; `q` filters by title on the
 * server. Rows a live event moved to the top can come back on a later
 * page, so the flattened list keeps each chat once. */
export function useChatList(q: string) {
  const query = useInfiniteQuery({
    queryKey: assistantKeys.chats(q),
    queryFn: ({ pageParam }) => api.assistant.chats({ q: q || undefined, cursor: pageParam ?? undefined }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor ?? null,
    staleTime: 30_000,
  });
  const chats = useMemo(() => {
    const seen = new Set<string>();
    const out: ChatSummary[] = [];
    for (const page of query.data?.pages ?? []) {
      for (const chat of page.chats) {
        if (seen.has(chat.id)) continue;
        seen.add(chat.id);
        out.push(chat);
      }
    }
    return out;
  }, [query.data]);
  return { chats, query };
}

export function useChat(chatId: string | null) {
  return useQuery({
    queryKey: assistantKeys.chat(chatId ?? ""),
    queryFn: () => api.assistant.chat(chatId!),
    enabled: !!chatId,
    staleTime: 30_000,
  });
}

/** Reads what changed since the window's version, or the newest page when
 * nothing is held. The window is read again after the request: live events
 * may have merged items into it meanwhile. */
async function readTranscript(qc: QueryClient, chatId: string, signal: AbortSignal): Promise<TranscriptWindow> {
  const key = assistantKeys.items(chatId);
  const held = qc.getQueryData<TranscriptWindow>(key);
  if (!held) return windowFromNewest(await api.assistant.items(chatId, { limit: PAGE_SIZE }, signal));
  const page = await api.assistant.items(chatId, { since_version: held.version, limit: CATCH_UP_LIMIT }, signal);
  if (page.has_more) return windowFromNewest(await api.assistant.items(chatId, { limit: PAGE_SIZE }, signal));
  return applyCatchUp(qc.getQueryData<TranscriptWindow>(key) ?? held, page);
}

export function useTranscript(chatId: string | null) {
  const qc = useQueryClient();
  const query = useQuery({
    queryKey: assistantKeys.items(chatId ?? ""),
    queryFn: ({ signal }) => readTranscript(qc, chatId!, signal),
    enabled: !!chatId,
    // Live events keep it current; a catch-up on focus or remount is cheap.
    staleTime: 0,
    gcTime: 5 * 60_000,
  });

  const loadingOlderRef = useRef(false);
  const loadOlder = useCallback(async () => {
    if (!chatId || loadingOlderRef.current) return;
    const key = assistantKeys.items(chatId);
    const held = qc.getQueryData<TranscriptWindow>(key);
    if (!held?.hasOlder || held.items.length === 0) return;
    loadingOlderRef.current = true;
    try {
      const page = await api.assistant.items(chatId, { before_seq: held.items[0].seq, limit: PAGE_SIZE });
      qc.setQueryData<TranscriptWindow>(key, (w) => (w ? prependOlder(w, page) : w));
    } finally {
      loadingOlderRef.current = false;
    }
  }, [chatId, qc]);

  return { window: query.data, isLoading: query.isLoading, error: query.error, loadOlder };
}

/** An item the server answered with written into its chat's window. */
export function writeItem(qc: QueryClient, chatId: string, item: ChatItem): void {
  qc.setQueryData<TranscriptWindow>(assistantKeys.items(chatId), (w) => (w ? mergeItems(w, [item]) : w));
}

/** A row the server answered with written into the list and the detail. */
export function writeChatRow(qc: QueryClient, chat: ChatSummary): void {
  qc.setQueryData(assistantKeys.chat(chat.id), (detail: object | undefined) =>
    detail ? { ...detail, ...chat } : detail,
  );
  qc.invalidateQueries({ queryKey: assistantKeys.chatLists });
}

export function useItemDetails(chatId: string, itemId: string, enabled: boolean) {
  return useQuery({
    queryKey: assistantKeys.details(itemId),
    queryFn: () => api.assistant.details(chatId, itemId),
    enabled,
    staleTime: 60_000,
  });
}

export function useAssistantNotes() {
  return useQuery({
    queryKey: assistantKeys.notes,
    queryFn: () => api.assistant.notes(),
    staleTime: 60_000,
  });
}

export function useSaveAssistantNotes() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (update: AssistantNotesUpdate) => api.assistant.saveNotes(update),
    onSuccess: (notes) => qc.setQueryData(assistantKeys.notes, notes),
  });
}

export function useAdminAssistantUsers(options: { enabled?: boolean } = {}) {
  return useQuery({
    queryKey: assistantKeys.adminUsers,
    queryFn: () => api.assistant.adminUsers(),
    staleTime: 30_000,
    enabled: options.enabled ?? true,
    retry: false,
  });
}

export function useUpdateAdminAssistantUser() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ userId, data }: { userId: string; data: AdminAssistantUserUpdate }) =>
      api.assistant.updateAdminUser(userId, data),
    onSuccess: () => qc.invalidateQueries({ queryKey: assistantKeys.adminUsers }),
  });
}

/** Store or remove the person's own Anthropic key; the assistant's state
 * (allowance, key status) is read again after either, and so is whether the
 * provider still has to be asked about, which an own key makes needless. */
export function useOwnAssistantKey() {
  const qc = useQueryClient();
  const refresh = () => {
    void qc.invalidateQueries({ queryKey: aiProviderKeys.all });
    return qc.invalidateQueries({ queryKey: assistantKeys.state });
  };
  const save = useMutation({ mutationFn: (key: string) => api.assistant.saveOwnKey(key), onSuccess: refresh });
  const clear = useMutation({ mutationFn: () => api.assistant.clearOwnKey(), onSuccess: refresh });
  return { save, clear };
}
