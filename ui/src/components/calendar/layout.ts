/**
 * Pure layout functions for the calendar views: no React, no DOM, unit
 * testable on plain data. Every view (month, day/week, agenda, popover)
 * derives an event's visual state from `deriveEventLook` so they cannot
 * disagree about what an event is.
 */

import type { MouseEvent } from "react";
import type { EventInstance } from "@/types/api";

/** Whether the viewer organises this event, for the calendar identity given.
 *
 * An event with no ORGANIZER at all is a purely local one -- always the
 * viewer's own. Otherwise, organising it means the ORGANIZER address matches
 * the identity the calendar itself is linked to, not merely that a field is
 * absent -- an event you were invited to also carries an ORGANIZER, and
 * comparing it against nothing would call every guest the organiser. */
export function isEventOrganizedBySelf(
  organizer: EventInstance["organizer"],
  identityEmail: string | null | undefined,
): boolean {
  if (organizer === null) return true;
  if (!identityEmail) return false;
  return organizer.email.toLowerCase() === identityEmail.toLowerCase();
}

/** Shared by every view that can open the event popover -- the click event
 * is optional so a keyboard activation or a programmatic selection can omit
 * it, falling back to whatever anchor the caller already knows. */
export type SelectEventHandler = (
  objectId: string,
  recurrenceId: string | null,
  evt?: MouseEvent,
) => void;

/** Width of the month view's week-number gutter -- shared by the scroller's
 * header and each week row so the two stay aligned. */
export const WEEK_NUMBER_GUTTER_WIDTH = 28;

/** The calendar day an all-day event's dtstart/dtend names, as a local
 * midnight Date. RFC 5545 VALUE=DATE carries no zone at all, and the API
 * always encodes such a value as literal UTC midnight of the day it
 * names (see calendar/ical.py's _to_datetime) -- so the day has to be
 * read from the UTC date components, never from the instant's reading in
 * the viewer's own zone. Reading it the ordinary way places a multi-day
 * event a day late east of UTC and every all-day event a day early west
 * of it, since the same stored instant crosses local midnight either
 * way. A timed value, including one that merely spans midnight, is left
 * to its own ordinary instant-based placement, which already accounts
 * for the viewer's zone correctly. */
export function allDayInstant(iso: string): Date {
  const d = new Date(iso);
  return new Date(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate());
}

/** Whether an event is drawn as a bar over its days rather than as a block at
 * its hours: an all-day one, and a timed one lasting a day or more. A shorter
 * one that crosses midnight stays a timed event. */
export function drawnAsBar(event: Pick<EventInstance, "all_day" | "dtstart" | "dtend">): boolean {
  return event.all_day || Date.parse(event.dtend) - Date.parse(event.dtstart) >= 24 * 60 * 60_000;
}

// --- Month view: spanning-bar lane assignment ---

export interface SpanningItem {
  key: string;
  /** Day index within the week, 0 (Monday) .. 6 (Sunday), inclusive. */
  startCol: number;
  endCol: number;
}

export interface LanedItem<T extends SpanningItem> {
  item: T;
  lane: number;
}

/**
 * Interval-graph colouring: sort by start then duration descending, and
 * greedily give each item the lowest lane whose current occupant has
 * already ended. Used for all-day/multi-day bars across a week row, and
 * reused for the day/week all-day tray.
 */
export function assignLanes<T extends SpanningItem>(items: T[]): LanedItem<T>[] {
  const sorted = [...items].sort((a, b) => {
    if (a.startCol !== b.startCol) return a.startCol - b.startCol;
    return b.endCol - b.startCol - (a.endCol - a.startCol);
  });

  // laneEnd[lane] = the endCol of the item currently occupying that lane.
  const laneEnd: number[] = [];
  const result: LanedItem<T>[] = [];

  for (const item of sorted) {
    let lane = laneEnd.findIndex((end) => end < item.startCol);
    if (lane === -1) {
      lane = laneEnd.length;
      laneEnd.push(item.endCol);
    } else {
      laneEnd[lane] = item.endCol;
    }
    result.push({ item, lane });
  }

  return result;
}

// --- Day/week view: overlap packing over a single day's timed events ---

export interface TimedItem {
  key: string;
  /** Minutes from midnight. */
  startMin: number;
  endMin: number;
}

export interface PackedItem<T extends TimedItem> {
  item: T;
  /** 0-indexed column within its overlap cluster. */
  column: number;
  /** Total columns in that cluster -- width is `1 / columns`. */
  columns: number;
  /** True when nothing occupies the column immediately to its right for the
   * item's whole duration, so it may visually expand into it. */
  expandable: boolean;
}

/**
 * Interval partitioning: walk events sorted by start, keeping the set of
 * currently-open events, and give each the lowest column index free at its
 * start. The cluster's column count is the high-water mark of concurrently
 * open events while any of its members were open.
 */
export function packColumns<T extends TimedItem>(items: T[]): PackedItem<T>[] {
  if (items.length === 0) return [];

  const sorted = [...items].sort((a, b) => a.startMin - b.startMin || a.endMin - b.endMin);

  // Cluster items that transitively overlap, so column counts are computed
  // per connected component rather than across the whole day.
  const clusters: T[][] = [];
  let current: T[] = [sorted[0]];
  let clusterMax = sorted[0].endMin;

  for (let i = 1; i < sorted.length; i++) {
    const item = sorted[i];
    if (item.startMin < clusterMax) {
      current.push(item);
      clusterMax = Math.max(clusterMax, item.endMin);
    } else {
      clusters.push(current);
      current = [item];
      clusterMax = item.endMin;
    }
  }
  clusters.push(current);

  const result: PackedItem<T>[] = [];

  for (const cluster of clusters) {
    // openUntil[col] = the endMin of the item currently holding that column.
    const openUntil: number[] = [];
    const assigned: { item: T; column: number }[] = [];

    for (const item of cluster) {
      let column = openUntil.findIndex((end) => end <= item.startMin);
      if (column === -1) {
        column = openUntil.length;
        openUntil.push(item.endMin);
      } else {
        openUntil[column] = item.endMin;
      }
      assigned.push({ item, column });
    }

    const columns = openUntil.length;

    for (const { item, column } of assigned) {
      const expandable = !cluster.some(
        (other) =>
          other !== item &&
          assigned.find((a) => a.item === other)!.column > column &&
          other.startMin < item.endMin &&
          item.startMin < other.endMin,
      );
      result.push({ item, column, columns, expandable });
    }
  }

  return result;
}

// --- Event visual state: one computation, every surface reads it ---

export type EventPresence = "solid" | "hollow" | "hatched" | "declined";

export interface EventLook {
  presence: EventPresence;
  cancelled: boolean;
  pending: boolean;
  failed: boolean;
  recurring: boolean;
  isException: boolean;
  replyNotSent: boolean;
  readOnly: boolean;
}

/** Derives every visual flag an event chip, grid block, agenda row or
 * popover needs from one instance, so they cannot disagree. */
export function deriveEventLook(instance: EventInstance): EventLook {
  const isOrganizer = instance.organizer === null;
  const partstat = instance.partstat;

  let presence: EventPresence = "solid";
  if (partstat === "declined") {
    presence = "declined";
  } else if (partstat === "tentative") {
    presence = "hatched";
  } else if (partstat === "needs-action" && !isOrganizer) {
    presence = "hollow";
  }

  const replyNotSent =
    partstat !== null &&
    partstat !== "needs-action" &&
    instance.own_reply !== null &&
    instance.own_reply.outbox_status === "dead";

  return {
    presence,
    cancelled: instance.status === "cancelled",
    pending: instance.pending,
    failed: instance.sync_error !== null,
    recurring: instance.is_recurring,
    isException: instance.is_exception,
    replyNotSent,
    readOnly: instance.read_only,
  };
}
