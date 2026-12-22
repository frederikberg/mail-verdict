"use client";

/**
 * Finding an event by typing: the field in the calendar's toolbar, and
 * its results laid over the calendar while they are open -- Upcoming,
 * then Past, one row per event (a series at its next occurrence, or its
 * last once ended), each saying where it matched. A result opens the
 * event at that occurrence and closes the results; the words stay in the
 * field, and focusing it shows them again. The view underneath stays
 * mounted, so closing the results returns to it as it was.
 */

import { useEffect, useState } from "react";
import { useAtom } from "jotai";
import { AlertTriangle, CalendarSearch, Loader2, Search, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { resolveCalendarColor } from "@/components/calendar/colors";
import { useCalendars } from "@/hooks/use-calendars";
import { useOpenCalendarEvent } from "@/hooks/use-calendar-navigate";
import { useEventSearch } from "@/hooks/use-events";
import { calendarSearchOpenAtom, calendarSearchQueryAtom } from "@/lib/atoms";
import {
  EVENT_SEARCH_DEBOUNCE_MS,
  TRUNCATED_LINE,
  hitStart,
  hitTarget,
  hitWhen,
  markMatches,
  matchLine,
  searchSections,
} from "@/lib/event-search";
import { describeRrule } from "@/lib/recurrence";
import { cn } from "@/lib/utils";
import type { EventSearchHit } from "@/types/api";

/** The query the results are for: what the field holds, once typing has
 * paused. */
function useSettledQuery(): string {
  const [query] = useAtom(calendarSearchQueryAtom);
  const [settled, setSettled] = useState(query);
  useEffect(() => {
    const timer = setTimeout(() => setSettled(query), EVENT_SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [query]);
  return settled;
}

export function EventSearchField({ className }: { className?: string }) {
  const [query, setQuery] = useAtom(calendarSearchQueryAtom);
  const [, setOpen] = useAtom(calendarSearchOpenAtom);
  return (
    <div className={cn("relative", className)}>
      <Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
      <Input
        type="search"
        aria-label="Search events"
        placeholder="Search events"
        value={query}
        onChange={(e) => {
          const value = e.target.value;
          setQuery(value);
          setOpen(value.trim().length > 0);
        }}
        onFocus={() => {
          if (query.trim()) setOpen(true);
        }}
        onKeyDown={(e) => {
          if (e.key === "Escape") {
            setOpen(false);
            e.currentTarget.blur();
          }
        }}
        className="h-8 pl-7 pr-7 [&::-webkit-search-cancel-button]:hidden"
      />
      {query && (
        <Button
          variant="ghost"
          size="icon-xs"
          aria-label="Clear search"
          className="absolute right-1 top-1/2 -translate-y-1/2"
          onClick={() => {
            setQuery("");
            setOpen(false);
          }}
        >
          <X className="h-3 w-3" />
        </Button>
      )}
    </div>
  );
}

function Marked({ text, query }: { text: string; query: string }) {
  return (
    <>
      {markMatches(text, query).map((part, i) =>
        part.match ? (
          <mark key={i} className="rounded-sm bg-amber-200/70 text-inherit dark:bg-amber-500/30">
            {part.text}
          </mark>
        ) : (
          <span key={i}>{part.text}</span>
        ),
      )}
    </>
  );
}

function HitRow({
  hit,
  query,
  color,
  onOpen,
}: {
  hit: EventSearchHit;
  query: string;
  color: string;
  onOpen: () => void;
}) {
  const repeats = hit.rrule ? describeRrule(hit.rrule, hitStart(hit)) : null;
  const where = matchLine(hit.match);
  const second = [hitWhen(hit), repeats, hit.location].filter(Boolean).join(" · ");
  const cancelled = hit.status.toLowerCase() === "cancelled";
  return (
    <li>
      <button
        type="button"
        data-testid="event-search-hit"
        onClick={onOpen}
        className="flex w-full min-w-0 items-start gap-2 rounded px-2 py-1.5 text-left hover:bg-accent/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <span className="mt-1.5 h-2 w-2 shrink-0 rounded-full" style={{ backgroundColor: color }} />
        <span className="flex min-w-0 flex-1 flex-col">
          <span className={cn("truncate text-sm", cancelled && "text-muted-foreground line-through")}>
            <Marked text={hit.summary || "(no title)"} query={query} />
          </span>
          <span className="truncate text-xs text-muted-foreground">
            <Marked text={second} query={query} />
          </span>
          {where && (
            <span className="truncate text-xs text-muted-foreground">
              <Marked text={where} query={query} />
            </span>
          )}
        </span>
        {hit.calendar_hidden && (
          <span className="mt-0.5 shrink-0 rounded border px-1 text-[10px] text-muted-foreground">
            hidden calendar
          </span>
        )}
      </button>
    </li>
  );
}

export function EventSearchResults() {
  const [open, setOpen] = useAtom(calendarSearchOpenAtom);
  const [typed] = useAtom(calendarSearchQueryAtom);
  const query = useSettledQuery();
  const search = useEventSearch(query);
  const { data: calendars } = useCalendars();
  const openEvent = useOpenCalendarEvent();

  if (!open || !typed.trim()) return null;

  const pages = search.data?.pages ?? [];
  const hits = pages.flatMap((p) => p.hits);
  const truncated = pages.at(-1)?.truncated === true;
  const colorOf = (calendarId: string) => {
    const calendar = calendars?.find((c) => c.id === calendarId);
    return calendar ? resolveCalendarColor(calendar) : "var(--muted-foreground)";
  };

  return (
    <div
      data-testid="event-search-results"
      className="absolute inset-0 z-20 flex flex-col overflow-y-auto bg-background"
    >
      <div className="mx-auto flex w-full max-w-2xl flex-col gap-3 p-3">
        {search.isPending ? (
          <div className="flex items-center gap-2 py-6 text-sm text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" />
            Searching…
          </div>
        ) : search.isError ? (
          <div className="flex flex-col items-start gap-2 py-6 text-sm">
            <p className="text-destructive">Could not search: {search.error.message}</p>
            <Button size="sm" variant="outline" onClick={() => void search.refetch()}>
              Retry
            </Button>
          </div>
        ) : (
          <>
            {truncated && (
              <div className="flex items-center gap-2 rounded-md border border-amber-500/40 bg-amber-500/5 px-3 py-2 text-xs text-amber-700 dark:text-amber-400">
                <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                <span className="flex-1">{TRUNCATED_LINE}</span>
                <Button
                  size="sm"
                  variant="outline"
                  className="h-6 px-2 text-xs"
                  disabled={search.isFetching}
                  onClick={() => void search.refetch()}
                >
                  Search again
                </Button>
              </div>
            )}
            {hits.length === 0 ? (
              <div className="flex flex-col items-center gap-2 py-8 text-sm text-muted-foreground">
                <CalendarSearch className="h-8 w-8 opacity-50" />
                No events match “{query.trim()}”
              </div>
            ) : (
              searchSections(hits).map((section) => (
                <section key={section.title} className="flex flex-col gap-1">
                  <h3 className="px-2 text-xs font-medium text-muted-foreground">{section.title}</h3>
                  <ul className="flex flex-col">
                    {section.hits.map((hit) => (
                      <HitRow
                        key={`${hit.object_id}:${hit.recurrence_id ?? ""}`}
                        hit={hit}
                        query={query}
                        color={colorOf(hit.calendar_id)}
                        onOpen={() => {
                          setOpen(false);
                          openEvent(hitTarget(hit));
                        }}
                      />
                    ))}
                  </ul>
                </section>
              ))
            )}
            {search.hasNextPage && (
              <Button
                variant="outline"
                size="sm"
                className="self-center"
                disabled={search.isFetchingNextPage}
                onClick={() => void search.fetchNextPage()}
              >
                {search.isFetchingNextPage && <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />}
                More results
              </Button>
            )}
          </>
        )}
      </div>
    </div>
  );
}
