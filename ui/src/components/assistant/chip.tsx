"use client";

/**
 * A chip: a pointer at one real thing, with the label the server wrote
 * from that thing. Pressing it opens the thing beside the chat, or on its
 * own page; a chip whose thing is gone is greyed and opens nothing, and a
 * chip of a kind this client does not know is its label and nothing more.
 */

import { useState } from "react";
import Link from "next/link";
import {
  AtSign,
  BookUser,
  CalendarDays,
  ExternalLink,
  Filter,
  Folder,
  KeyRound,
  Mail,
  MessagesSquare,
  Ticket,
  UserRound,
  type LucideIcon,
} from "lucide-react";

import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { useChatContext } from "@/components/assistant/chat-context";
import { SecretDetails } from "@/components/assistant/secrets";
import { resolveCalendarColor } from "@/components/calendar/colors";
import { useCalendars } from "@/hooks/use-calendars";
import { chipAction } from "@/lib/assistant/chips";
import { extractSenderName } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { Chip } from "@/types/assistant";

const ICONS: Record<string, LucideIcon> = {
  mail: Mail,
  thread: MessagesSquare,
  contact: UserRound,
  order: Ticket,
  rule: Filter,
  folder: Folder,
  account: AtSign,
  calendar: CalendarDays,
  addressbook: BookUser,
  secret: KeyRound,
  link: ExternalLink,
};

const CHIP_CLASS =
  "inline-flex max-w-full items-center gap-1 rounded-md border bg-muted/40 px-1.5 py-0.5 align-baseline text-xs leading-5";

/** An event's dot in its calendar's colour, the colour the calendar views
 * draw it in; grey while the calendars load or for one not listed. */
export function EventDot({ calendarId, className }: { calendarId: string | null | undefined; className?: string }) {
  const { data: calendars } = useCalendars();
  const calendar = calendarId ? calendars?.find((c) => c.id === calendarId) : undefined;
  return (
    <span
      aria-hidden
      className={cn("shrink-0 rounded-full", className)}
      style={{ backgroundColor: calendar ? resolveCalendarColor(calendar) : "var(--muted-foreground)" }}
    />
  );
}

/** `"Lena Hofmann" <lena@example.org>` as `Lena Hofmann`; a bare address
 * as it is. The whole header stays in the chip's title. */
function senderName(from: string): string {
  return /^[^<]+</.test(from) ? extractSenderName(from) : from;
}

function ChipFace({ chip }: { chip: Chip }) {
  const Icon = ICONS[chip.kind];
  const isMail = chip.kind === "mail" || chip.kind === "thread";
  return (
    <>
      {chip.kind === "event" ? (
        <EventDot calendarId={chip.collection_id} className="h-2 w-2" />
      ) : (
        Icon && <Icon aria-hidden className="h-3 w-3 shrink-0 text-muted-foreground" />
      )}
      <span className="min-w-0 truncate font-medium">{chip.label}</span>
      {chip.detail && chip.kind !== "rule" && (
        // A mail's sender by name, and only where there is room: the subject
        // is what tells two mails apart, so the sender gives way first.
        <span className={cn("min-w-0 shrink-[4] truncate text-muted-foreground", isMail && "hidden sm:inline")}>
          {isMail ? senderName(chip.detail) : chip.detail}
        </span>
      )}
      {chip.kind === "link" && chip.url && (
        <span className="min-w-0 truncate text-muted-foreground">{hostOf(chip.url)}</span>
      )}
      {chip.missing && <span className="shrink-0 text-muted-foreground">· no longer exists</span>}
    </>
  );
}

function hostOf(url: string): string {
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
}

/** The words a chip is announced and hovered with. */
function chipTitle(chip: Chip): string {
  const parts = [chip.label, chip.detail, chip.kind === "link" ? chip.url : null].filter(Boolean);
  if (chip.missing) parts.push("no longer exists");
  return parts.join(" · ");
}

export function AssistantChip({ chip }: { chip: Chip }) {
  const { openPreview, chatId, secrets } = useChatContext();
  const action = chipAction(chip);
  const title = chipTitle(chip);

  if (action.type === "none") {
    return (
      <span className={cn(CHIP_CLASS, chip.missing && "opacity-60 line-through decoration-muted-foreground/50")} title={title}>
        <ChipFace chip={chip} />
      </span>
    );
  }
  if (action.type === "preview") {
    return (
      <button
        type="button"
        className={cn(CHIP_CLASS, "cursor-pointer hover:bg-accent")}
        title={title}
        onClick={() => openPreview(action.target)}
      >
        <ChipFace chip={chip} />
      </button>
    );
  }
  if (action.type === "navigate") {
    return (
      <Link href={action.href} prefetch={false} className={cn(CHIP_CLASS, "hover:bg-accent")} title={title}>
        <ChipFace chip={chip} />
      </Link>
    );
  }
  if (action.type === "link") {
    return (
      <a href={action.url} target="_blank" rel="noopener noreferrer" className={cn(CHIP_CLASS, "hover:bg-accent")} title={action.url}>
        <ChipFace chip={chip} />
      </a>
    );
  }
  const secret = secrets.find((s) => s.name === action.name);
  return <SecretChip chip={chip} chatId={chatId} secretName={action.name} known={!!secret} />;
}

function SecretChip({
  chip,
  chatId,
  secretName,
  known,
}: {
  chip: Chip;
  chatId: string | null;
  secretName: string;
  known: boolean;
}) {
  const { secrets } = useChatContext();
  const [open, setOpen] = useState(false);
  const secret = secrets.find((s) => s.name === secretName);
  if (!chatId || !known || !secret) {
    return (
      <span className={CHIP_CLASS} title={chipTitle(chip)}>
        <ChipFace chip={chip} />
      </span>
    );
  }
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger render={<button type="button" className={cn(CHIP_CLASS, "hover:bg-accent")} title={chipTitle(chip)} />}>
        <ChipFace chip={chip} />
      </PopoverTrigger>
      <PopoverContent align="start" className="w-72 max-w-[calc(100vw-1.5rem)] p-3">
        <SecretDetails chatId={chatId} secret={secret} />
      </PopoverContent>
    </Popover>
  );
}

/** Chips in a row, the first `max` of them and a count of the rest, which
 * unfolds. `total` is how many things the row stands for when the server
 * sent only the first few. */
export function ChipRow({ chips, total, max = 5 }: { chips: readonly Chip[]; total?: number; max?: number }) {
  const [expanded, setExpanded] = useState(false);
  const shown = expanded ? chips : chips.slice(0, max);
  const hiddenHere = chips.length - shown.length;
  const notSent = Math.max(0, (total ?? chips.length) - chips.length);
  if (chips.length === 0 && notSent === 0) return null;
  return (
    <span className="inline-flex flex-wrap items-center gap-1">
      {shown.map((chip, i) => (
        <AssistantChip key={`${chip.kind}:${chip.id}:${i}`} chip={chip} />
      ))}
      {hiddenHere > 0 && (
        <button type="button" className="text-xs text-primary underline-offset-2 hover:underline" onClick={() => setExpanded(true)}>
          and {hiddenHere + notSent} more
        </button>
      )}
      {hiddenHere === 0 && notSent > 0 && <span className="text-xs text-muted-foreground">and {notSent} more</span>}
    </span>
  );
}
