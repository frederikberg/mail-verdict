/** Pressing an item's buttons: answering a waiting item and undoing
 * receipt rows. Each guards against a second press synchronously, before
 * any render could disable the button. */

import { useCallback, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { writeItem } from "@/hooks/use-assistant";
import { useToast } from "@/hooks/use-toast";
import { api, ApiError } from "@/lib/api";
import { assistantKeys } from "@/lib/assistant/cache";
import type { ItemAnswerRequest } from "@/types/assistant";

export function useItemAnswer(chatId: string | null, itemId: string) {
  const qc = useQueryClient();
  const { push } = useToast();
  const busyRef = useRef(false);
  const [pending, setPending] = useState<string | null>(null);

  const answer = useCallback(
    async (request: ItemAnswerRequest): Promise<boolean> => {
      if (!chatId || busyRef.current) return false;
      busyRef.current = true;
      setPending(request.decision);
      try {
        writeItem(qc, chatId, await api.assistant.answer(chatId, itemId, request));
        return true;
      } catch (err) {
        if (err instanceof ApiError && err.status === 409) {
          // Answered already, from here or another device: the item as it
          // is now comes with the next catch-up.
          qc.invalidateQueries({ queryKey: assistantKeys.items(chatId) });
          push("This was already answered.", "info");
        } else {
          push(`Could not answer: ${err instanceof Error ? err.message : "unknown error"}`, "error");
        }
        return false;
      } finally {
        busyRef.current = false;
        setPending(null);
      }
    },
    [chatId, itemId, qc, push],
  );

  return { answer, pending };
}

export function useReceiptUndo(chatId: string | null, itemId: string) {
  const qc = useQueryClient();
  const { push } = useToast();
  const busyRef = useRef(false);
  const [pendingRow, setPendingRow] = useState<string | null>(null);

  const undo = useCallback(
    async (rowId: string) => {
      if (!chatId || busyRef.current) return;
      busyRef.current = true;
      setPendingRow(rowId);
      try {
        writeItem(qc, chatId, await api.assistant.undo(chatId, itemId, [rowId]));
      } catch (err) {
        qc.invalidateQueries({ queryKey: assistantKeys.items(chatId) });
        push(`Could not undo: ${err instanceof Error ? err.message : "unknown error"}`, "error");
      } finally {
        busyRef.current = false;
        setPendingRow(null);
      }
    },
    [chatId, itemId, qc, push],
  );

  return { undo, pendingRow };
}
