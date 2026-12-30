/**
 * Taking mail actions: turning a click or a key into intents, moving the
 * reading pane on, offering undo, and telling the person what came of it.
 *
 * Every surface that acts on mail -- a row's controls, the reading pane's
 * toolbar, keyboard shortcuts, drag and drop, the bulk panel, spam review --
 * goes through useMailAction, so the next message
 * opened, the undo step and the toast are decided once. Folder-wide actions
 * over a predicate are the exception: nothing client-side knows which
 * messages they cover (use-selection.ts).
 */

import { useCallback, useEffect } from "react";
import { type InfiniteData, type Query, type QueryClient, useQueryClient } from "@tanstack/react-query";
import { useAtom, useAtomValue, useSetAtom } from "jotai";
import { api } from "@/lib/api";
import { mailKeys, refreshMailViews, refreshThreads, threadQueryOptions } from "@/hooks/use-mails";
import { useToast } from "@/hooks/use-toast";
import { activeReplyDirtyForThreadIdAtom, explicitlyUnreadMailIdAtom, selectedMailIdAtom } from "@/lib/atoms";
import { doneSentence } from "@/lib/action-words";
import { folderDisplayName } from "@/lib/folders";
import { newIdempotencyKey } from "@/lib/idempotency-key";
import { kickDrainer, startDrainer } from "@/lib/intent-drainer";
import {
  addIntents,
  currentTabId,
  dropUndoFor,
  getLedgerSnapshot,
  projectableIntents,
  requestUndo,
  restartIntent,
  retireIntents,
  subscribeLedger,
  takeUndo,
} from "@/lib/intent-ledger";
import { markKeptWhileUnread } from "@/lib/mail-list-window";
import {
  ACTION_LABELS,
  ROW_SNAPSHOT_LIMIT,
  isUndoable,
  intentLeaves,
  mayHaveLanded,
  projectRows,
  projectThreadMessages,
  rulingMoves,
  type IntentAction,
  type IntentMessage,
  type MailIntent,
  type UndoEntry,
} from "@/lib/mail-intents";
import { isMailListQuery } from "@/lib/query-persister";
import { readTimeOf } from "@/lib/read-clock";
import { type MailNavDirection, mailNavDirectionAtom } from "@/store/mail-nav-atom";
import { folderKeys } from "@/hooks/use-folders";
import { settingsKeys } from "@/hooks/use-settings";
import type { FolderResponse, MessageSummary, ThreadResponse } from "@/types/api";

/** Actions whose undo is offered in a toast the moment they are taken --
 * the ones that take a message out of sight. Every undoable action can
 * also be taken back with Ctrl+Z. */
const TOASTED_ACTIONS: ReadonlySet<IntentAction> = new Set([
  "archive", "trash", "spam", "not_spam", "move",
]);

/** The toast offering undo for an intent, closed if the intent fails. */
const undoToastByIntent = new Map<string, string>();

/** The same toast by undo step, closed once that step is undone. */
const undoToastByEntry = new Map<string, string>();

/** A mail's subject as the toast's second line, shortened to a few words. */
function subjectLine(row: MessageSummary | undefined): string | undefined {
  const subject = row?.subject?.trim();
  if (!subject) return undefined;
  return subject.length > 48 ? `${subject.slice(0, 47).trimEnd()}…` : subject;
}

/** The name a move's target folder is drawn with, from the folders loaded. */
function folderNameOf(qc: QueryClient, accountId: string, folderId: string): string | undefined {
  const folder = qc.getQueryData<FolderResponse[]>(folderKeys.list(accountId))?.find((f) => f.id === folderId);
  return folder ? folderDisplayName(folder) : undefined;
}

/** Whether the server marks mail read as this action files it: the person's
 * setting, for what goes to Archive or Junk. */
function filesAsRead(
  qc: QueryClient, accountId: string, action: IntentAction, targetFolderId: string | undefined,
): boolean {
  const role = action === "move"
    ? qc.getQueryData<FolderResponse[]>(folderKeys.list(accountId))?.find((f) => f.id === targetFolderId)?.special_use
    : action === "archive" ? "archive" : action === "spam" ? "junk" : undefined;
  if (role !== "archive" && role !== "junk") return false;
  const settings = qc.getQueryData<Record<string, unknown>>(settingsKeys.category("mail"));
  return settings?.mark_read_on_file_to_archive_or_junk !== false;
}

/** How many messages the conversation of `mailId` holds, as last seen. */
function conversationSizeOf(qc: QueryClient, mailId: string, row: MessageSummary | undefined): number {
  const thread = qc
    .getQueriesData<ThreadResponse>({ queryKey: mailKeys.allThreads() })
    .find(([, data]) => data?.messages.some((m) => m.id === mailId))?.[1];
  return thread?.messages.length ?? row?.thread_count ?? 1;
}

interface CachedRow {
  row: MessageSummary;
  readAt: number;
  /** The newest `as_of` of any list page holding it. */
  listedAt: string | null;
}

/** Every row the client holds, freshest copy of each: lists, the quick
 * filter's results and conversations. */
function cachedRows(qc: QueryClient): Map<string, CachedRow> {
  const rows = new Map<string, CachedRow>();
  const consider = (row: MessageSummary, readAt: number, asOf?: string | null) => {
    const held = rows.get(row.id);
    let listedAt = held?.listedAt ?? null;
    if (asOf && (listedAt === null || Date.parse(asOf) > Date.parse(listedAt))) listedAt = asOf;
    rows.set(row.id, !held || held.readAt < readAt ? { row, readAt, listedAt } : { ...held, listedAt });
  };
  for (const query of qc.getQueryCache().getAll()) {
    const key = query.queryKey;
    const readAt = readTimeOf(key, query.state.dataUpdatedAt);
    if (isMailListQuery(key) || key[0] === "search") {
      const data = query.state.data as
        | InfiniteData<{
            messages?: MessageSummary[]; items?: MessageSummary[]; as_of?: string | null;
          }>
        | undefined;
      for (const page of data?.pages ?? []) {
        for (const row of page.messages ?? page.items ?? []) consider(row, readAt, page.as_of);
      }
    } else if (key[0] === "thread") {
      for (const message of (query.state.data as ThreadResponse | undefined)?.messages ?? []) {
        consider(message, readAt);
      }
    }
  }
  return rows;
}

/** A message as the person last saw it -- its freshest cached row with
 * every intent already taken on it applied. */
function snapshotMessage(
  cached: ReadonlyMap<string, CachedRow>, intents: readonly MailIntent[], id: string,
  keepRow: boolean, seenIn?: string, shownThrough?: string,
): IntentMessage {
  const found = cached.get(id);
  if (!found) return { id, folderId: seenIn ?? null, isSeen: true, isFlagged: false, threadId: null };
  const [seen] = projectThreadMessages([found.row], intents, found.readAt);
  return {
    id, folderId: seen.folder_id, isSeen: seen.is_seen, isFlagged: seen.is_flagged,
    threadId: found.row.thread_id, listedAt: found.listedAt ?? shownThrough,
    row: keepRow ? found.row : undefined,
  };
}

/**
 * The message that should take the reader's place when `mailId` leaves the
 * list: its neighbour in `direction`, or the one on the other side when
 * there is nothing that way. Read from the list someone is looking at, as
 * shown, so a message another pending action already took away is never
 * chosen.
 */
function neighbourOf(
  qc: QueryClient, mailId: string, direction: MailNavDirection,
  isLeaving: (row: MessageSummary) => boolean,
): string | null {
  const intents = projectableIntents(getLedgerSnapshot());
  const lists = qc
    .getQueryCache()
    .findAll({ predicate: (q) => isMailListQuery(q.queryKey) || q.queryKey[0] === "search" })
    .sort((a, b) => b.getObserversCount() - a.getObserversCount());
  for (const query of lists) {
    const data = query.state.data as
      | InfiniteData<{ messages?: MessageSummary[]; items?: MessageSummary[] }>
      | undefined;
    const rows = data?.pages?.flatMap((page) => page.messages ?? page.items ?? []) ?? [];
    if (!rows.some((r) => r.id === mailId)) continue;
    const shown = projectRows(rows, intents, {
      readAt: readTimeOf(query.queryKey, query.state.dataUpdatedAt),
      scopeFolderIds: null, threaded: false, hasMore: true,
    });
    const ids = shown.map((r) => r.id);
    const at = ids.indexOf(mailId);
    if (at < 0) continue;
    const step = direction === "older" ? 1 : -1;
    // In a list of single mails the others of its conversation go with it.
    const next = (by: number) => {
      let i = at + by;
      while (i >= 0 && i < shown.length && isLeaving(shown[i])) i += by;
      return ids[i];
    };
    return next(step) ?? next(-step) ?? null;
  }
  return null;
}

export interface MailActionInput {
  accountId: string;
  mailIds: string[];
  action: IntentAction;
  targetFolderId?: string;
  /** Confirms an expunge whose message is already in the glacier -- the
   * only copy that exists. Ignored by the server for every other message. */
  confirmed?: boolean;
  /** Sent through the bulk endpoint even for one message. */
  bulk?: boolean;
  /** Each id is a conversation row standing for its whole conversation. */
  expandThreads?: boolean;
  /** With expandThreads: the newest `mirrored_at` the caller showed, for a
   * conversation no list on this page holds. */
  shownThrough?: string;
  /** Where the caller showed each message, for one no cached list holds. */
  seenFolderIds?: Record<string, string>;
}

export interface PerformOptions {
  /** Whether Ctrl+Z and a toast may take this back. Off for what the
   * application does on its own, such as marking an opened message read. */
  undoable?: boolean;
}

/**
 * Undo a step: the one named, or the newest this tab took. The tab that
 * sends carries it out once every intent in it has an answer
 * (intent-drainer.ts); until then the step stops showing at once. Returns
 * the step's label.
 */
export function undoMailAction(entryId?: string): UndoEntry | null {
  const entry = takeUndo(entryId, entryId ? undefined : currentTabId());
  if (!entry) return null;
  requestUndo(entry);
  kickDrainer();
  return entry;
}


/** Send a failed intent again. */
export function retryIntent(id: string): void {
  const intent = getLedgerSnapshot().intents.find((i) => i.id === id);
  restartIntent(id, { resend: intent ? mayHaveLanded(intent) : false });
  kickDrainer();
}

/** Send an intent held for being old, now the person has confirmed it. */
export function sendHeldIntent(id: string): void {
  restartIntent(id, { resend: true });
  kickDrainer();
}

/** Give up on a failed or held intent -- undone instead, once its answer
 * is known, if a request of it may have landed. */
export function discardIntent(id: string): void {
  const { intents, undo } = getLedgerSnapshot();
  const intent = intents.find((i) => i.id === id);
  if (!intent || !mayHaveLanded(intent)) {
    retireIntents([id]);
    return;
  }
  const copy = undo.flatMap((e) => e.intents).find((i) => i.id === id) ?? intent;
  dropUndoFor(id);
  requestUndo({
    id: newIdempotencyKey(), label: "Discarded", createdAt: Date.now(),
    originTab: currentTabId(), intents: [{ ...intent, messages: copy.messages }],
  });
  kickDrainer();
}

/** Record the intents one user action makes, and send them. */
export function useMailAction() {
  const qc = useQueryClient();
  // Selected mail lives in the same store every action initiator (list row,
  // reading pane, bulk toolbar) reads from, so moving it on here reaches all
  // of them: once the open message leaves its folder, nothing keeps acting
  // on it under a reading pane that still shows its old content -- except a
  // reply or forward in progress against its thread, which unmounting the
  // pane would take down too.
  const [selectedMailId, setSelectedMailId] = useAtom(selectedMailIdAtom);
  const activeReplyDirtyForThreadId = useAtomValue(activeReplyDirtyForThreadIdAtom);
  const setExplicitlyUnread = useSetAtom(explicitlyUnreadMailIdAtom);
  const navDirection = useAtomValue(mailNavDirectionAtom);
  const { push: pushToast } = useToast();

  /** Several inputs are one user action -- one undo step, one toast. */
  const performAll = useCallback(
    (inputs: MailActionInput[], { undoable = true }: PerformOptions = {}) => {
      const nonEmpty = inputs.filter((input) => input.mailIds.length > 0);
      if (nonEmpty.length === 0) return;
      const { action } = nonEmpty[0];
      const allIds = nonEmpty.flatMap((input) => input.mailIds);
      const now = Date.now();
      const tab = currentTabId();

      // Recorded before the intent, so the reading pane's auto-read effect
      // sees it in the same render as the unread flip that effect reacts to.
      for (const id of allIds) {
        if (action === "mark_unread") setExplicitlyUnread(id);
        if (action === "mark_read") {
          setExplicitlyUnread((cur) => (cur === id ? null : cur));
          // An unread-only window keeps showing this row until the reader
          // navigates away -- see keptWhileUnreadIds' own doc comment.
          markKeptWhileUnread(id);
        }
      }

      const cached = cachedRows(qc);
      const current = projectableIntents(getLedgerSnapshot());
      let snapshots = 0;
      const intents: MailIntent[] = nonEmpty.flatMap((input) => {
        const intent: MailIntent = {
          id: newIdempotencyKey(),
          accountId: input.accountId,
          action: input.action,
          targetFolderId: input.targetFolderId,
          confirmed: input.confirmed,
          landsRead: filesAsRead(qc, input.accountId, input.action, input.targetFolderId),
          messages: input.mailIds.map((id) =>
            snapshotMessage(
              cached, current, id, snapshots++ < ROW_SNAPSHOT_LIMIT, input.seenFolderIds?.[id],
              input.shownThrough,
            )),
          bulk: input.bulk ?? input.mailIds.length > 1,
          expandThreads: input.expandThreads,
          createdAt: now,
          state: "pending",
          attempts: 0,
          notBefore: now,
          generation: 0,
          originTab: tab,
          updatedAt: now,
        };
        const ruling = input.action;
        if (ruling !== "spam" && ruling !== "not_spam") return [intent];
        // A ruling that leaves a message where it is is its own intent, so
        // the ones that do move can still be hidden and undone.
        const roles = new Map(
          (qc.getQueryData<FolderResponse[]>(folderKeys.list(input.accountId)) ?? [])
            .map((f) => [f.id, f.special_use]),
        );
        const moves = (m: IntentMessage) =>
          rulingMoves(
            ruling, m.folderId ? roles.get(m.folderId) : undefined, cached.get(m.id)?.row.verdict_is_spam,
          );
        const moving = intent.messages.filter(moves);
        const staying = intent.messages.filter((m) => !moves(m));
        return [
          ...(moving.length > 0 ? [{ ...intent, messages: moving }] : []),
          ...(staying.length > 0
            ? [{ ...intent, id: newIdempotencyKey(), messages: staying, staysInPlace: true }]
            : []),
        ];
      });

      const leaving = intents.filter(intentLeaves);
      const openRow = selectedMailId ? cached.get(selectedMailId)?.row : undefined;
      // The open mail, or the row of a whole conversation it is part of.
      const takesOpen = leaving.flatMap((i) =>
        i.messages.filter(
          (m) =>
            m.id === selectedMailId ||
            (i.expandThreads && openRow && m.threadId === openRow.thread_id && m.folderId === openRow.folder_id),
        ),
      )[0];
      if (selectedMailId && takesOpen) {
        // A reply or forward in progress against this message's thread
        // must not be discarded by unmounting the reading pane under it.
        // Matched on the thread: the pane's open message may be an older
        // one of the conversation the reply is not addressed to.
        const hasDirtyReply =
          takesOpen.threadId !== null && takesOpen.threadId === activeReplyDirtyForThreadId;
        if (!hasDirtyReply) {
          // Read before the intent is recorded, off the list as shown.
          setSelectedMailId(allIds.length === 1 ? neighbourOf(qc, takesOpen.id, navDirection, (row) =>
                leaving.some((i) => i.expandThreads && i.messages.some(
                  (m) => m.threadId === row.thread_id && m.folderId === row.folder_id,
                ))) : null);
        }
      }

      const first = cached.get(allIds[0])?.row;
      const [{ accountId, targetFolderId, expandThreads }] = nonEmpty;
      const label = doneSentence({
        action,
        count: allIds.length,
        wholeConversations: !!expandThreads,
        conversationSize: allIds.length > 1
          ? 1
          : expandThreads && first?.thread_count
            ? first.thread_count
            : conversationSizeOf(qc, allIds[0], first),
        folderName: targetFolderId ? folderNameOf(qc, accountId, targetFolderId) : undefined,
        moves: intents.some((i) => !i.staysInPlace),
      });
      // A ruling that moved nothing is recorded, not undone: the opposite
      // ruling is what takes it back.
      const takesBack = intents.some((i) => !i.staysInPlace);
      const entry = addIntents(
        intents, undoable && isUndoable(action) && takesBack ? label : undefined,
      );
      kickDrainer();

      if (entry && TOASTED_ACTIONS.has(action)) {
        const toastId = pushToast(
          label, "success", 6000,
          { label: "Undo", onClick: () => undoMailAction(entry.id) },
          undefined,
          allIds.length === 1 ? subjectLine(first) : undefined,
        );
        undoToastByEntry.set(entry.id, toastId);
        for (const intent of intents) undoToastByIntent.set(intent.id, toastId);
      } else if (!takesBack && undoable) {
        pushToast(label, "success", 3000);
      }
    },
    [qc, selectedMailId, activeReplyDirtyForThreadId, setExplicitlyUnread, setSelectedMailId, navDirection, pushToast],
  );

  const perform = useCallback(
    (input: MailActionInput, options?: PerformOptions) => performAll([input], options),
    [performAll],
  );

  return { perform, performAll };
}

/** Ctrl+Z / Cmd+Z's own action: undo this tab's newest step and say so. */
export function useUndoMailAction() {
  const { push: pushToast, dismiss } = useToast();
  return useCallback((): boolean => {
    const entry = undoMailAction();
    if (entry === null) return false;
    const offer = undoToastByEntry.get(entry.id);
    if (offer) dismiss(offer);
    undoToastByEntry.delete(entry.id);
    pushToast(`Undone: ${entry.label}`, "info", 3000);
    return true;
  }, [pushToast, dismiss]);
}

/** Past tense of an action, for an outcome, as in "Not archived". */
const PAST: Record<IntentAction, string> = {
  mark_read: "marked as read", mark_unread: "marked as unread", flag: "starred",
  unflag: "unstarred", move: "moved", archive: "archived", trash: "moved to trash",
  expunge: "deleted", spam: "marked as spam", not_spam: "marked as not spam",
};

/**
 * Drop every cached list or conversation nobody is looking at that still
 * shows messages as they were before `intent` was answered. Refreshing
 * only re-reads what is on screen, and such a cache outlives the intent
 * that hides its rows -- opened later, it would show the change undone
 * until its own re-read landed. Removed, it simply loads afresh.
 */
function dropStaleUnobserved(qc: QueryClient, intent: MailIntent): void {
  const ids = new Set([
    ...intent.messages.map((m) => m.id), ...(intent.skippedIds ?? []),
    ...(intent.sources ?? []).map((s) => s.id),
  ]);
  if (ids.size === 0 || intent.doneAt === undefined) return;
  const stale: Query[] = [];
  for (const query of qc.getQueryCache().getAll()) {
    if (query.getObserversCount() > 0) continue;
    const key = query.queryKey;
    if (readTimeOf(key, query.state.dataUpdatedAt) >= intent.doneAt) continue;
    let holds = false;
    if (isMailListQuery(key) || key[0] === "search") {
      const data = query.state.data as
        | InfiniteData<{ messages?: MessageSummary[]; items?: MessageSummary[] }>
        | undefined;
      holds = !!data?.pages?.some((p) => (p.messages ?? p.items ?? []).some((r) => ids.has(r.id)));
    } else if (key[0] === "thread") {
      holds = !!(query.state.data as ThreadResponse | undefined)?.messages.some((m) => ids.has(m.id));
    }
    if (holds) stale.push(query);
  }
  for (const query of stale) qc.removeQueries({ queryKey: query.queryKey, exact: true });
}

/**
 * Start the drainer, and act on what happens to intents in every tab: once
 * one is answered, re-read what it touched here; tell this tab's person
 * about the outcome of what they did here. Mounted once per page.
 */
export function useMailIntentOutcomes(): void {
  const qc = useQueryClient();
  const { push: pushToast, dismiss } = useToast();

  useEffect(() => {
    startDrainer();
    const me = currentTabId();
    const seen = new Map<string, string>();
    const keyOf = (i: MailIntent) => `${i.generation ?? 0}:${i.state}`;
    for (const intent of getLedgerSnapshot().intents) seen.set(intent.id, keyOf(intent));

    const onDone = (intent: MailIntent) => {
      undoToastByIntent.delete(intent.id);
      const ids = new Set([...intent.messages.map((m) => m.id), ...(intent.skippedIds ?? [])]);
      // A count fetch that began before the write must not land after it
      // and look current.
      void qc.cancelQueries({ queryKey: ["folders"] });
      void qc.cancelQueries({ queryKey: ["folder-order"] });
      void qc.cancelQueries({ queryKey: ["unified", "folders"] });
      for (const id of ids) qc.invalidateQueries({ queryKey: ["mail", id] });
      refreshThreads(qc, ids, false);
      dropStaleUnobserved(qc, intent);
      const folders = [
        ...intent.messages.map((m) => m.folderId), intent.targetFolderId, intent.landedFolderId,
      ];
      const unknownOrigin = intent.messages.some((m) => m.folderId === null);
      refreshMailViews(
        qc,
        unknownOrigin ? null : { folderIds: new Set(folders.filter((id): id is string => !!id)) },
      );
      if (intent.originTab !== me) return;
      // A reversal speaks through its move alone: the mark-unread following
      // it misses exactly when the move did.
      if (intent.reverses !== undefined && intent.action !== "move") return;
      if (intent.notApplied) {
        pushToast(
          intent.reverses
            ? "Nothing to undo — the message has moved since"
            : `Not ${PAST[intent.action]} — the message had already moved`,
          "info", 6000,
        );
      } else if (intent.skippedIds?.length) {
        const count = intent.skippedIds.length;
        pushToast(
          `${count} message${count === 1 ? " was" : "s were"} left alone — ${count === 1 ? "it" : "they"} had moved since`,
          "info", 6000,
        );
      }
    };

    const onFailed = (intent: MailIntent) => {
      refreshMailViews(qc, null);
      if (intent.originTab !== me) return;
      const toastId = undoToastByIntent.get(intent.id);
      if (toastId) dismiss(toastId);
      undoToastByIntent.delete(intent.id);
      const verb = intent.reverses ? "undo" : ACTION_LABELS[intent.action];
      pushToast(
        `Could not ${verb}: ${intent.lastError ?? ""}`, "error", 0,
        { label: "Retry", onClick: () => retryIntent(intent.id) },
        { label: "Discard", onClick: () => discardIntent(intent.id) },
      );
    };

    return subscribeLedger(() => {
      for (const intent of getLedgerSnapshot().intents) {
        const key = keyOf(intent);
        if (seen.get(intent.id) === key) continue;
        seen.set(intent.id, key);
        if (intent.state === "done") onDone(intent);
        else if (intent.state === "failed") onFailed(intent);
      }
    });
  }, [qc, pushToast, dismiss]);
}

/** The open message's folder and thread, read first from the conversation
 * the reading pane renders from -- always cached while the message is on
 * screen -- then from the loaded lists. */
export function openMailInCache(
  qc: QueryClient, mailId: string,
): { folderId: string | null; threadId: string | null } | null {
  const own = qc
    .getQueryData<ThreadResponse>(mailKeys.thread(mailId))
    ?.messages.find((m) => m.id === mailId);
  if (own) return { folderId: own.folder_id, threadId: own.thread_id };
  const snapshot = snapshotMessage(cachedRows(qc), [], mailId, false);
  return snapshot.threadId === null ? null : snapshot;
}

/**
 * Mark read every unread message of a conversation row's thread in that
 * row's folder -- or, for a unified view's row, in any of the view's folders
 * (`folderIds`) -- what marking a row grouped by conversation read means, since
 * the row counts all of them (isRowUnread).
 */
export function useMarkConversationRead() {
  const qc = useQueryClient();
  const { push: pushToast } = useToast();
  const { perform } = useMailAction();
  return useCallback(
    async (row: MessageSummary, folderIds?: readonly string[]) => {
      let thread: ThreadResponse;
      const startedAt = Date.now();
      try {
        thread = await qc.fetchQuery({ ...threadQueryOptions(row.id), staleTime: 0 });
      } catch (err) {
        pushToast(`Could not mark as read: ${(err as Error).message}`, "error", 0);
        return;
      }
      const inScope = (folderId: string) =>
        folderIds ? folderIds.includes(folderId) : folderId === row.folder_id;
      const intents = projectableIntents(getLedgerSnapshot());
      const shown = projectThreadMessages(thread.messages, intents, startedAt);
      const ids = shown
        .filter((m) => inScope(m.folder_id) && !m.is_seen)
        .map((m) => m.id);
      perform({ accountId: row.account_id, mailIds: ids, action: "mark_read", bulk: true });
    },
    [qc, pushToast, perform],
  );
}
