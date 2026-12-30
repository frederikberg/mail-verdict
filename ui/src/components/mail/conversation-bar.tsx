"use client";

import { useEffect, useRef, type RefObject } from "react";
import { Archive, Trash2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import type { MailActionInput } from "@/hooks/use-mail-intents";
import { useFolders } from "@/hooks/use-folders";
import { extractSenderName } from "@/lib/format";
import type { MessageDetail } from "@/types/api";

/**
 * Above a conversation of several mails: which of them is open, since the
 * reader's buttons act on that one, and the two actions for all of it. Those
 * are offered where they do more than the buttons: several of its mails lie in
 * the open one's folder, which is what the server takes along.
 */
export function ConversationBar({
  messages,
  primary,
  onAct,
}: {
  /** Oldest first. */
  messages: readonly MessageDetail[];
  primary: MessageDetail;
  onAct: (input: MailActionInput) => void;
}) {
  const { data: folders } = useFolders(primary.account_id);
  if (messages.length < 2) return null;
  const beside = messages.filter((m) => m.folder_id === primary.folder_id && !m.is_glacier);
  const isInTrash = folders?.find((f) => f.id === primary.folder_id)?.special_use === "trash";
  const act = (action: "archive" | "trash") =>
    onAct({
      accountId: primary.account_id,
      // The row that stands for the conversation in the list.
      mailIds: [beside[beside.length - 1].id],
      action, bulk: true, expandThreads: true,
      // A reply that comes in later is not swept along.
      shownThrough: beside.map((m) => m.mirrored_at).filter((at) => !!at).sort().at(-1) ?? undefined,
    });
  return (
    <div
      data-slot="conversation-bar"
      className="flex flex-wrap items-center gap-x-2 gap-y-1 border-b bg-muted/40 px-4 py-1 text-xs text-muted-foreground"
    >
      <span className="min-w-40 flex-1">
        Open: <span className="font-medium text-foreground">{extractSenderName(primary.from_addr)}</span> · {messages.length}{" "}
        mails. The buttons act on the open one.
      </span>
      {beside.length > 1 && !isInTrash && !primary.is_glacier && (
        <span className="flex flex-wrap gap-1">
          <Button variant="ghost" size="sm" className="h-7 px-2 text-xs" onClick={() => act("archive")}>
            <Archive className="mr-1 h-3.5 w-3.5" />
            Archive conversation
          </Button>
          <Button variant="ghost" size="sm" className="h-7 px-2 text-xs" onClick={() => act("trash")}>
            <Trash2 className="mr-1 h-3.5 w-3.5" />
            Delete conversation
          </Button>
        </span>
      )}
    </div>
  );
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
