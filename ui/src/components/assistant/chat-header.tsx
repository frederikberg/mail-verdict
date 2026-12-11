"use client";

import { useRef, useState } from "react";
import { ChevronLeft, Loader2, MoreHorizontal, ShieldCheck } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { StarterIcon } from "@/components/assistant/starter-icon";
import { useAssistantUserSettings } from "@/hooks/use-assistant-settings";
import { ALWAYS_WAITS, tokensOfLimit } from "@/lib/assistant/words";
import { cn } from "@/lib/utils";
import type { ChatDetail } from "@/types/assistant";

const ASK_HELP = `On: every change waits for your yes. Off: changes that can be taken back happen at once and are listed. ${ALWAYS_WAITS} One setting for all your chats and devices.`;

function AskSwitch({ compact }: { compact: boolean }) {
  const { askBeforeChanges, loaded, set } = useAssistantUserSettings();
  const control = (
    <label className={cn("flex items-center gap-2 text-xs", compact ? "w-full" : "")}>
      <ShieldCheck aria-hidden className="h-3.5 w-3.5 text-muted-foreground" />
      <span className="whitespace-nowrap">
        Ask before changes
        {compact && (
          <b aria-hidden className="ml-1">
            {askBeforeChanges ? "On" : "Off"}
          </b>
        )}
      </span>
      {/* Named by the label around it: a name of its own would be read twice. */}
      <Switch
        className={compact ? "ml-auto" : undefined}
        checked={askBeforeChanges}
        disabled={!loaded}
        onCheckedChange={(checked: boolean) => void set("ask_before_changes", checked)}
      />
    </label>
  );
  if (compact) {
    return (
      <div className="border-b bg-muted/30 px-4 py-1.5" title={ASK_HELP}>
        {control}
      </div>
    );
  }
  return (
    <Tooltip>
      <TooltipTrigger render={<div />}>{control}</TooltipTrigger>
      <TooltipContent side="bottom" className="max-w-xs">
        {ASK_HELP}
      </TooltipContent>
    </Tooltip>
  );
}

export function ChatHeader({
  title,
  chat,
  isMobile,
  onBack,
  onRename,
  onCompact,
  onDelete,
}: {
  title: string;
  /** Null while the chat is a draft. */
  chat: ChatDetail | null;
  isMobile: boolean;
  onBack: () => void;
  onRename: (title: string) => Promise<boolean>;
  onCompact: () => void;
  onDelete: () => void;
}) {
  const { technical, set } = useAssistantUserSettings();
  const [editing, setEditing] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const cancelledRef = useRef(false);

  const commit = async () => {
    if (cancelledRef.current) {
      cancelledRef.current = false;
      return;
    }
    if (editing === null) return;
    const next = editing.trim();
    if (!next || next === title) {
      setEditing(null);
      return;
    }
    setSaving(true);
    const ok = await onRename(next);
    setSaving(false);
    if (ok) setEditing(null);
  };

  return (
    <div className="shrink-0">
      <div className="flex h-12 items-center gap-2 border-b px-3">
        {isMobile && (
          <Button variant="ghost" size="icon" className="h-8 w-8" aria-label="Back to the chats" onClick={onBack}>
            <ChevronLeft className="h-4 w-4" />
          </Button>
        )}
        {chat && <StarterIcon kind={chat.starter_kind} className="h-4 w-4 shrink-0 text-muted-foreground" />}
        {editing !== null ? (
          <Input
            autoFocus
            value={editing}
            maxLength={200}
            aria-label="Chat title"
            className="h-8 min-w-0 flex-1"
            disabled={saving}
            onFocus={() => {
              cancelledRef.current = false;
            }}
            onChange={(e) => setEditing(e.target.value)}
            onBlur={() => void commit()}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                void commit();
              } else if (e.key === "Escape") {
                cancelledRef.current = true;
                setEditing(null);
              }
            }}
          />
        ) : (
          <h2
            className="min-w-0 flex-1 truncate text-sm font-semibold"
            title={title}
            onDoubleClick={() => chat && setEditing(title)}
          >
            {title}
          </h2>
        )}
        {chat?.status === "running" && <Loader2 aria-label="Working" className="h-4 w-4 shrink-0 animate-spin text-muted-foreground" />}
        {technical && chat?.context_tokens != null && (
          <span className="shrink-0 text-xs text-muted-foreground" title="How full the assistant's view of this chat is; it summarises earlier messages at the limit">
            {tokensOfLimit(chat.context_tokens, chat.compact_at_tokens)}
          </span>
        )}
        {!isMobile && <AskSwitch compact={false} />}
        <DropdownMenu>
          <DropdownMenuTrigger render={<Button variant="ghost" size="icon" className="h-8 w-8" aria-label="Chat options" />}>
            <MoreHorizontal className="h-4 w-4" />
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="min-w-56">
            <DropdownMenuItem disabled={!chat} onClick={() => setEditing(title)}>
              Rename
            </DropdownMenuItem>
            <DropdownMenuItem disabled={!chat || chat.status === "running"} onClick={onCompact}>
              Summarise earlier messages
            </DropdownMenuItem>
            <DropdownMenuItem onClick={() => void set("show_technical_details", !technical)}>
              {technical ? "Hide technical details" : "Show technical details"}
            </DropdownMenuItem>
            <DropdownMenuSeparator />
            <DropdownMenuItem variant="destructive" disabled={!chat} onClick={onDelete}>
              Delete
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
      {isMobile && <AskSwitch compact />}
    </div>
  );
}
