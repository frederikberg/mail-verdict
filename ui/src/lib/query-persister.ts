/**
 * TanStack Query localStorage persister.
 *
 * Persists query cache to localStorage for instant page loads.
 * Ephemeral queries (SSE connection, selection state) are excluded via
 * shouldDehydrateQuery in the persist options.
 */

import { createSyncStoragePersister } from "@tanstack/query-sync-storage-persister";
import { QUERY_CACHE_KEY, answersStorage, scopedKey } from "@/lib/user-storage";

/** Queries matching these key prefixes are not persisted. A conversation
 * ("thread") carries every message's body and is also fetched ahead of
 * opening, so persisting them grows the stored cache with mail nobody
 * opened -- the same quota failure the mail list is excluded for below --
 * and the reading pane refetches a stale one anyway. An assistant chat's
 * transcript ("assistant-items") grows the same way with every item. */
const EPHEMERAL_PREFIXES = ["sse", "unlock", "selection", "thread", "assistant-items"];

/**
 * The mail list's own infinite queries -- ["mails", ...] for a single
 * account/folder, ["unified", "mails", ...] for the cross-account view --
 * grow without bound while a folder is scrolled: measured at roughly 615
 * bytes per message, a large folder crosses a typical browser storage quota
 * well before it finishes loading. The persister is built with no retry and
 * its own source swallows the resulting quota error with no log, so
 * persistence then stops silently and every later load restores whatever
 * snapshot last fit. The list refetches on mount anyway (staleTime 30s), so
 * persisting it buys almost nothing. Excluded by exact key shape rather than
 * by the "unified" prefix alone, which also covers the small unified folder
 * tree -- that one is worth persisting.
 */
export function isMailListQuery(queryKey: readonly unknown[]): boolean {
  return queryKey[0] === "mails" || (queryKey[0] === "unified" && queryKey[1] === "mails");
}

/**
 * Calendar-event month chunks -- `["calendar-events", "2026-09"]`, per
 * hooks/use-events.ts's eventKeys.chunk. Persisting these buys nothing:
 * SSE keeps them fresh (see use-sse.ts's calendar.object handling) and
 * they're cheap to re-fetch, but scrolling the month view can build up
 * years' worth of them, and every one is re-serialised into localStorage
 * on each throttled write -- the same unbounded-growth shape the mail list
 * is excluded for above, just discovered on the calendar side later.
 * Excluded by exact key shape rather than by prefix alone, so it doesn't
 * also catch `["calendar-event", id]` (singular -- the detail cache,
 * small and worth persisting) or `["calendars"]`/`["calendar-links"]`.
 */
function isCalendarEventChunkQuery(queryKey: readonly unknown[]): boolean {
  return queryKey[0] === "calendar-events";
}

export function isEphemeralQuery(queryKey: readonly unknown[]): boolean {
  const first = queryKey[0];
  // Who is signed in is always asked of the server, never restored from a copy.
  if (first === "me") return true;
  // Nor is the assistant's state: a stored count of waiting chats would claim
  // a chat still waits that was answered while the app was closed.
  if (first === "assistant" && queryKey[1] === "state") return true;
  if (isMailListQuery(queryKey) || isCalendarEventChunkQuery(queryKey)) return true;
  if (typeof first !== "string") return false;
  return EPHEMERAL_PREFIXES.some((p) => first.startsWith(p));
}

/**
 * Whether a query goes into the stored cache. Restoring the cache restarts
 * every query's garbage-collection clock, so an entry for a screen opened
 * once (settings, a contact) would otherwise be carried over on every load
 * for as long as the app is used daily -- its age is judged by when its data
 * was fetched, not by when the cache was last written.
 */
export function shouldPersistQuery(
  query: { queryKey: readonly unknown[]; state: { status: string; dataUpdatedAt: number } },
  now: number,
): boolean {
  return (
    query.state.status === "success" &&
    now - query.state.dataUpdatedAt < PERSIST_MAX_AGE &&
    !isEphemeralQuery(query.queryKey)
  );
}

/** The stored query cache of the signed-in user; null where there is no
 * localStorage (the static export's prerender). */
export function createQueryPersister() {
  if (typeof window === "undefined") return null;
  return createSyncStoragePersister({
    storage: answersStorage(),
    key: scopedKey(QUERY_CACHE_KEY),
    throttleTime: 1000,
  });
}

/** Max age for persisted cache entries (24 hours). */
export const PERSIST_MAX_AGE = 1000 * 60 * 60 * 24;
