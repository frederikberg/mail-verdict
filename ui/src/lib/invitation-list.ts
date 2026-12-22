/**
 * What the invitations list shows, from GET /calendar/invitations: three
 * sections of what waits for an answer, then the folded "Set aside" and
 * "From mail marked as spam" groups. The server decides what waits and
 * orders the items; this only sorts them into their places and words.
 * Pure: no React, no API client, so the tests reach it.
 */

import { allDayInstant } from "@/components/calendar/layout";
import { format } from "@/lib/dates";
import type { InvitationItem } from "@/types/api";

export const invitationKeys = {
  list: ["calendar-invitations", "list"] as const,
  count: ["calendar-invitations", "count"] as const,
};

export interface InvitationSection {
  kind: InvitationItem["kind"];
  title: string;
  items: InvitationItem[];
}

const SECTION_TITLES: Record<InvitationItem["kind"], string> = {
  needs_answer: "Waiting for your answer",
  pending_review: "Changed by the organizer",
  unfiled: "Not in a calendar",
};

export interface InvitationGroups {
  sections: InvitationSection[];
  setAside: InvitationItem[];
  fromSpam: InvitationItem[];
}

/** Each item in exactly one place: spam first (never counted, whatever
 * else it is), then set aside, then its kind's section. Empty sections are
 * left out; the server's order is kept inside each. */
export function groupInvitations(items: readonly InvitationItem[]): InvitationGroups {
  const byKind = new Map<InvitationItem["kind"], InvitationItem[]>();
  const setAside: InvitationItem[] = [];
  const fromSpam: InvitationItem[] = [];
  for (const item of items) {
    if (item.from_spam) fromSpam.push(item);
    else if (item.set_aside) setAside.push(item);
    else {
      if (!byKind.has(item.kind)) byKind.set(item.kind, []);
      byKind.get(item.kind)!.push(item);
    }
  }
  const sections = (["needs_answer", "pending_review", "unfiled"] as const)
    .filter((kind) => byKind.has(kind))
    .map((kind) => ({ kind, title: SECTION_TITLES[kind], items: byKind.get(kind)! }));
  return { sections, setAside, fromSpam };
}

/** "Mon 21 Dec, 15:30 - 16:30", the year added when it is not this one's. */
export function invitationWhen(
  start: string, end: string, allDay: boolean, now: Date = new Date(),
): string {
  if (allDay) {
    const first = allDayInstant(start);
    // An all-day end is exclusive: the last day is the one before it.
    const last = new Date(allDayInstant(end).getTime() - 1);
    const day = (d: Date) => format(d, d.getFullYear() === now.getFullYear() ? "EEE d MMM" : "EEE d MMM yyyy");
    return first.toDateString() === last.toDateString() || last < first
      ? `${day(first)}, all day`
      : `${day(first)} - ${day(last)}`;
  }
  const from = new Date(start);
  const to = new Date(end);
  const year = from.getFullYear() === now.getFullYear() ? "" : " yyyy";
  const sameDay = from.toDateString() === to.toDateString();
  return sameDay
    ? `${format(from, `EEE d MMM${year}`)}, ${format(from, "HH:mm")} - ${format(to, "HH:mm")}`
    : `${format(from, `EEE d MMM${year}, HH:mm`)} - ${format(to, `EEE d MMM${year}, HH:mm`)}`;
}

/** Who the item is from, as a person reads it. */
export function invitationFrom(item: InvitationItem): string | null {
  return item.organizer?.cn || item.organizer?.email || item.from_addr || null;
}

/** The line that says what the item is about, by kind. */
export function invitationLine(item: InvitationItem, now: Date = new Date()): string {
  const when = invitationWhen(item.start, item.end, item.all_day, now);
  if (item.kind === "pending_review" && item.method === "CANCEL") return `Cancelled: ${when}`;
  if (item.kind === "pending_review" && item.old_start && item.old_end) {
    return `${invitationWhen(item.old_start, item.old_end, item.all_day, now)} → ${when}`;
  }
  return when;
}

/** "Overlaps Dentist" or "Overlaps Dentist and 2 more", null when free. */
export function overlapLine(item: InvitationItem): string | null {
  const [first, ...rest] = item.overlaps;
  if (!first) return null;
  const title = first.summary || "(no title)";
  return rest.length === 0 ? `Overlaps ${title}` : `Overlaps ${title} and ${rest.length} more`;
}

/** Where an item is answered: an event owed an answer opens at its
 * occurrence, where its answer control is; a change, a cancellation and an
 * invitation in no calendar open their mail, whose card applies or files
 * them. */
export type InvitationTarget =
  | { kind: "event"; objectId: string; recurrenceId: string | null; date: Date }
  | { kind: "mail"; messageId: string }
  | null;

export function invitationTarget(item: InvitationItem): InvitationTarget {
  if (item.kind === "needs_answer" && item.object_id) {
    return {
      kind: "event",
      objectId: item.object_id,
      recurrenceId: item.recurrence_id,
      date: item.all_day ? allDayInstant(item.start) : new Date(item.start),
    };
  }
  if (item.message_id) return { kind: "mail", messageId: item.message_id };
  return null;
}

/** What a change to the invitations means for the cached list and count.
 * `calendar.invitations` and a set-aside answer carry the new count, which
 * is written as it is; `calendar.object` carries none, so the count is read
 * again -- it also covers what MailVerdict does not announce itself (an
 * answer given in another calendar app). The list is read again in every
 * case, whenever it is on screen. */
export interface InvitationRefresh {
  count: number | null;
  refetchCount: boolean;
  refetchList: true;
}

export function invitationRefresh(
  cause: "calendar.invitations" | "set-aside" | "calendar.object",
  payload?: { count?: unknown } | null,
): InvitationRefresh {
  const count = typeof payload?.count === "number" ? payload.count : null;
  if (cause === "calendar.object" || count === null) {
    return { count: null, refetchCount: true, refetchList: true };
  }
  return { count, refetchCount: false, refetchList: true };
}
