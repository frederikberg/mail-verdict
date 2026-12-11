/** Renaming and deleting a chat, from its header or its row. */

import { useCallback, useSyncExternalStore } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { writeChatRow } from "@/hooks/use-assistant";
import { useToast } from "@/hooks/use-toast";
import { api } from "@/lib/api";
import { applyChatDeletedEvent, assistantKeys } from "@/lib/assistant/cache";
import {
  holdDelete,
  pendingDeleteSnapshot,
  showAssistantView,
  subscribePendingDeletes,
} from "@/lib/assistant/navigation";

/** How long a deleted chat can be taken back before the delete is sent. */
const UNDO_MS = 6000;

export function usePendingDeletes(): ReadonlySet<string> {
  return useSyncExternalStore(subscribePendingDeletes, pendingDeleteSnapshot, pendingDeleteSnapshot);
}

export function useChatActions() {
  const qc = useQueryClient();
  const { push, dismiss } = useToast();

  const rename = useCallback(
    async (chatId: string, title: string): Promise<boolean> => {
      try {
        writeChatRow(qc, await api.assistant.rename(chatId, title));
        return true;
      } catch (err) {
        push(`Could not rename: ${err instanceof Error ? err.message : "unknown error"}`, "error");
        return false;
      }
    },
    [qc, push],
  );

  /** Hides the chat at once and deletes it once the Undo window passes.
   * Leaves the chat's own page first when it is the open one. */
  const remove = useCallback(
    (chatId: string, isOpen: boolean) => {
      if (isOpen) showAssistantView({ kind: "none" }, "replace");
      let toastId = "";
      const held = holdDelete(chatId, UNDO_MS, () => {
        applyChatDeletedEvent(qc, { chat_id: chatId });
        api.assistant.deleteChat(chatId).catch((err: Error) => {
          qc.invalidateQueries({ queryKey: assistantKeys.chatLists });
          push(`Could not delete the chat: ${err.message}`, "error");
        });
      });
      toastId = push("Chat deleted", "info", UNDO_MS, {
        label: "Undo",
        onClick: () => {
          held.cancel();
          dismiss(toastId);
        },
      });
    },
    [qc, push, dismiss],
  );

  return { rename, remove };
}
