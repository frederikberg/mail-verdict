/**
 * The calendar's own address: `/calendar?view=<mode>&date=<yyyy-mm-dd>`,
 * plus `event` and `occurrence` on a link that opens one event (a
 * notification's).
 * Query parameters rather than path segments for the reason mail-url.ts
 * gives. One function builds it and its inverse sits beside it, so every
 * writer produces the identical string and use-calendar-url-sync.ts can
 * recognise that string when the router hands it back.
 */

import type { CalendarViewMode } from "@/lib/atoms";
import { isoDate } from "@/lib/dates";

export function calendarUrl(view: CalendarViewMode, date: Date): string {
  // Today stands in no address: a reload tomorrow shows tomorrow, not the day
  // the address was written on.
  const params = new URLSearchParams({ view });
  if (isoDate(date) !== isoDate(new Date())) params.set("date", isoDate(date));
  return `/calendar?${params.toString()}`;
}

/** The `date` parameter read back: local midnight of that day, or null for
 * anything that is not a `yyyy-mm-dd`. */
export function parseCalendarDate(value: string | null): Date | null {
  if (!value) return null;
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!match) return null;
  const parsed = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
  return Number.isNaN(parsed.getTime()) ? null : parsed;
}

/** The event a link opens, read from its `event` and `occurrence`
 * parameters; null when it names none. */
export function parseCalendarEvent(
  params: URLSearchParams,
): { objectId: string; recurrenceId: string | null } | null {
  const objectId = params.get("event");
  if (!objectId) return null;
  return { objectId, recurrenceId: params.get("occurrence") || null };
}

/** `url` with the event it should open: what a notification's tap leads to. */
export function withCalendarEvent(
  url: string, objectId: string, recurrenceId: string | null,
): string {
  const target = new URL(url, "http://local");
  target.searchParams.set("event", objectId);
  if (recurrenceId) target.searchParams.set("occurrence", recurrenceId);
  else target.searchParams.delete("occurrence");
  return `${target.pathname}${target.search}`;
}

/** Fired on `window` after a same-page URL write the calendar should read
 * (a notification opened while the calendar is on screen): the calendar
 * applies the URL on mount and on Back/Forward only, so it is told. */
export const CALENDAR_URL_CHANGED = "mailverdict:calendar-url";
