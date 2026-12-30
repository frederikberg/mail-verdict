"use client";

/**
 * The one component that renders an event. Every view -- month cell, grid
 * block, agenda row, spanning bar -- uses this with a different `variant`,
 * reading its visual state from `deriveEventLook` so no view can disagree
 * about what an event looks like.
 */

import type { CSSProperties, MouseEvent, PointerEvent } from "react";
import { AlertTriangle, Ban, Loader2, Repeat } from "lucide-react";
import { cn } from "@/lib/utils";
import { Truncate } from "@/components/ui/truncate";
import { deriveEventLook } from "@/components/calendar/layout";
import { resolveCalendarColor } from "@/components/calendar/colors";
import type { Calendar, EventInstance } from "@/types/api";

/** One line of a grid block's text, in px. */
const LINE_PX = 15;

export type EventChipVariant = "month" | "grid" | "agenda" | "allday";

interface EventChipProps {
  event: EventInstance;
  calendar: Calendar | undefined;
  variant: EventChipVariant;
  timeLabel?: string;
  selected?: boolean;
  /** A grid block's height in px: what it can hold wraps into it. */
  blockHeight?: number;
  onClick?: (e: MouseEvent) => void;
  onPointerDown?: (e: PointerEvent) => void;
  style?: CSSProperties;
  className?: string;
}

export function EventChip({
  event,
  calendar,
  variant,
  timeLabel,
  selected,
  blockHeight,
  onClick,
  onPointerDown,
  style,
  className,
}: EventChipProps) {
  const look = deriveEventLook(event);
  const color = calendar ? resolveCalendarColor(calendar) : "var(--muted-foreground)";
  const effectiveColor = look.cancelled ? "var(--muted-foreground)" : color;

  const chipStyle: CSSProperties = {
    ...style,
    borderLeftColor: look.presence !== "hollow" ? effectiveColor : undefined,
    borderColor: look.presence === "hollow" ? effectiveColor : undefined,
    color: `color-mix(in oklab, ${effectiveColor} 65%, var(--foreground))`,
  };
  (chipStyle as Record<string, string>)["--cal-color"] = effectiveColor;

  const label = (
    <>
      {look.pending && <Loader2 className="h-3 w-3 shrink-0 animate-spin" />}
      {look.failed && !look.pending && (
        <AlertTriangle className="h-3 w-3 shrink-0 text-destructive" />
      )}
      {look.replyNotSent && !look.failed && (
        <AlertTriangle className="h-3 w-3 shrink-0 text-amber-500" />
      )}
      {look.cancelled && <Ban className="h-3 w-3 shrink-0" />}
      {look.recurring && !look.cancelled && (
        <Repeat className="h-2.5 w-2.5 shrink-0 opacity-70" />
      )}
      {timeLabel && variant !== "allday" && (
        <span className="shrink-0 font-medium opacity-80">{timeLabel}</span>
      )}
      <Truncate text={event.summary || "(no title)"} />
    </>
  );

  // A block with room for more than one line wraps its title over it, and
  // names the place when a line is left.
  const lines = variant === "grid" ? Math.floor(((blockHeight ?? 0) - 6) / LINE_PX) : 1;
  const wrapped = lines >= 2 && (
    <div className="sticky top-0 flex min-w-0 flex-col overflow-hidden py-0.5">
      <div
        className="break-words"
        title={event.summary || undefined}
        style={{
          display: "-webkit-box", WebkitBoxOrient: "vertical", overflow: "hidden",
          WebkitLineClamp: event.location && lines > 2 ? lines - 1 : lines,
        }}
      >
        {look.cancelled && <Ban className="mr-1 inline h-3 w-3" />}
        {look.recurring && !look.cancelled && <Repeat className="mr-1 inline h-2.5 w-2.5 opacity-70" />}
        <span className="font-medium opacity-80">{timeLabel}</span> {event.summary || "(no title)"}
      </div>
      {event.location && lines > 2 && <div className="truncate opacity-70">{event.location}</div>}
    </div>
  );

  return (
    <div
      data-testid="event"
      data-event-id={event.object_id}
      data-recurrence-id={event.recurrence_id ?? ""}
      role="button"
      tabIndex={0}
      onClick={onClick}
      onPointerDown={onPointerDown}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") onClick?.(e as unknown as MouseEvent);
      }}
      style={chipStyle}
      className={cn(
        "group/chip flex min-w-0 cursor-pointer items-center gap-1 rounded px-1 text-xs leading-tight outline-none transition-opacity",
        "focus-visible:ring-2 focus-visible:ring-ring",
        variant === "month" && "h-[18px] overflow-hidden",
        // No overflow-hidden here: it would make this element its own
        // scroll container, which stops the label wrapper below from
        // finding the time grid's real scrollport and pins it to the
        // chip's own top instead of tracking the page scroll.
        variant === "grid" && "absolute h-full items-start rounded-md px-1.5 py-0.5 text-left",
        variant === "agenda" && "h-8 overflow-hidden rounded-md px-2 py-1",
        variant === "allday" && "h-[18px] overflow-hidden rounded",
        look.presence === "solid" &&
          "border-l-2 bg-[color-mix(in_oklab,var(--cal-color)_18%,transparent)]",
        look.presence === "hatched" &&
          "border-l-2 bg-[repeating-linear-gradient(135deg,color-mix(in_oklab,var(--cal-color)_22%,transparent)_0,color-mix(in_oklab,var(--cal-color)_22%,transparent)_4px,transparent_4px,transparent_8px)]",
        look.presence === "hollow" && "border bg-transparent",
        look.presence === "declined" &&
          "border-l-2 bg-[color-mix(in_oklab,var(--cal-color)_8%,transparent)] line-through opacity-50",
        look.cancelled && "text-muted-foreground line-through",
        look.pending && "opacity-60",
        look.failed && "border-l-2 border-destructive",
        selected && "ring-2 ring-ring",
        className,
      )}
    >
      {wrapped && !(look.pending || look.failed || look.replyNotSent) ? wrapped : variant === "grid" ? (
        // Sticky within the chip's own bounds: as a tall event scrolls up,
        // the label holds at the top of the visible portion instead of
        // scrolling out with the part of the chip that started off-screen.
        <div className="sticky top-0 flex min-w-0 items-center gap-1 overflow-hidden py-0.5">
          {label}
        </div>
      ) : (
        label
      )}
    </div>
  );
}
