/**
 * What the calendar's event search shows for POST /calendar/events/search:
 * the server's hits as Upcoming then Past, each with its time, where it
 * matched, and where it opens. The server decides what matches and the
 * order; this only places and words it. Pure, so the tests reach it.
 */

import { allDayInstant } from "@/components/calendar/layout";
import { format } from "@/lib/dates";
import type { EventSearchHit } from "@/types/api";

/** Typing waits this long before a search is sent, as the mail search does. */
export const EVENT_SEARCH_DEBOUNCE_MS = 300;

/** The line shown when the server ran out of time before reading every
 * event: what is listed is true, but something may be missing. */
export const TRUNCATED_LINE = "More results may be missing. Search again to complete them.";

export interface SearchSection {
  title: "Upcoming" | "Past";
  hits: EventSearchHit[];
}

/** Upcoming first, then Past, each in the order the server gave (nearest
 * first, newest first); an empty section is left out. */
export function searchSections(hits: readonly EventSearchHit[]): SearchSection[] {
  const upcoming = hits.filter((h) => h.upcoming);
  const past = hits.filter((h) => !h.upcoming);
  const sections: SearchSection[] = [];
  if (upcoming.length > 0) sections.push({ title: "Upcoming", hits: upcoming });
  if (past.length > 0) sections.push({ title: "Past", hits: past });
  return sections;
}

/** The occurrence's start as a local Date: an all-day one's day at local
 * midnight, a timed one's instant. */
export function hitStart(hit: EventSearchHit): Date {
  return hit.all_day ? allDayInstant(hit.dtstart) : new Date(hit.dtstart);
}

/** "Mon 21 Dec, 15:00 - 15:45", "Thu 24 Dec, all day"; a date outside the
 * current year carries its year. */
export function hitWhen(hit: EventSearchHit, now: Date = new Date()): string {
  const start = hitStart(hit);
  const day = format(start, start.getFullYear() === now.getFullYear() ? "EEE d MMM" : "EEE d MMM yyyy");
  if (hit.all_day) return `${day}, all day`;
  const end = new Date(hit.dtend);
  const sameDay = start.toDateString() === end.toDateString();
  return sameDay
    ? `${day}, ${format(start, "HH:mm")} - ${format(end, "HH:mm")}`
    : `${day}, ${format(start, "HH:mm")} - ${format(end, "EEE d MMM, HH:mm")}`;
}

const FIELD_LABEL: Record<EventSearchHit["match"]["field"], string | null> = {
  // The title and the place are on the row already.
  title: null,
  place: null,
  notes: "Notes",
  guest: "Guest",
  organizer: "Organizer",
};

/** The line saying where a hit matched, when the row does not show it
 * already: "Notes: …around the words…", "Guest: Mira Klein <mira@x>". */
export function matchLine(match: EventSearchHit["match"]): string | null {
  const label = FIELD_LABEL[match.field];
  return label && match.text ? `${label}: ${match.text}` : null;
}

/** `text` cut into the parts that match `query` (case-insensitive) and
 * the parts between, for marking the matched words. */
export function markMatches(text: string, query: string): { text: string; match: boolean }[] {
  const needle = query.trim().replace(/\s+/g, " ").toLowerCase();
  if (!needle) return [{ text, match: false }];
  const haystack = text.toLowerCase();
  const parts: { text: string; match: boolean }[] = [];
  let at = 0;
  for (let found = haystack.indexOf(needle); found !== -1; found = haystack.indexOf(needle, at)) {
    if (found > at) parts.push({ text: text.slice(at, found), match: false });
    parts.push({ text: text.slice(found, found + needle.length), match: true });
    at = found + needle.length;
  }
  if (at < text.length) parts.push({ text: text.slice(at), match: false });
  return parts;
}

/** Where a hit opens: the event at the occurrence the server named, on
 * that occurrence's day. */
export function hitTarget(hit: EventSearchHit): {
  objectId: string;
  recurrenceId: string | null;
  date: Date;
} {
  return { objectId: hit.object_id, recurrenceId: hit.recurrence_id, date: hitStart(hit) };
}
