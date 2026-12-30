/**
 * Whether the screen says "Mail since 03:02 is still arriving".
 *
 * It appears when the server has been locked for a moment, so that an unlock
 * nobody would notice stays unnoticed, and stays after the unlock while the
 * mail of the gap comes in.
 */

import { isYesterday, isToday, format } from "date-fns";

/** How long the server stays locked before anything is said. */
const UNNOTICED_MS = 1500;
/** Quiet for this long after the last arrival: caught up. */
const QUIET_MS = 8000;
/** At the latest this long after the unlock when nothing arrived. */
const NOTHING_CAME_MS = 40_000;
/** The same where the mailboxes themselves say whether they were compared
 * (`noteCaughtUp`): one that never gets there must not hold the line for good. */
const NEVER_SAID_MS = 600_000;

export interface Gap {
  /** The last moment the server worked on this person's mail, if known. */
  since: string | null;
  noticedAt: number;
  openedAt: number | null;
  lastArrivalAt: number | null;
  /** When every mailbox had been compared with its mail server again. */
  caughtUpAt: number | null;
}

/** When the line comes up and when it goes; `Infinity` while still locked. */
export function shownBetween(gap: Gap): [number, number] {
  const from = gap.noticedAt + UNNOTICED_MS;
  if (gap.openedAt === null) return [from, Infinity];
  if (gap.openedAt < from) return [from, from];
  if (gap.since !== null) return [from, gap.caughtUpAt ?? gap.openedAt + NEVER_SAID_MS];
  return [
    from,
    gap.lastArrivalAt === null ? gap.openedAt + NOTHING_CAME_MS : gap.lastArrivalAt + QUIET_MS,
  ];
}

/** The line itself: the time alone today, the day with it otherwise. */
export function catchingUpText(since: string | null): string {
  if (since === null) return "Mail is still arriving";
  const at = new Date(since);
  const time = format(at, "HH:mm");
  if (isToday(at)) return `Mail since ${time} is still arriving`;
  if (isYesterday(at)) return `Mail since yesterday ${time} is still arriving`;
  return `Mail since ${format(at, "d MMM")}, ${time} is still arriving`;
}

/** Whether every mailbox was compared with its mail server since `since`. One
 * that cannot reach it is not waited for: nothing of it is arriving. */
export function allCompared(
  since: string,
  mailboxes: readonly { state: string; last_full_sync: string | null }[],
): boolean {
  return mailboxes.every(
    (box) =>
      box.state === "error" || box.state === "disabled" ||
      (box.last_full_sync !== null && Date.parse(box.last_full_sync) > Date.parse(since)),
  );
}

export interface CatchingUp {
  shown: boolean;
  since: string | null;
  /** Unlocked: the mail of the gap can come in. */
  isOpen: boolean;
}

const NOTHING: CatchingUp = { shown: false, since: null, isOpen: false };

let gap: Gap | null = null;
let current: CatchingUp = NOTHING;
let timer: ReturnType<typeof setTimeout> | null = null;
const listeners = new Set<() => void>();

function settle(): void {
  if (timer !== null) clearTimeout(timer);
  timer = null;
  let next = NOTHING;
  if (gap !== null) {
    const now = Date.now();
    const [from, until] = shownBetween(gap);
    if (now >= until) gap = null;
    else {
      if (now >= from) next = { shown: true, since: gap.since, isOpen: gap.openedAt !== null };
      const change = now < from ? from : until;
      if (change !== Infinity) timer = setTimeout(settle, change - now);
    }
  }
  if (next.shown === current.shown && next.since === current.since && next.isOpen === current.isOpen) return;
  current = next;
  for (const listener of listeners) listener();
}

/** The server turned out to be locked. */
export function noteLocked(since: string | null): void {
  gap = gap?.openedAt === null
    ? { ...gap, since: since ?? gap.since }
    : { since: since ?? gap?.since ?? null, noticedAt: Date.now(), openedAt: null, lastArrivalAt: null, caughtUpAt: null };
  settle();
}

/** A device unlocked it. */
export function noteOpened(): void {
  if (gap === null || gap.openedAt !== null) return;
  gap = { ...gap, openedAt: Date.now() };
  settle();
}

/** Mail came in, or a folder was brought up to date. */
export function noteArrival(): void {
  if (gap === null || gap.openedAt === null) return;
  gap = { ...gap, lastArrivalAt: Date.now() };
  settle();
}

/** Every mailbox was compared with its mail server again. */
export function noteCaughtUp(): void {
  if (gap === null || gap.openedAt === null) return;
  gap = { ...gap, caughtUpAt: Date.now() };
  settle();
}

export function catchingUp(): CatchingUp {
  return current;
}

export function subscribeCatchingUp(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}
