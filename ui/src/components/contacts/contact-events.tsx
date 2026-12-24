"use client";

/**
 * A contact's next events: the upcoming events any of their addresses is a
 * guest or the organizer of (the event search's `attendee`), nearest first.
 * A row opens the event in the calendar. Shown only to someone with a
 * calendar, and not at all while there is nothing upcoming.
 */

import { useQuery } from "@tanstack/react-query";
import { useStore } from "jotai";
import { useRouter } from "next/navigation";
import { AlertTriangle, CalendarDays } from "lucide-react";
import { Button } from "@/components/ui/button";
import { resolveCalendarColor } from "@/components/calendar/colors";
import { useCalendars } from "@/hooks/use-calendars";
import { api } from "@/lib/api";
import { calendarViewAtom } from "@/lib/atoms";
import { calendarUrl, withCalendarEvent } from "@/lib/calendar-url";
import { hitStart, hitWhen } from "@/lib/event-search";

/** How many upcoming events the section lists. */
const SHOWN = 3;

export function ContactEvents({ emails }: { emails: string[] }) {
  const router = useRouter();
  const store = useStore();
  const { data: calendars } = useCalendars();
  const addresses = [...new Set(emails.map((e) => e.trim().toLowerCase()).filter(Boolean))].sort();
  const hasCalendar = (calendars ?? []).length > 0;
  const { data, isError, refetch, isFetching } = useQuery({
    // Under "calendar-search", which every calendar change invalidates.
    queryKey: ["calendar-search", "attendee", addresses] as const,
    queryFn: ({ signal }) => api.events.search({ attendee: addresses, limit: SHOWN + 2 }, signal),
    enabled: hasCalendar && addresses.length > 0,
    staleTime: 30_000,
  });

  if (!hasCalendar || addresses.length === 0) return null;

  const upcoming = (data?.hits ?? []).filter((h) => h.upcoming).slice(0, SHOWN);
  if (!isError && upcoming.length === 0) return null;
  const calendarById = new Map((calendars ?? []).map((c) => [c.id, c]));

  return (
    <div className="flex flex-col gap-1.5" data-testid="contact-events">
      <span className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
        <CalendarDays className="h-3.5 w-3.5" />
        Next events
      </span>
      {isError ? (
        <div className="flex items-center gap-2 text-sm text-muted-foreground">
          <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-destructive" />
          Could not load their events.
          <Button variant="ghost" size="sm" className="h-6 px-2 text-xs" disabled={isFetching} onClick={() => refetch()}>
            Retry
          </Button>
        </div>
      ) : (
        upcoming.map((hit) => {
          const calendar = calendarById.get(hit.calendar_id);
          return (
            <button
              key={`${hit.object_id}:${hit.recurrence_id ?? ""}`}
              type="button"
              className="flex min-w-0 items-start gap-2 rounded-md px-1 py-0.5 text-left text-sm hover:bg-accent"
              onClick={() =>
                router.push(
                  withCalendarEvent(
                    calendarUrl(store.get(calendarViewAtom), hitStart(hit)), hit.object_id, hit.recurrence_id,
                  ),
                )
              }
            >
              <span
                className="mt-1.5 h-2 w-2 shrink-0 rounded-full"
                style={{ background: calendar ? resolveCalendarColor(calendar) : "var(--muted-foreground)" }}
              />
              <span className="min-w-0">
                <span className="block truncate">{hit.summary || "(no title)"}</span>
                <span className="block text-xs text-muted-foreground">{hitWhen(hit)}</span>
              </span>
            </button>
          );
        })
      )}
    </div>
  );
}
