"use client";

/**
 * The person's chats, newest activity first, grouped by day. On a computer
 * it sits in the sidebar where Mail shows its folders; on a phone it is the
 * Assistant page itself until a chat is opened.
 */

import { memo, useEffect, useMemo, useRef, useState } from "react";
import { MoreHorizontal, Plus, Search } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { StarterIcon } from "@/components/assistant/starter-icon";
import { formatTime } from "@/components/assistant/card-parts";
import { useChatList } from "@/hooks/use-assistant";
import { useChatActions, usePendingDeletes } from "@/hooks/use-chat-actions";
import { groupChats } from "@/lib/assistant/chats";
import { plainText } from "@/lib/assistant/markdown";
import { cn } from "@/lib/utils";
import type { ChatSummary } from "@/types/assistant";

const ChatRow = memo(function ChatRow({
  chat,
  active,
  onOpen,
  onRename,
  onDelete,
}: {
  chat: ChatSummary;
  active: boolean;
  onOpen: (chatId: string) => void;
  onRename: (chat: ChatSummary) => void;
  onDelete: (chat: ChatSummary) => void;
}) {
  return (
    <div
      data-testid="assistant-chat-row"
      className={cn(
        "group/chat flex items-start gap-2 rounded-md px-2 py-1.5 text-sm hover:bg-accent",
        active && "bg-accent",
      )}
    >
      <button
        type="button"
        className="flex min-w-0 flex-1 items-start gap-2 text-left"
        aria-current={active ? "page" : undefined}
        onClick={() => onOpen(chat.id)}
      >
        <StarterIcon kind={chat.starter_kind} className="mt-0.5 h-4 w-4 text-muted-foreground" />
        <span className="flex min-w-0 flex-1 flex-col">
          <span className="flex items-baseline gap-2">
            <span className="min-w-0 flex-1 truncate font-medium">{chat.title}</span>
            <span className="shrink-0 text-xs text-muted-foreground">{formatTime(chat.updated_at)}</span>
          </span>
          <span className="flex min-w-0 items-center gap-1 text-xs text-muted-foreground">
            {chat.status === "waiting" ? (
              <span className="flex items-center gap-1 font-medium text-amber-700 dark:text-amber-400">
                <span aria-hidden className="h-1.5 w-1.5 rounded-full bg-amber-500" />
                Waiting for you
              </span>
            ) : chat.status === "running" ? (
              <span className="flex items-center gap-1">
                <span aria-hidden className="h-1.5 w-1.5 animate-pulse rounded-full bg-primary" />
                Working…
              </span>
            ) : chat.status === "failed" ? (
              <span className="text-destructive">Stopped with an error</span>
            ) : (
              <span className="truncate">{plainText(chat.preview)}</span>
            )}
          </span>
        </span>
      </button>
      <DropdownMenu>
        <DropdownMenuTrigger
          render={
            <Button
              variant="ghost"
              size="icon"
              className="h-6 w-6 shrink-0 opacity-60 group-hover/chat:opacity-100 focus-visible:opacity-100"
              aria-label={`Options for ${chat.title}`}
            />
          }
        >
          <MoreHorizontal className="h-3.5 w-3.5" />
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end">
          <DropdownMenuItem onClick={() => onRename(chat)}>Rename</DropdownMenuItem>
          <DropdownMenuItem variant="destructive" onClick={() => onDelete(chat)}>
            Delete
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  );
});

export function ChatList({
  activeChatId,
  onOpen,
  onNew,
}: {
  activeChatId: string | null;
  onOpen: (chatId: string) => void;
  onNew: () => void;
}) {
  const [filter, setFilter] = useState("");
  // The server filters; asked once typing pauses rather than per key.
  const [q, setQ] = useState("");
  useEffect(() => {
    const timer = setTimeout(() => setQ(filter.trim()), 250);
    return () => clearTimeout(timer);
  }, [filter]);
  const { chats, query } = useChatList(q);
  const renameCancelledRef = useRef(false);
  const pending = usePendingDeletes();
  const { rename, remove } = useChatActions();
  const [renaming, setRenaming] = useState<{ id: string; title: string } | null>(null);

  const groups = useMemo(
    () => groupChats(chats.filter((c) => !pending.has(c.id)), new Date()),
    [chats, pending],
  );

  return (
    <div className="flex min-h-0 flex-col gap-2">
      <Button size="sm" onClick={onNew} className="justify-start" title="New chat (n)">
        <Plus className="mr-1 h-4 w-4" />
        New chat
      </Button>
      <div className="relative">
        <Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
        <Input
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
          placeholder="Filter chats…"
          aria-label="Filter chats by title"
          className="h-8 pl-7"
        />
      </div>
      {query.isLoading && <p className="px-2 text-xs text-muted-foreground">Loading chats…</p>}
      {query.isError && <p className="px-2 text-xs text-destructive">Could not load the chats.</p>}
      {query.isSuccess && groups.length === 0 && (
        <p className="px-2 text-xs text-muted-foreground">{q ? "No chat has that in its title." : "No chats yet."}</p>
      )}
      <div className="flex flex-col gap-3">
        {groups.map((group) => (
          <section key={group.label} className="flex flex-col gap-0.5">
            <h3 className="px-2 text-xs font-medium text-muted-foreground">{group.label}</h3>
            {group.chats.map((chat) =>
              renaming?.id === chat.id ? (
                <Input
                  key={chat.id}
                  autoFocus
                  aria-label="Chat title"
                  value={renaming.title}
                  maxLength={200}
                  className="h-8"
                  onFocus={() => {
                    renameCancelledRef.current = false;
                  }}
                  onChange={(e) => setRenaming({ id: chat.id, title: e.target.value })}
                  onBlur={() => {
                    if (renameCancelledRef.current) {
                      renameCancelledRef.current = false;
                      return;
                    }
                    const next = renaming.title.trim();
                    setRenaming(null);
                    if (next && next !== chat.title) void rename(chat.id, next);
                  }}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") e.currentTarget.blur();
                    if (e.key === "Escape") {
                      renameCancelledRef.current = true;
                      setRenaming(null);
                    }
                  }}
                />
              ) : (
                <ChatRow
                  key={chat.id}
                  chat={chat}
                  active={chat.id === activeChatId}
                  onOpen={onOpen}
                  onRename={(c) => setRenaming({ id: c.id, title: c.title })}
                  onDelete={(c) => remove(c.id, c.id === activeChatId)}
                />
              ),
            )}
          </section>
        ))}
      </div>
      {query.hasNextPage && (
        <Button
          size="sm"
          variant="ghost"
          disabled={query.isFetchingNextPage}
          onClick={() => void query.fetchNextPage()}
        >
          {query.isFetchingNextPage ? "Loading…" : "Older chats"}
        </Button>
      )}
    </div>
  );
}
