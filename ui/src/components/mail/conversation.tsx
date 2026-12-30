"use client";

/** What the reader does with a conversation rather than with one mail of it. */

import { useEffect, useRef, type RefObject } from "react";
import { Archive, Trash2 } from "lucide-react";

import type { ReaderAction } from "@/components/mail/reader-toolbar";
import type { MailActionInput } from "@/hooks/use-mail-intents";
import type { MessageDetail } from "@/types/api";

/**
 * Archive and delete for the whole conversation, beside the buttons that act on
 * the open mail alone. Offered where they do more than those: several of its
 * mails lie in the open one's folder, which is what the server takes along.
 */
export function conversationActions(
  /** Oldest first. */
  messages: readonly MessageDetail[],
  primary: MessageDetail,
  isInTrash: boolean,
  onAct: (input: MailActionInput) => void,
): ReaderAction[] {
  const beside = messages.filter((m) => m.folder_id === primary.folder_id && !m.is_glacier);
  if (beside.length < 2 || isInTrash || primary.is_glacier) return [];
  const act = (action: "archive" | "trash") =>
    onAct({
      accountId: primary.account_id,
      // The row that stands for the conversation in the list.
      mailIds: [beside[beside.length - 1].id],
      action, bulk: true, expandThreads: true,
      // A reply that comes in later is not swept along.
      shownThrough: beside.map((m) => m.mirrored_at).filter((at) => !!at).sort().at(-1) ?? undefined,
    });
  return [
    {
      key: "archive-conversation", label: "Archive conversation",
      icon: <Archive className="h-4 w-4" />, onClick: () => act("archive"),
    },
    {
      key: "trash-conversation", label: "Delete conversation",
      icon: <Trash2 className="h-4 w-4" />, onClick: () => act("trash"),
    },
  ];
}

/** So long a mail has to stand on the screen to count as read. */
const SEEN_MS = 600;

/**
 * Calls `onSeen` for each mail of `ids` once it was in front of the person: all
 * of it, or as much as half the pane. Once per visit, so that a mail marked
 * unread elsewhere stays so while it stands there.
 */
export function useSeenOnScreen(
  container: RefObject<HTMLElement | null>,
  visit: string | null,
  ids: readonly string[],
  onSeen: (id: string) => void,
): void {
  const seen = useRef<{ visit: string | null; ids: Set<string> }>({ visit: null, ids: new Set() });
  const latest = useRef(onSeen);
  latest.current = onSeen;
  const key = ids.join(" ");
  useEffect(() => {
    if (seen.current.visit !== visit) seen.current = { visit, ids: new Set() };
    const root = container.current;
    if (!root || !key) return;
    const timers = new Map<string, ReturnType<typeof setTimeout>>();
    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          const id = (entry.target as HTMLElement).dataset.messageId!;
          const pane = entry.rootBounds?.height ?? root.clientHeight;
          const isShown =
            entry.isIntersecting &&
            (entry.intersectionRatio >= 0.99 || entry.intersectionRect.height >= pane / 2);
          if (!isShown) {
            clearTimeout(timers.get(id));
            timers.delete(id);
          } else if (!timers.has(id) && !seen.current.ids.has(id)) {
            timers.set(id, setTimeout(() => {
              timers.delete(id);
              if (document.visibilityState !== "visible") return;
              seen.current.ids.add(id);
              latest.current(id);
            }, SEEN_MS));
          }
        }
      },
      { root, threshold: Array.from({ length: 101 }, (_, i) => i / 100) },
    );
    for (const id of key.split(" ")) {
      const element = root.querySelector(`[data-message-id="${CSS.escape(id)}"]`);
      if (element) observer.observe(element);
    }
    return () => {
      observer.disconnect();
      for (const timer of timers.values()) clearTimeout(timer);
    };
  }, [container, visit, key]);
}
