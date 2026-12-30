"use client";

import {
  memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ComponentProps,
} from "react";
import { VList, type VListHandle } from "virtua";
import { useAtom, useAtomValue, useSetAtom } from "jotai";
import { AlertCircle, Loader2, Inbox as InboxIcon, Layers, Mail as MailIcon } from "lucide-react";

import { MailListItem } from "@/components/mail/mail-list-item";
import { DragMail } from "@/components/mail/drag-mail";
import { SelectionBanner } from "@/components/mail/selection-banner";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Skeleton } from "@/components/ui/skeleton";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { prefetchThread, threadQueryOptions, useMailList } from "@/hooks/use-mails";
import { useProjectionIntents } from "@/hooks/use-intent-ledger";
import {
  discardIntent,
  retryIntent,
  useMailAction,
  useMarkConversationRead,
} from "@/hooks/use-mail-intents";
import { leavesFolder, projectRows, type RowIntentMarks } from "@/lib/mail-intents";
import { clearKeptWhileUnread } from "@/lib/mail-list-window";
import { useFolders } from "@/hooks/use-folders";
import { useAccount, useAccounts } from "@/hooks/use-accounts";
import { accountConnectionState, useSyncStatus } from "@/hooks/use-sync-status";
import { useUnifiedFolders, useUnifiedMails } from "@/hooks/use-unified-view";
import { LoadFailed } from "@/components/common/load-failed";
import {
  SEARCH_CATCHING_UP,
  searchFailure,
  useSearchResults,
  type SearchResultItem,
} from "@/hooks/use-search";
import {
  useClearSelection,
  useSelectAll,
  useSelection,
  useSelectionGestures,
} from "@/hooks/use-selection";
import { useKeyboardShortcuts } from "@/hooks/use-keyboard-shortcuts";
import {
  selectedAccountIdAtom,
  selectedFolderIdAtom,
  selectedMailIdAtom,
  isUnifiedViewAtom,
  selectedUnifiedFolderAtom,
  threadedViewAtom,
  pendingAroundMailIdAtom,
  mailArrivedAtom,
  requestSelectMailAtom,
} from "@/lib/atoms";
import { selectionModeAtom } from "@/store/selection-atom";
import type { SelectableRow } from "@/lib/selection";
import { focusedRowAtom, focusedRowIndex } from "@/store/focused-mail-atom";
import { mailNavDirectionAtom } from "@/store/mail-nav-atom";
import type { MailRowAction, MessageSummary } from "@/types/api";
import { cn } from "@/lib/utils";

/** How many ids at the front of `nextIds` are new, given `prevIds` -- zero
 * unless the whole of `prevIds` still appears afterward, in the same order.
 * That is what tells mail arriving above the reader (a real prepend, worth
 * compensating) apart from a folder switch, a threading toggle, or a page
 * appended at the tail: none of those leave the previous list as a
 * contiguous run inside the new one. */
function countPrepended(prevIds: string[], nextIds: string[]): number {
  if (prevIds.length === 0 || nextIds.length <= prevIds.length) return 0;
  const anchor = nextIds.indexOf(prevIds[0]);
  if (anchor <= 0) return 0;
  for (let i = 0; i < prevIds.length; i++) {
    if (nextIds[anchor + i] !== prevIds[i]) return 0;
  }
  return anchor;
}

/** The id still present in both lists nearest to `fromIndex` in `prevIds`,
 * searched outward in both directions -- used when the row that sat at
 * the reader's anchor point is itself the one that moved out from under
 * them, so there is nothing to correct against directly. */
function nearestSurvivor(
  prevIds: string[],
  fromIndex: number,
  nextIdSet: Set<string>,
): { id: string; index: number } | null {
  const clamped = Math.max(0, Math.min(fromIndex, prevIds.length - 1));
  for (let d = 0; d < prevIds.length; d++) {
    const before = clamped - d;
    if (before >= 0 && nextIdSet.has(prevIds[before])) {
      return { id: prevIds[before], index: before };
    }
    const after = clamped + d;
    if (d > 0 && after < prevIds.length && nextIdSet.has(prevIds[after])) {
      return { id: prevIds[after], index: after };
    }
  }
  return null;
}

/** A hit's snippet with the matches no longer marked: these rows show plain text. */
function unmarked(item: SearchResultItem): SearchResultItem {
  return item.snippet ? { ...item, snippet: item.snippet.replaceAll("**", "") } : item;
}

export function MailList() {
  const accountId = useAtomValue(selectedAccountIdAtom);
  const folderId = useAtomValue(selectedFolderIdAtom);
  const isUnifiedView = useAtomValue(isUnifiedViewAtom);
  const selectedUnifiedFolder = useAtomValue(selectedUnifiedFolderAtom);
  const selectedMailId = useAtomValue(selectedMailIdAtom);
  const requestSelectMail = useSetAtom(requestSelectMailAtom);
  const [focus, setFocus] = useAtom(focusedRowAtom);
  const [navDirection, setNavDirection] = useAtom(mailNavDirectionAtom);
  const queryClient = useQueryClient();
  const selectionMode = useAtomValue(selectionModeAtom);
  const [threaded, setThreaded] = useAtom(threadedViewAtom);
  const { isSelected } = useSelection();
  const { toggle, shiftRange, selectLoaded } = useSelectionGestures();
  const clearSelection = useClearSelection();
  const { selectFolderScope } = useSelectAll();
  const { perform } = useMailAction();
  const markConversationRead = useMarkConversationRead();
  const vlistRef = useRef<VListHandle>(null);

  // Unread-only makes a genuinely different list, the same as a different
  // folder does -- declared here so it folds into the identity below. Kept
  // for the lifetime of the mail view, like the quick filter's text.
  const [unreadOnly, setUnreadOnly] = useState(false);

  // These values decide which list this is, for a selection's own scope
  // below and for `VList`'s own identity further down: a change to any of
  // them is a genuinely different list, not the same one showing
  // different rows.
  const baseListIdentity = `${accountId}:${folderId}:${isUnifiedView}:${selectedUnifiedFolder}:${threaded}:${unreadOnly}`;

  // A one-shot signal from wherever a message was opened from outside the
  // ordinary newest-first browsing flow (search, currently the only such
  // entry point): centre this list's very first page on that message
  // instead of the newest edge. Captured into a ref keyed on
  // baseListIdentity, computed during render the same way the scroll
  // correction below is -- not re-read reactively from the atom -- so it
  // survives the atom being cleared immediately after, and a folder
  // switch or a live update arriving later never resurrects it for a
  // list it was never meant for.
  const pendingAroundMail = useAtomValue(pendingAroundMailIdAtom);
  const setPendingAroundMailId = useSetAtom(pendingAroundMailIdAtom);
  const capturedAroundRef = useRef<{
    baseListIdentity: string;
    around: { id: string; threadId: string } | null;
    source: { id: string; threadId: string } | null;
  }>({ baseListIdentity, around: pendingAroundMail, source: pendingAroundMail });
  // Also re-captured when a new request arrives for the list already on
  // screen: opening a message that sits in the open folder, far below what
  // is loaded, changes no part of the identity at all.
  if (
    capturedAroundRef.current.baseListIdentity !== baseListIdentity ||
    (pendingAroundMail !== null && pendingAroundMail !== capturedAroundRef.current.source)
  ) {
    capturedAroundRef.current = {
      baseListIdentity, around: pendingAroundMail, source: pendingAroundMail,
    };
  }
  const aroundId = capturedAroundRef.current.around?.id ?? null;
  const aroundThreadId = capturedAroundRef.current.around?.threadId ?? null;

  // Bumped when the reader deliberately jumps back to the newest edge
  // (see the "N new" banner below) -- forces a fresh VList identity even
  // though aroundId returns to null, which a folder switch never needs
  // since baseListIdentity itself already changes there.
  const [jumpNonce, setJumpNonce] = useState(0);
  // "N new" for a window that isn't at the newest edge -- see find.md's
  // non-tail obligations, and the effects further down that maintain it.
  const [newerArrivalCount, setNewerArrivalCount] = useState(0);
  const jumpToLatest = useCallback(() => {
    capturedAroundRef.current = {
      baseListIdentity, around: null, source: capturedAroundRef.current.source,
    };
    setJumpNonce((n) => n + 1);
    setNewerArrivalCount(0);
  }, [baseListIdentity]);

  // The in-folder quick filter -- declared here (not alongside the query
  // that consumes it further down) so its trimmed value can fold into
  // listIdentity below: a changed filter is a genuinely different list,
  // the same as a changed folder or account, and needs the VList key to
  // change with it so the view starts at the top rather than clamping
  // the old scrollOffset to a shorter result set. filterText is what the
  // input shows, updated every keystroke; debouncedFilterText is what
  // actually drives the query and the identity below, so typing doesn't
  // fire a request (and, via isLoading, replace the input itself with a
  // loading skeleton) per keystroke.
  const [filterText, setFilterText] = useState("");
  const [debouncedFilterText, setDebouncedFilterText] = useState("");
  // What was typed to narrow one folder says nothing about the next.
  const [filteredPlace, setFilteredPlace] = useState("");
  const place = `${accountId}:${folderId}:${selectedUnifiedFolder}`;
  if (place !== filteredPlace) {
    setFilteredPlace(place);
    if (filterText) setFilterText("");
    if (debouncedFilterText) setDebouncedFilterText("");
  }
  useEffect(() => {
    const timer = setTimeout(() => setDebouncedFilterText(filterText), 150);
    return () => clearTimeout(timer);
  }, [filterText]);
  const trimmedFilter = debouncedFilterText.trim();

  // A unified view's member folders -- what its quick filter searches, and
  // what decides whether a live arrival or a row's Junk control belongs to
  // it. One subscriber here; the rows get what they need as props.
  const { data: unifiedFolders } = useUnifiedFolders();
  const currentView = isUnifiedView
    ? unifiedFolders?.find((v) => v.unified_name === selectedUnifiedFolder)
    : undefined;
  const viewFolderIds = useMemo(
    () => currentView?.folders.map((f) => f.folder_id) ?? [],
    [currentView],
  );
  const viewJunkFolderIds = useMemo(
    () =>
      new Set(
        currentView?.folders.filter((f) => f.special_use === "junk").map((f) => f.folder_id),
      ),
    [currentView],
  );
  const viewOutgoingFolderIds = useMemo(
    () =>
      new Set(
        currentView?.folders
          .filter((f) => f.special_use === "sent" || f.special_use === "drafts")
          .map((f) => f.folder_id),
      ),
    [currentView],
  );
  const isFiltering =
    trimmedFilter.length >= 2 && (!isUnifiedView || viewFolderIds.length > 0);

  const listIdentity = `${baseListIdentity}:${aroundId ?? ""}:${jumpNonce}:${trimmedFilter}`;

  useEffect(() => {
    if (pendingAroundMail) setPendingAroundMailId(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [baseListIdentity, pendingAroundMail]);

  // A selection is scoped to the list it was made in (see
  // effectiveSelectionAtom): a change to any of these four values is
  // already a scope mismatch, so the guard alone empties it for a folder
  // switch, an account switch and a threading toggle. It does NOT cover
  // leaving the mail view for another one (Calendar, say) and coming back
  // to the very same folder -- none of these four values change across
  // that round trip, so the guard sees no mismatch at all. This effect is
  // what actually clears it for that case: `MailList` unmounts when the
  // route changes and this runs again on the fresh mount, regardless of
  // whether any of its own dependencies moved. It is not a belt-and-braces
  // convenience on top of the guard -- for the view-round-trip shape, it
  // is the only thing that does the clearing.
  // unreadOnly's own toggle is in these deps too: turning it off and back
  // on drops whatever it was keeping visible, the same as leaving and
  // returning to the folder does -- see keptWhileUnreadIds' own comment.
  useEffect(() => {
    clearSelection();
    clearKeptWhileUnread();
    // The keyboard's row belonged to the list left behind.
    setFocus({ id: null, index: -1 });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [accountId, folderId, isUnifiedView, selectedUnifiedFolder, threaded, unreadOnly]);

  // An account stuck in `error` with no completed sync pass never gets a
  // folder to auto-select, so the loading state below would otherwise
  // spin forever with nothing telling the reader why -- the Accounts page
  // already has this predicate; read it from the same place rather than
  // recomputing "is this account broken" here.
  const { data: currentAccount } = useAccount(isUnifiedView ? null : accountId);
  const { data: currentSyncStatus } = useSyncStatus(isUnifiedView ? null : accountId);
  const neverConnected =
    !!currentAccount &&
    accountConnectionState(currentAccount, currentSyncStatus) === "never_connected";

  const unifiedResult = useUnifiedMails(
    isUnifiedView ? selectedUnifiedFolder : null,
    threaded,
    aroundId,
    unreadOnly,
  );
  const singleAccountResult = useMailList(
    isUnifiedView ? null : accountId,
    folderId,
    threaded,
    aroundId,
    unreadOnly,
  );

  const { data: folders } = useFolders(isUnifiedView ? null : accountId);
  const openRole = folders?.find((f) => f.id === folderId)?.special_use;
  const isJunkFolder = openRole === "junk";
  const isOutgoingFolder = openRole === "sent" || openRole === "drafts";

  // A unified row names its account on the avatar -- looked up once here
  // rather than by every row.
  const { data: accounts } = useAccounts();
  const accountsById = useMemo(
    () => new Map((accounts ?? []).map((a) => [a.id, a])),
    [accounts],
  );

  // The quick filter is a second caller of the same search mechanism the
  // search page uses, not a new one -- scoped to the open folder, or to a
  // unified view's member folders across every account, over the fields a
  // mail reader would expect a filter to check, and to unread mail while
  // unread-only is on. (An empty folderIds array is the hook's own way to
  // stay disabled, the same state an explicitly-cleared folder scope on
  // the search page already means.)
  const filterResult = useSearchResults({
    query: trimmedFilter,
    accountId: isUnifiedView ? undefined : accountId ?? undefined,
    folderIds: isUnifiedView ? viewFolderIds : folderId ? [folderId] : [],
    isSeen: unreadOnly ? false : undefined,
    fields: ["subject", "from", "to"],
  });

  const result = isUnifiedView ? unifiedResult : singleAccountResult;
  const {
    isLoading,
    isFetchingNextPage,
    hasNextPage,
    fetchNextPage,
  } = isFiltering ? filterResult : result;
  // Only ever meaningful for the unfiltered list -- a filtered view has no
  // window or live tail of its own to grow.
  const { hasPreviousPage, isFetchingPreviousPage, fetchPreviousPage } = result;

  // The rows shown: whichever query drives the view, with every mail
  // action the server may not have applied yet on top (mail-intents.ts).
  // Memoized to the one reference that changes exactly when the rows do --
  // what the scroll anchoring below keys on.
  const intents = useProjectionIntents();
  const listQuery = isFiltering ? filterResult : result;
  const filterCatchingUp =
    isFiltering && filterResult.data?.pages.some((page) => page.catching_up) === true;
  const scopeFolderIds = useMemo(
    () => new Set(isUnifiedView ? viewFolderIds : folderId ? [folderId] : []),
    [isUnifiedView, viewFolderIds, folderId],
  );
  const listData = listQuery.data;
  const listReadAt = listQuery.readAt;
  const allMails: Array<(MessageSummary | SearchResultItem) & RowIntentMarks> = useMemo(() => {
    const rows: (MessageSummary | SearchResultItem)[] = isFiltering
      ? ((listData as typeof filterResult.data)?.pages.flatMap((p) => p.items.map(unmarked)) ?? [])
      : ((listData as typeof result.data)?.pages.flatMap((p) => p.messages) ?? []);
    return projectRows(rows, intents, {
      readAt: listReadAt,
      scopeFolderIds,
      threaded: threaded && !isFiltering,
      hasMore: !!hasNextPage,
    });
  }, [listData, listReadAt, intents, scopeFolderIds, threaded, isFiltering, hasNextPage]);
  const data = allMails;
  const allMailIds = useMemo(() => allMails.map((m) => m.id), [allMails]);
  // The row standing for the open message: the message itself, or -- in a
  // threaded list, where a row is its conversation's newest message here --
  // that conversation's row while an older message of it is open.
  // The reading pane's own thread query, narrowed to the one value needed
  // here, so its fetches never re-render the list.
  const { data: openThreadId } = useQuery({
    ...threadQueryOptions(selectedMailId),
    select: (thread) => thread.messages.find((m) => m.id === selectedMailId)?.thread_id ?? null,
    notifyOnChangeProps: ["data"],
  });
  const openRowId =
    selectedMailId && openThreadId && threaded && !isFiltering && !allMailIds.includes(selectedMailId)
      ? ((allMails as MessageSummary[]).find((m) => m.thread_id === openThreadId)?.id ?? selectedMailId)
      : selectedMailId;
  // Opening a mail, by whatever way, puts the keyboard's row on it, so that a
  // key pressed once it is closed again acts on the mail just read.
  useEffect(() => {
    if (openRowId) setFocus({ id: openRowId, index: allMailIds.indexOf(openRowId) });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openRowId]);
  const focusedIndex = focusedRowIndex(focus, allMailIds);
  const rowsById = useMemo(() => {
    const map = new Map<string, SelectableRow>();
    for (const m of allMails) map.set(m.id, m);
    return map;
  }, [allMails]);

  // Nothing above the reader may move a single row on screen, whatever
  // caused the row count above them to change -- mail arriving at the top,
  // or a message (a classification run, a rule, a drag) leaving the folder
  // from somewhere in the middle. Two mechanisms, gated so exactly one
  // runs per change:
  //
  // - A real prepend hands off to `shift`, virtua's own mechanism for it --
  //   it realigns its measured-height cache to the new indices and
  //   compensates scrollOffset by the real delta once the new rows are
  //   measured, which a pixel read taken here could not do for content
  //   that has never been laid out.
  // - Anything else reads the viewport's own anchor row before the change
  //   commits, then in a layout effect after it corrects scrollOffset by
  //   exactly how far that same row's measured position moved -- the same
  //   snapshot-before/correct-after shape the scrolling skill uses for a
  //   prepend, generalised to a change anywhere above the reader rather
  //   than only at the top.
  //
  // Both assume the reader is still looking at the *same* list, one whose
  // rows merely changed under them -- `nearestSurvivor` below finds
  // nothing and leaves scrollOffset alone otherwise, since a genuinely
  // different list shares no row ids with the old one to search for. A
  // switch to a different list entirely is `VList`'s own `key` further
  // down: without it, virtua carries its previous scrollOffset over to a
  // shorter list's smaller scroll range unchanged, and only clamps it to
  // fit -- landing partway down a list the reader never scrolled, at
  // whatever offset the arithmetic of the two lists' heights happens to
  // produce, rather than at the top.
  //
  // The one exception is a reader resting at the very top of a window that
  // starts at the newest message: they are watching for new mail, so a
  // change there is shown rather than compensated for -- new rows appear at
  // the top instead of being slid in above the viewport. Exactly the top,
  // not near it, so a reader who has scrolled even one pixel keeps their
  // place. A window opened around a message is not at the newest edge; a
  // page prepended there as the reader scrolls up is still compensated, or
  // the rows they are reading would drop by a page.
  const prevDataRef = useRef(data);
  const prevListIdentityRef = useRef(listIdentity);
  const prevMailIdsRef = useRef<string[]>([]);
  const prevAtNewestEdgeRef = useRef(!hasPreviousPage);
  const [shiftForPrepend, setShiftForPrepend] = useState(false);
  const pendingScrollCorrectionRef = useRef<{
    anchorId: string;
    oldOffset: number;
    oldScrollOffset: number;
  } | null>(null);
  if (data !== prevDataRef.current) {
    const prevIds = prevMailIdsRef.current;
    // A different list starts at the top (VList's key) -- even when it
    // shares rows with the one before, as a folder the reader just moved
    // messages into does, or shows the previous list's rows as a
    // placeholder while its own load.
    const sameList = prevListIdentityRef.current === listIdentity;
    const handle = sameList ? vlistRef.current : null;
    const followsNewest = prevAtNewestEdgeRef.current && (!handle || handle.scrollOffset < 1);
    const isPrepend = !followsNewest && countPrepended(prevIds, allMailIds) > 0;
    if (!followsNewest && !isPrepend && handle && prevIds.length > 0) {
      const oldScrollOffset = handle.scrollOffset;
      const oldAnchorIndex = handle.findItemIndex(oldScrollOffset);
      const survivor = nearestSurvivor(prevIds, oldAnchorIndex, new Set(allMailIds));
      if (survivor) {
        pendingScrollCorrectionRef.current = {
          anchorId: survivor.id,
          oldOffset: handle.getItemOffset(survivor.index),
          oldScrollOffset,
        };
      }
    }
    prevDataRef.current = data;
    prevListIdentityRef.current = listIdentity;
    prevMailIdsRef.current = allMailIds;
    prevAtNewestEdgeRef.current = !hasPreviousPage;
    if (isPrepend !== shiftForPrepend) setShiftForPrepend(isPrepend);
  }

  useLayoutEffect(() => {
    const correction = pendingScrollCorrectionRef.current;
    pendingScrollCorrectionRef.current = null;
    const handle = vlistRef.current;
    if (!correction || !handle) return;
    const newIndex = allMailIds.indexOf(correction.anchorId);
    if (newIndex < 0) return;
    const delta = handle.getItemOffset(newIndex) - correction.oldOffset;
    if (delta !== 0) handle.scrollTo(correction.oldScrollOffset + delta);
  }, [allMailIds]);

  // Reveal step for a window opened around a target rather than at the
  // newest edge: once the row that represents it has loaded, position it
  // in the upper third rather than leaving it wherever the fetch happened
  // to place it -- through the same scroll writer as every other
  // positioning in this file, not a second one. In threaded mode the
  // target is represented by its *thread's* row (a different id, per the
  // server's own resolution), so the match is on thread_id there instead
  // of on the id itself -- matching on id would never find it and the
  // reveal would silently never fire. Fires once per list identity: a
  // live update reshaping rows above the target afterward must not yank
  // it back into view a second time.
  const revealedListIdentityRef = useRef<string | null>(null);
  useLayoutEffect(() => {
    if (!aroundId) return;
    if (revealedListIdentityRef.current === listIdentity) return;
    const targetIndex = threaded
      ? allMails.findIndex((m) => m.thread_id === aroundThreadId)
      : allMailIds.indexOf(aroundId);
    if (targetIndex < 0) return;

    // VList's own viewportSize comes from a ResizeObserver, which never
    // fires within the same synchronous effect pass that mounts it --
    // reading it here, on first mount, is reliably 0. A bounded poll
    // across animation frames is what waits for the real measurement
    // without a fixed, guessable delay; capped so a viewport that
    // somehow never measures still gets a plain top-aligned reveal
    // rather than nothing at all.
    let cancelled = false;
    let framesLeft = 20;
    const tryReveal = () => {
      if (cancelled) return;
      const handle = vlistRef.current;
      if (!handle) return;
      if (handle.viewportSize > 0 || framesLeft <= 0) {
        handle.scrollToIndex(targetIndex, { align: "start", offset: -handle.viewportSize / 3 });
        revealedListIdentityRef.current = listIdentity;
        return;
      }
      framesLeft -= 1;
      requestAnimationFrame(tryReveal);
    };
    tryReveal();
    return () => {
      cancelled = true;
    };
  }, [aroundId, aroundThreadId, threaded, listIdentity, allMails, allMailIds]);

  // A live arrival must not be appended into this window (nothing here
  // does that; the around-anchored page keeps fetching the same fixed
  // neighbourhood around aroundId regardless of what arrives further
  // out), so the only thing missing is telling the reader something
  // exists beyond it -- newerArrivalCount above, maintained here.
  const mailArrived = useAtomValue(mailArrivedAtom);
  const arrivedHere = (arrival: NonNullable<typeof mailArrived>) =>
    isUnifiedView
      ? viewFolderIds.includes(arrival.folderId)
      : arrival.accountId === accountId && arrival.folderId === folderId;
  useEffect(() => {
    if (isFiltering || !mailArrived) return;
    if (!arrivedHere(mailArrived)) return;
    if (!hasPreviousPage) return; // already at the edge -- nothing hidden above
    setNewerArrivalCount((n) => n + 1);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mailArrived]);

  // The catch-up step: paging all the way back to the edge can still
  // leave one message missing, if it arrived in the gap between the page
  // that reaches the edge landing and this flag flipping. One more fetch
  // closes it; otherwise the count genuinely reflects nothing left to
  // load and clears.
  const prevHasPreviousPageRef = useRef(hasPreviousPage);
  useEffect(() => {
    const was = prevHasPreviousPageRef.current;
    prevHasPreviousPageRef.current = hasPreviousPage;
    if (!was || hasPreviousPage) return;
    if (
      mailArrived &&
      arrivedHere(mailArrived) &&
      !allMailIds.includes(mailArrived.messageId)
    ) {
      fetchPreviousPage();
    } else {
      setNewerArrivalCount(0);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hasPreviousPage]);

  const scrollToIndex = useCallback(
    (index: number) => {
      vlistRef.current?.scrollToIndex(index, { align: "nearest" });
    },
    [],
  );

  const handleScroll = useCallback(
    (offset: number) => {
      if (!vlistRef.current) return;
      const { scrollSize, viewportSize } = vlistRef.current;
      if (
        scrollSize - offset - viewportSize < 200 &&
        hasNextPage &&
        !isFetchingNextPage
      ) {
        fetchNextPage();
      }
      // Growing back toward the newest edge -- only ever reachable once a
      // page has opened away from it (aroundId, or having paged this far
      // already), never while filtering (a filtered view has no window of
      // its own to grow). The resulting prepend is handled by the same
      // shift/anchor mechanism above; nothing extra is needed here beyond
      // triggering the fetch.
      if (!isFiltering && offset < 200 && hasPreviousPage && !isFetchingPreviousPage) {
        fetchPreviousPage();
      }
    },
    [
      hasNextPage, isFetchingNextPage, fetchNextPage,
      isFiltering, hasPreviousPage, isFetchingPreviousPage, fetchPreviousPage,
    ],
  );

  // A list too short to scroll never fires the scroll handler, so rows left
  // for paging -- below a refresh's window, after rows above them left --
  // would never load: check once whenever the rows or the paging state change.
  useEffect(() => {
    // A list not measured yet reads as empty and would page needlessly.
    const handle = vlistRef.current;
    if (handle && handle.viewportSize > 0) handleScroll(handle.scrollOffset);
  }, [allMails.length, handleScroll]);

  // Grouped by conversation, a row counts every unread message in its
  // thread (isRowUnread), so reading it -- opening it, or its own "Mark as
  // read" -- has to clear all of them, not only the newest message the row
  // stands for.
  const conversationWithOtherUnread = useCallback(
    (mailId: string): MessageSummary | null => {
      if (!threaded || isFiltering) return null;
      const row = rowsById.get(mailId) as MessageSummary | undefined;
      if (!row) return null;
      const otherUnread = (row.unread_in_thread ?? 0) - (row.is_seen ? 0 : 1);
      return otherUnread > 0 ? row : null;
    },
    [threaded, isFiltering, rowsById],
  );

  // A unified view's conversation can span several of its folders; reading
  // it clears the unread messages in all of them, the ones its row counts.
  const conversationScope = isUnifiedView ? viewFolderIds : undefined;

  const handleAction = useCallback(
    (mailId: string, action: MailRowAction, mailAccountId?: string) => {
      const account = mailAccountId || accountId;
      if (!account) return;
      const conversation = action === "mark_read" ? conversationWithOtherUnread(mailId) : null;
      if (conversation) {
        void markConversationRead(conversation, true, conversationScope);
        return;
      }
      // A conversation row stands for every message of its conversation in
      // this folder, so taking it out of the list takes all of them, as
      // ticking it and acting on the selection does.
      const expandThreads = threaded && !isFiltering && leavesFolder(action);
      perform({
        accountId: account, mailIds: [mailId], action,
        ...(expandThreads ? { bulk: true, expandThreads: true } : {}),
      });
    },
    [
      accountId, perform, conversationWithOtherUnread, markConversationRead, conversationScope,
      threaded, isFiltering,
    ],
  );

  // Keyed on the opened message, however it was opened -- a click, keyboard
  // navigation, or a link -- and never on the row changing afterwards, so a
  // conversation the reader marks unread again while it is open stays so.
  // The opened message itself is left to the reading pane's own mark-read.
  useEffect(() => {
    if (!selectedMailId) return;
    const conversation = conversationWithOtherUnread(selectedMailId);
    if (conversation) void markConversationRead(conversation, false, conversationScope);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedMailId]);

  // A plain click on a row's text abandons any active selection entirely
  // and just opens that message -- checking a checkbox never does this.
  // Every deliberate move between messages goes through here, keyboard
  // navigation included, so it is also the one place that records which
  // way the reader is travelling.
  const handleOpen = useCallback(
    (mailId: string) => {
      if (selectionMode) clearSelection();
      const from = openRowId ? allMailIds.indexOf(openRowId) : -1;
      const to = allMailIds.indexOf(mailId);
      if (from >= 0 && to >= 0 && to !== from) {
        setNavDirection(to > from ? "older" : "newer");
      }
      requestSelectMail(mailId);
    },
    [selectionMode, clearSelection, requestSelectMail, openRowId, allMailIds, setNavDirection],
  );

  const handlePressStart = useCallback(
    (mailId: string) => prefetchThread(queryClient, mailId),
    [queryClient],
  );

  // The row the reader most likely opens next -- the neighbour in the
  // direction they are travelling -- is fetched once the open one has had
  // its turn, so an arrow key lands on a conversation already cached.
  useEffect(() => {
    if (!openRowId) return;
    const index = allMailIds.indexOf(openRowId);
    const next = index < 0 ? undefined : allMailIds[navDirection === "newer" ? index - 1 : index + 1];
    if (!next) return;
    const timer = setTimeout(() => prefetchThread(queryClient, next), 400);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openRowId, navDirection]);

  const handleCheckToggle = useCallback(
    (mailId: string, shiftKey: boolean) => {
      if (shiftKey) {
        shiftRange(allMailIds, rowsById, mailId);
        return;
      }
      const row = rowsById.get(mailId);
      if (row) toggle(row);
    },
    [allMailIds, rowsById, shiftRange, toggle],
  );

  // The rows are memoized, so each handler reaches them as one stable
  // function reading the current one when called: a handler that changes
  // with the open row would otherwise re-render every row on each move.
  const rowHandlersRef = useRef({ handleOpen, handleAction, handleCheckToggle });
  rowHandlersRef.current = { handleOpen, handleAction, handleCheckToggle };
  const openRow = useCallback((mailId: string) => rowHandlersRef.current.handleOpen(mailId), []);
  const actOnRow = useCallback(
    (mailId: string, action: MailRowAction, mailAccountId?: string) =>
      rowHandlersRef.current.handleAction(mailId, action, mailAccountId),
    [],
  );
  const toggleRowCheck = useCallback(
    (mailId: string, shiftKey: boolean) => rowHandlersRef.current.handleCheckToggle(mailId, shiftKey),
    [],
  );

  useKeyboardShortcuts({
    mails: allMails as MessageSummary[],
    openMailId: openRowId,
    scrollToIndex,
    onOpen: handleOpen,
    onAction: handleAction,
  });

  // Not gated while filtering -- that loading state has to render inside
  // the header row further down, alongside the filter input, or every
  // keystroke's own fetch would blank the input it belongs to.
  if (isLoading && !isFiltering) {
    return (
      <div className="flex flex-col">
        {Array.from({ length: 8 }).map((_, i) => (
          <div key={i} className="flex items-start gap-3 border-b px-4 py-3">
            <Skeleton className="h-8 w-8 shrink-0 rounded-full" />
            <div className="flex flex-1 flex-col gap-1">
              <Skeleton className="h-4 w-32" />
              <Skeleton className="h-3 w-48" />
              <Skeleton className="h-3 w-64" />
            </div>
          </div>
        ))}
      </div>
    );
  }

  if (!accountId) {
    return (
      <div className="flex flex-1 flex-col items-center justify-center gap-3 p-8 text-muted-foreground">
        <InboxIcon className="h-12 w-12 opacity-50" />
        <p className="text-sm">Select an account to view messages</p>
      </div>
    );
  }

  if (!folderId && !isUnifiedView) {
    if (neverConnected) {
      return (
        <div className="flex flex-1 flex-col items-center justify-center gap-3 p-8 text-muted-foreground">
          <AlertCircle className="h-8 w-8 text-destructive" />
          <p className="text-sm text-destructive">
            {currentAccount?.state_error ?? "This account has never connected"}
          </p>
        </div>
      );
    }
    return (
      <div className="flex flex-1 flex-col items-center justify-center gap-3 p-8 text-muted-foreground">
        <Loader2 className="h-8 w-8 animate-spin opacity-50" />
        <p className="text-sm">Loading folders...</p>
      </div>
    );
  }

  return (
    <div className="flex h-full flex-col">
      <div className="@container flex items-center gap-3 border-b px-3 py-1.5">
        <div className="flex shrink-0 items-center gap-3">
          {/* One always-visible control for the whole folder: unchecked
              mints a predicate over every message in it -- every unread
              one while unread-only is on -- (no fetch of the messages
              themselves), checked (any selection at all, not just this
              control's own) clears it. The banner's own "every unread" /
              clear-by-hand paths stay reachable once a selection already
              exists. A unified view has no single folder to mint that
              predicate over, so there it ticks every loaded row. */}
          <Checkbox
            checked={selectionMode}
            onCheckedChange={() => {
              if (selectionMode) {
                clearSelection();
              } else if (isUnifiedView) {
                selectLoaded(allMails);
              } else if (accountId && folderId) {
                selectFolderScope(accountId, folderId, unreadOnly ? "unread" : "all", threaded);
              }
            }}
            aria-label={
              selectionMode
                ? "Deselect all"
                : isUnifiedView
                  ? "Select all loaded messages in this view"
                  : unreadOnly
                    ? "Select all unread messages in this folder"
                    : "Select all messages in this folder"
            }
            title={
              selectionMode
                ? "Deselect all"
                : isUnifiedView
                  ? "Select all loaded messages in this view"
                  : "Select all messages in this folder"
            }
          />
          <label className="flex items-center gap-2 text-xs text-muted-foreground">
            <Switch checked={threaded} onCheckedChange={setThreaded} />
            <Layers className="h-3 w-3" />
            {/* A narrow list keeps the switch and its sign, and the filter its room. */}
            <span className="sr-only @[22rem]:not-sr-only">Group by conversation</span>
          </label>
        </div>
        <div className="flex min-w-0 flex-1 items-center justify-end gap-1">
          {/* Unread-only: the envelope carries the same blue dot an unread
              row does, lit while the toggle is on. */}
          <Button
            variant="ghost"
            size="icon"
            className={cn("relative h-7 w-7 shrink-0", unreadOnly && "bg-accent text-foreground")}
            aria-pressed={unreadOnly}
            aria-label="Show only unread messages"
            title={unreadOnly ? "Showing only unread mail -- click to show all" : "Show only unread mail"}
            onClick={() => setUnreadOnly((on) => !on)}
          >
            <MailIcon className="h-4 w-4" />
            <span
              className={cn(
                "absolute right-1 top-1 h-2 w-2 rounded-full ring-2 ring-background",
                unreadOnly ? "bg-sky-500 dark:bg-sky-400" : "bg-muted-foreground/50",
              )}
            />
          </Button>
          <Input
            value={filterText}
            onChange={(e) => setFilterText(e.target.value)}
            // Short enough to never clip at the list's own minimum width
            // (300px) or on a phone -- the scope is already obvious from
            // where the field sits, and the full sentence survives as the
            // aria-label below.
            placeholder="Filter…"
            aria-label={
              isUnifiedView
                ? "Filter this view by subject, sender or recipient"
                : "Filter this folder by subject, sender or recipient"
            }
            className="h-7 w-full min-w-0 max-w-48 text-xs"
          />
        </div>
      </div>
      <SelectionBanner
        accountId={isUnifiedView ? null : accountId}
        folderId={isUnifiedView ? null : folderId}
        threaded={threaded}
        loadedCount={allMailIds.length}
      />
      {newerArrivalCount > 0 && (
        <button
          type="button"
          onClick={jumpToLatest}
          className="flex w-full items-center justify-center gap-2 border-b bg-accent/30 px-3 py-1.5 text-sm font-medium text-foreground hover:bg-accent/50"
        >
          {newerArrivalCount} new message{newerArrivalCount > 1 ? "s" : ""} — jump to latest
        </button>
      )}
      {filterCatchingUp && allMails.length > 0 && (
        <div role="status" className="border-b px-4 py-1.5 text-xs text-muted-foreground">
          {SEARCH_CATCHING_UP}
        </div>
      )}
      {isFiltering && isLoading ? (
        <div className="flex flex-1 items-center justify-center gap-2 p-8 text-muted-foreground">
          <Loader2 className="h-5 w-5 animate-spin" />
          <span className="text-sm">Filtering…</span>
        </div>
      ) : allMails.length === 0 && listQuery.isError ? (
        <LoadFailed
          what={isFiltering ? searchFailure(listQuery.error) : "The messages could not be loaded."}
          query={listQuery}
        />
      ) : allMails.length === 0 ? (
        <div className="flex flex-1 flex-col items-center justify-center gap-3 p-8 text-center text-muted-foreground">
          <InboxIcon className="h-12 w-12 opacity-50" />
          <p className="text-sm">
            {isFiltering
              ? filterCatchingUp
                ? `Nothing found so far. ${SEARCH_CATCHING_UP}`
                : "No messages match this filter"
              : unreadOnly
                ? "No unread messages here"
                : isUnifiedView
                  ? "No messages in this view"
                  : "No messages in this folder"}
          </p>
          {unreadOnly && (
            <Button variant="outline" size="sm" onClick={() => setUnreadOnly(false)}>
              Show all messages
            </Button>
          )}
        </div>
      ) : (
        <VList
          key={listIdentity}
          ref={vlistRef}
          className="flex-1"
          style={{ height: "100%" }}
          itemSize={76}
          shift={shiftForPrepend}
          onScroll={handleScroll}
        >
          {allMails.map((mail, index) => (
            <MailRow
              key={mail.id}
              mail={mail as MessageSummary}
              accountEmoji={isUnifiedView ? accountsById.get(mail.account_id)?.emoji : undefined}
              accountName={isUnifiedView ? accountsById.get(mail.account_id)?.name : undefined}
              isSelected={mail.id === openRowId}
              isFocused={index === focusedIndex}
              isChecked={isSelected(mail)}
              selectionMode={selectionMode}
              isJunk={isUnifiedView ? viewJunkFolderIds.has(mail.folder_id) : isJunkFolder}
              isOutgoing={isUnifiedView ? viewOutgoingFolderIds.has(mail.folder_id) : isOutgoingFolder}
              isGlacier={mail.is_glacier}
              isThreaded={!isFiltering && threaded}
              onOpen={openRow}
              onPressStart={handlePressStart}
              onCheckToggle={toggleRowCheck}
              onAction={actOnRow}
              onRetryIntent={retryIntent}
              onDiscardIntent={discardIntent}
            />
          ))}
        </VList>
      )}
      {isFetchingNextPage && (
        <div className="flex items-center justify-center py-3">
          <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />
        </div>
      )}
    </div>
  );
}

/** One list row, re-rendered only when its own props change: a list
 * re-renders on every mail action and every move between messages, and
 * redrawing each mounted row for that dominated the cost. */
function MailRowImpl(props: ComponentProps<typeof MailListItem>) {
  const { mail } = props;
  return (
    <DragMail row={mail} accountId={mail.account_id} folderId={mail.folder_id}>
      <MailListItem {...props} />
    </DragMail>
  );
}

const MailRow = memo(MailRowImpl);
