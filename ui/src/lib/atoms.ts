/** Jotai state atoms. */

import { atom } from "jotai";
import { lazyAtom, userAtomWithStorage, userLocalStorage } from "@/lib/user-storage";
import type { MailRowAction } from "@/types/api";

const LAST_ACCOUNT_ID_KEY = "mailverdict:last-account-id";
const LAST_FOLDER_ID_KEY = "mailverdict:last-folder-id";
const LAST_MAIL_VIEW_UNIFIED_KEY = "mailverdict:last-mail-view-unified";
const RECENT_UNIFIED_VIEWS_KEY = "mailverdict:recent-unified-views";

/** A raw, synchronous localStorage read, guarded for the static export's
 * Node prerender pass (no `window` there) the same way jotai's own
 * atomWithStorage guards it. Used only to compute the initial value of
 * the selection atoms below -- once that value exists, everything else
 * reads and writes the atom itself, never localStorage directly. */
function readLastVisited<T>(key: string, fallback: T): T {
  if (typeof window === "undefined") return fallback;
  try {
    const raw = userLocalStorage().getItem(key);
    return raw === null ? fallback : (JSON.parse(raw) as T);
  } catch {
    return fallback;
  }
}

/** Where to land before anything else runs: whichever mailbox was last
 * visited, read synchronously so it is already the atoms' own initial
 * value -- app-sidebar.tsx's own "nothing selected yet" auto-select
 * effects then simply never fire, rather than racing an effect here to
 * overwrite whatever they already picked. A `?account=`/`?folder=` in the
 * URL still wins over this: use-mail-url-sync.ts's cold-read effect
 * overwrites these atoms the moment it runs, always after module
 * initialisation. Unified takes priority when that was the last view --
 * mirroring recentUnifiedViewsAtom/lastMailViewWasUnifiedAtom below,
 * whose write side (useRecordLastMailbox, use-open-message.ts) keeps the
 * account/folder pair in step with them. */
function initialMailboxSelection(): {
  accountId: string | null;
  folderId: string | null;
  unifiedFolder: string | null;
} {
  if (readLastVisited(LAST_MAIL_VIEW_UNIFIED_KEY, false)) {
    const [lastUnified] = readLastVisited<string[]>(RECENT_UNIFIED_VIEWS_KEY, []);
    if (lastUnified) return { accountId: "unified", folderId: null, unifiedFolder: lastUnified };
  }
  return {
    accountId: readLastVisited<string | null>(LAST_ACCOUNT_ID_KEY, null),
    folderId: readLastVisited<string | null>(LAST_FOLDER_ID_KEY, null),
    unifiedFolder: null,
  };
}

let initialSelectionCache: ReturnType<typeof initialMailboxSelection> | null = null;

/** Computed on first use, after the signed-in user is known: the stored
 * selection belongs to that user. */
function initialSelection(): ReturnType<typeof initialMailboxSelection> {
  initialSelectionCache ??= initialMailboxSelection();
  return initialSelectionCache;
}

/**
 * Currently selected account ID.
 * Special value "unified" indicates the unified multi-account view.
 */
export const selectedAccountIdAtom = lazyAtom<string | null>(() => initialSelection().accountId);

/** Currently selected folder ID (single-account mode). */
export const selectedFolderIdAtom = lazyAtom<string | null>(() => initialSelection().folderId);

/** Currently selected unified folder name (unified view mode). */
export const selectedUnifiedFolderAtom = lazyAtom<string | null>(() => initialSelection().unifiedFolder);

/** Whether the unified view is active. */
export const isUnifiedViewAtom = atom<boolean>((get) => {
  return get(selectedAccountIdAtom) === "unified";
});

/** Currently selected mail ID */
export const selectedMailIdAtom = atom<string | null>(null);

/**
 * A one-shot signal: the message a fresh mail-list view should centre its
 * first page on, rather than starting at the newest edge -- set alongside
 * selectedMailIdAtom when a message is opened from somewhere that doesn't
 * know its place in the ordinary newest-first window (search, currently
 * the only such entry point). mail-list.tsx captures it once per list
 * identity and clears it immediately after, so it never survives past
 * the list it was meant for.
 *
 * threadId travels with it for the reveal step: in threaded mode the
 * server resolves `around` to the target's *thread's* representative
 * row, a different id from the message itself, so finding which loaded
 * row to scroll to needs the thread id, not the message id, to match on.
 */
export const pendingAroundMailIdAtom = atom<{ id: string; threadId: string } | null>(null);

/** The unified views the reader opened, by name, most recent first, and
 * whether the mail view last on screen was a unified one. Together they
 * decide where a message opened from outside its list lands -- see
 * use-open-message.ts -- and, read synchronously by
 * initialMailboxSelection() above, where a cold load with no `?account=`
 * in the URL restores its view to. Persisted, so a notification opening a
 * fresh window still knows; read on init, so the first message opened
 * there does not see the empty defaults. */
export const recentUnifiedViewsAtom = userAtomWithStorage<string[]>(
  RECENT_UNIFIED_VIEWS_KEY, [], { getOnInit: true },
);
export const lastMailViewWasUnifiedAtom = userAtomWithStorage<boolean>(
  LAST_MAIL_VIEW_UNIFIED_KEY, false, { getOnInit: true },
);

/** The last real account and folder visited (never "unified" -- that side
 * is recentUnifiedViewsAtom/lastMailViewWasUnifiedAtom above). Write-only
 * from every other file's perspective: useRecordLastMailbox
 * (use-open-message.ts) is the one place that sets these, mirroring the
 * live selection; initialMailboxSelection() above is the one place that
 * reads them, synchronously, at module load. Nothing else should
 * subscribe to these reactively -- a `useAtomValue` here would also
 * mount the storage-event listener atomWithStorage sets up for
 * cross-tab sync, which is not wanted for the account actually on
 * screen. */
export const lastAccountIdAtom = userAtomWithStorage<string | null>(LAST_ACCOUNT_ID_KEY, null);
export const lastFolderIdAtom = userAtomWithStorage<string | null>(LAST_FOLDER_ID_KEY, null);

/**
 * The most recent mail.new SSE arrival, by account/folder -- not a log,
 * just the latest one, since a mail-list watching for "is there something
 * newer than my own window" only needs to notice that the value changed,
 * not replay every arrival it missed while unmounted. A window that is
 * not at the newest edge (see find.md's non-tail obligations) must not
 * append a live arrival into itself -- this is what lets it count how
 * many it is missing instead, without holding a second subscription to
 * the event stream.
 */
export const mailArrivedAtom = atom<{
  accountId: string;
  folderId: string;
  messageId: string;
} | null>(null);

/** The thread id a reply/forward is currently in progress against, while
 * that reply has unsaved content -- null otherwise. useMailAction reads
 * this to decide whether a "leaves folder" action (trash, archive, move,
 * spam) taken on a message in that same thread, from somewhere else (a
 * row's own hover control, a keyboard shortcut), may still clear the
 * selection: doing so unmounts the reading pane, and with it the reply
 * box, discarding whatever was typed with no prompt at all.
 *
 * Keyed by thread id rather than by the single message either side would
 * otherwise have to agree on: a reply targets the reading pane's open
 * message, and matching on that message alone would still let trashing
 * another message of the same thread discard it. */
export const activeReplyDirtyForThreadIdAtom = atom<string | null>(null);

/** A pending selection that a dirty composer is currently holding up -- set
 * by requestSelectMailAtom below instead of writing selectedMailIdAtom
 * directly, and resolved by whichever composer is dirty (save, discard, or
 * cancel) writing selectedMailIdAtom itself once it is done, or clearing
 * this back to `undefined`.
 *
 * `undefined`, not `null`, is "nothing pending" -- a blocked navigation can
 * itself target `null` (closing the reading pane entirely, e.g. leaving
 * for another section of the app), and that has to stay distinguishable
 * from there being no pending selection at all. */
export const blockedMailSelectionAtom = atom<string | null | undefined>(undefined);

/** The only way to open a message, close the reading pane, or otherwise
 * change which message is selected. Write-only: it consults whatever
 * composer is dirty before letting the selection move, so the guard lives
 * once here rather than being re-derived at every call site -- a dirty
 * reply already discarded itself silently through more than one such site
 * before this existed, and the next site added would not have known to
 * ask either.
 *
 * A single-row action that removes the open message from its own folder
 * (trash, archive, spam, move) is a different question -- whether that
 * message's own thread has a reply in progress, which useMailAction
 * already answers itself -- and does not go through this atom. */
export const requestSelectMailAtom = atom(null, (get, set, next: string | null) => {
  if (get(activeReplyDirtyForThreadIdAtom) !== null) {
    set(blockedMailSelectionAtom, next);
    return;
  }
  set(selectedMailIdAtom, next);
});

/** Whether the mail list groups messages into conversations. Defaults on. */
export const threadedViewAtom = userAtomWithStorage<boolean>(
  "mailverdict:threaded",
  true,
);

/** A compose dialog can be asked to open from anywhere (a contact's email,
 * an event's "email the attendees", a `mailto:` link the browser routes
 * here, an undone send's own reopen) without owning its own trigger.
 * Everything after bodyHtml only matters for the last of those --
 * reopening what was staged for a reply, forward or draft-resend the same
 * way it was about to be sent, attachments and pasted images included,
 * rather than as a disconnected fresh message. unrestoredAttachments names
 * any attachment that could not be brought back, so the reopened composer
 * says so instead of looking complete. */
export const composeIntentAtom = atom<{
  accountId?: string;
  identityId?: string;
  to?: string[];
  cc?: string[];
  bcc?: string[];
  subject?: string;
  bodyHtml?: string;
  inReplyTo?: string;
  references?: string[];
  replacesMessageId?: string;
  attachments?: File[];
  inlineImages?: Array<{ contentId: string; file: File }>;
  unrestoredAttachments?: string[];
} | null>(null);

/** Asks the currently open message's own ReplyBox to start a reply,
 * reply-all or forward -- the keyboard shortcuts' only way to reach a component
 * mounted deep in the reading pane without lifting its whole state up here.
 * A nonce rather than a plain mode: the same mode pressed twice in a row
 * (or ReplyBox remounting on a different message with a stale value still
 * in the atom) must still register as a fresh request. */
export const requestReplyModeAtom = atom<{ mode: "reply" | "reply-all" | "forward"; nonce: number } | null>(
  null,
);

/** Asks the reading pane to open its "Move to..." picker for the message
 * currently open -- the move shortcut's counterpart to the toolbar button
 * that does the same thing. Same nonce reasoning as requestReplyModeAtom. */
export const requestMoveDialogAtom = atom<{ nonce: number } | null>(null);

/** Asks the bulk panel to open its own "Move to..." menu -- the move
 * shortcut's counterpart to requestMoveDialogAtom for a multi-selection,
 * where there is no single open message for that picker to act on. Same
 * nonce reasoning. */
export const requestBulkMoveMenuAtom = atom<{ nonce: number } | null>(null);

/** Asks the bulk panel to run one of its own quick actions (archive, trash,
 * spam, mark read/unread, star) -- the multi-selection keyboard shortcuts'
 * route to the exact same request the toolbar's own buttons send, so a
 * destructive action over a "select all" predicate still confirms with a
 * count first, the same as clicking the button would. */
export const requestBulkQuickActionAtom = atom<{ action: MailRowAction; nonce: number } | null>(
  null,
);

let bulkRequestNonce = 0;
let lastClaimedBulkRequest = 0;

/** Nonces for the two bulk requests above, from one counter: two presses
 * inside the same millisecond have to be two distinct requests, and a
 * clock reading cannot promise that. */
export function nextBulkRequestNonce(): number {
  bulkRequestNonce += 1;
  return bulkRequestNonce;
}

/** Claims a bulk request for exactly one consumer, synchronously. The
 * panel that reads these requests is mounted only while a selection is
 * live, and an action clears the selection -- so a per-component record
 * of what it has already run is reset by the unmount and replays the
 * request on the next selection, with no keypress behind it. Module state
 * rather than component state for the same reason it is checked here
 * rather than in an effect body: two panels can be mounted at once (the
 * compact one over a reading pane), and both would otherwise claim the
 * same request in one commit. */
export function claimBulkRequest(nonce: number): boolean {
  if (nonce <= lastClaimedBulkRequest) return false;
  lastClaimedBulkRequest = nonce;
  return true;
}

// --- Calendar ---

export type CalendarViewMode = "month" | "week" | "day" | "agenda";

/** The view actually on screen -- the week view has no mobile layout of
 * its own and is rendered as a single-day grid there instead, so a
 * stored preference of "week" is never what's showing on a phone. The
 * grid and the toolbar (title, selected tab) both need this rather than
 * the raw stored preference, or they disagree about what's on screen. */
export function effectiveCalendarView(
  view: CalendarViewMode,
  isMobile: boolean,
): CalendarViewMode {
  return isMobile && view === "week" ? "day" : view;
}

/** Persisted like threadedViewAtom -- a view preference, not server state. */
export const calendarViewAtom = userAtomWithStorage<CalendarViewMode>(
  "mailverdict:calendar-view",
  "week",
);

/** The date the calendar is anchored on -- what "Today", the mini-month and
 * the toolbar arrows all resolve against. Read-write: the month scroller
 * writes it back as the reader scrolls, everyone else writes it to navigate. */
export const calendarDateAtom = atom<Date>(new Date());

/** The day it is, moved on by use-today.ts while a calendar is on screen:
 * whatever marks today reads it, so a tab left open redraws over midnight. */
export const todayAtom = atom<Date>(new Date());

/** A press of Today: the day grid brings now into view, also when the day
 * itself was already on screen. A new number each press. */
export const scrollToNowAtom = atom<number>(0);

/** What Ctrl+Z takes back in the calendar -- the last move or resize -- and
 * the toast offering the same. */
export const calendarUndoAtom = atom<{ run: () => void; toastId: string } | null>(null);

/** The day to go back to once an event opened from outside the grid (the
 * invitations list) is closed again, and the day it took the calendar to. */
export const calendarReturnAtom = atom<{ from: Date; to: Date } | null>(null);

/** True while the range currently on screen (week, day or agenda -- month
 * reads its own chunk directly) came back truncated: the server's
 * expansion budget ran out before finishing every object. Written by
 * whichever range view is mounted (they are mutually exclusive under
 * calendar-page.tsx, so there is never more than one writer at a time),
 * cleared on that view's own unmount; the toolbar reads it to show the
 * same warning the month view already carries, without needing to know
 * which view is currently on screen. */
export const calendarTruncatedAtom = atom<boolean>(false);

/** What the calendar's event search field holds, and whether its results
 * cover the calendar right now: picking a result closes them over the
 * event it opened, and the words stay in the field. */
export const calendarSearchQueryAtom = atom<string>("");
export const calendarSearchOpenAtom = atom<boolean>(false);

/** Whether the calendar's Invitations sheet is open -- an atom so the
 * event popover can open it on an organizer's change held by mail. */
export const invitationsOpenAtom = atom<boolean>(false);

/** The event the popover/editor is currently open for. */
export const selectedEventAtom = atom<{
  objectId: string;
  recurrenceId: string | null;
} | null>(null);

/** Where the quick-view popover anchors -- the clicked chip's bounding
 * rect, captured at click time since chips live in many different views. */
export const eventPopoverAnchorAtom = atom<DOMRect | null>(null);

/** A Delete/Backspace press asks the popover to open its own delete
 * confirmation for the selected event -- the key handler and the popover's
 * confirmation state are not siblings, so this carries the request across
 * without either owning the other. A fresh object each press so the same
 * event can be requested twice in a row. */
export const eventDeleteRequestAtom = atom<{
  objectId: string;
  recurrenceId: string | null;
} | null>(null);

/** The day/week time grid's vertical zoom -- a multiplier over its base
 * hour height. Persisted like the view mode: a display preference, not
 * server state. Ctrl+wheel is the only writer. */
export const calendarZoomAtom = userAtomWithStorage<number>("mailverdict:calendar-zoom", 1);

/** The hour-of-day (a decimal, e.g. 8.5 for 08:30) currently at the top
 * of the day/week grid's viewport -- an identity to restore by, per the
 * scrolling skill, rather than a remembered pixel offset that would be
 * meaningless at a different zoom. null until the grid has measured its
 * own first scroll position. */
export const calendarScrollHourAtom = userAtomWithStorage<number | null>(
  "mailverdict:calendar-scroll-hour", null,
);

/** The day (yyyy-mm-dd) that hour was stored on: a place kept from another
 * day says nothing about now. */
export const calendarScrollDayAtom = userAtomWithStorage<string | null>(
  "mailverdict:calendar-scroll-day", null,
);

/** The calendar a new event's editor most recently opened on, kept
 * distinct from settings.calendar.default_calendar_id -- that one is an
 * explicit choice on the Settings page and means something else. This is
 * a display preference the same as the view mode above, not server
 * state, so it lives here rather than round-tripping to the database. */
export const lastCreatedCalendarIdAtom = userAtomWithStorage<string | null>(
  "mailverdict:last-created-calendar", null,
);

// --- Contacts ---

export const selectedContactIdAtom = atom<string | null>(null);

/** The message someone explicitly marked unread, whichever surface they used
 * -- a row's hover control, the reading pane's own button, a keyboard
 * shortcut. The reading pane's auto-mark-read effect consults it so that its
 * reaction to the unread flip does not immediately undo the action; it is
 * cleared once a different message is open, so reopening the original later
 * is a fresh look at it. One writer, one reader: a marker kept per surface
 * covers only the surfaces that remembered to set it. */
export const explicitlyUnreadMailIdAtom = atom<string | null>(null);
