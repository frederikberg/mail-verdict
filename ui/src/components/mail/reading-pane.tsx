"use client";

import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useAtomValue, useSetAtom } from "jotai";
import { useQueryClient } from "@tanstack/react-query";
import {
  Mail,
  ShieldAlert,
  Trash2,
  Star,
  Archive,
  Ban,
  Undo2,
  MailOpen,
  Mail as MailIcon,
  FileDown,
  Link2,
  Filter,
  Sparkles,
  FolderInput,
  Search,
  ChevronUp,
  ChevronDown,
  X,
  Loader2,
} from "lucide-react";
import { NotSpamIcon, SpamIcon } from "@/components/common/verdict-icons";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Input } from "@/components/ui/input";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";
import { ReplyBox } from "@/components/mail/reply-box";
import { DraftEditor } from "@/components/mail/draft-editor";
import { ThreadMessage } from "@/components/mail/thread-message";
import { BulkPanel } from "@/components/mail/bulk-panel";
import { conversationActions, useSeenOnScreen } from "@/components/mail/conversation";
import { MoveToFolderPopover } from "@/components/mail/move-to-folder-popover";
import { useAssistantLaunch } from "@/hooks/use-assistant-launch";
import { api } from "@/lib/api";
import { mailKeys, useLoadMessageImages, useThread } from "@/hooks/use-mails";
import { useMailAction } from "@/hooks/use-mail-intents";
import { PENDING_MARKER_DELAY_MS } from "@/lib/mail-intents";
import { useOpenMessage } from "@/hooks/use-open-message";
import { useAccount, useAccounts } from "@/hooks/use-accounts";
import { useFolders } from "@/hooks/use-folders";
import { useSelection } from "@/hooks/use-selection";
import { useUnifiedFolders } from "@/hooks/use-unified-view";
import { useAlerts, useDismissAlert } from "@/hooks/use-alerts";
import { ReaderToolbar, type ReaderAction } from "@/components/mail/reader-toolbar";
import type { IntentAction } from "@/lib/mail-intents";
import {
  glacierFolderIds, glacierMoveWarning, glacierRestoreWarning, isGlacierFolder,
} from "@/lib/glacier";
import { extractSenderName } from "@/lib/format";
import { cn, isEditableElement } from "@/lib/utils";
import { useIsMobile } from "@/hooks/use-mobile";
import { useToast } from "@/hooks/use-toast";
import {
  explicitlyUnreadMailIdAtom,
  isUnifiedViewAtom,
  requestMoveDialogAtom,
  requestSelectMailAtom,
  selectedMailIdAtom,
  selectedUnifiedFolderAtom,
  threadedViewAtom,
} from "@/lib/atoms";

/** `?message=` alone is a complete link: the mail view looks the message's
 * account and folder up itself (`use-mail-url-sync.ts`), so the link keeps
 * finding it after a move. */
function messageLink(id: string): string {
  return `${window.location.origin}/?message=${encodeURIComponent(id)}`;
}

export function ReadingPane() {
  const mailId = useAtomValue(selectedMailIdAtom);
  const launchAssistant = useAssistantLaunch();
  const requestSelectMail = useSetAtom(requestSelectMailAtom);
  const { count: selectionCount } = useSelection();
  const { data: thread, isLoading } = useThread(mailId);
  const qc = useQueryClient();
  const { openMessageById } = useOpenMessage();
  const mailAction = useMailAction();
  const { push: pushToast } = useToast();
  const loadMessageImages = useLoadMessageImages();
  const isMobile = useIsMobile();
  const { data: alerts } = useAlerts();
  const dismissAlert = useDismissAlert();
  // Expansion belongs to the message that was opened: a different one
  // starts from the default below rather than inheriting it.
  const [expansion, setExpansion] = useState<{ mailId: string | null; ids: Set<string> }>({
    mailId: null,
    ids: new Set(),
  });
  const threadScrollRef = useRef<HTMLDivElement>(null);
  const scrolledForMailIdRef = useRef<string | null>(null);
  const [confirmExpunge, setConfirmExpunge] = useState(false);
  // A glaciered message is the only copy in existence -- its own
  // confirmation, distinct from the ordinary "empty Trash" one above,
  // and offered whatever folder it currently sits in.
  const [confirmExpungeGlacier, setConfirmExpungeGlacier] = useState(false);
  // A move whose target is the glacier removes the message from the mail
  // server for good -- confirmed here, before the intent is queued, and
  // never offered undo once it is.
  const [pendingGlacierMove, setPendingGlacierMove] = useState<string | null>(null);
  // The reverse direction: Archive, Move to trash and an explicit Move
  // to a real folder all restore a glaciered message to the mail server
  // -- confirmed here the same way, rather than firing on the first
  // press the way a live message's do. targetFolderId is only set for
  // the explicit-move shape.
  const [pendingGlacierRestore, setPendingGlacierRestore] = useState<
    { action: "archive" | "trash" } | { action: "move"; targetFolderId: string } | null
  >(null);
  const { data: accounts } = useAccounts();
  const glacierIds = useMemo(() => glacierFolderIds(accounts), [accounts]);
  const [moveOpen, setMoveOpen] = useState(false);
  // The `v` shortcut's route to the same picker the toolbar button opens --
  // see requestMoveDialogAtom's own comment. Consumed by nonce so a stale
  // request left over from a previous message does not reopen this one.
  const requestMoveDialog = useAtomValue(requestMoveDialogAtom);
  const consumedMoveNonceRef = useRef(0);
  // The id of the message someone explicitly marked unread, written by
  // useMailAction for every surface that can issue the action -- consulted,
  // never set, here. Without it, mark_unread's own refetch flips
  // primary.is_seen back to false while the same message is still open, and
  // the auto-read effect below -- keying only on "is this message unseen" --
  // re-marks it read, making the control look dead.
  const explicitlyUnreadMailId = useAtomValue(explicitlyUnreadMailIdAtom);
  const setExplicitlyUnreadMailId = useSetAtom(explicitlyUnreadMailIdAtom);

  const messages = thread?.messages ?? [];
  const primary =
    messages.find((m) => m.id === mailId) ?? messages[messages.length - 1] ?? null;
  const account = useAccount(primary?.account_id ?? null);
  const { data: folders } = useFolders(primary?.account_id ?? null);
  const isDraft = primary?.is_draft ?? false;
  // Permanent delete is only offered inside Trash -- everywhere else "delete"
  // means the reversible move-to-trash button already above it.
  const isInTrash =
    folders?.find((f) => f.id === primary?.folder_id)?.special_use === "trash";
  // Junk offers "remove from junk" instead of "move to junk" -- classifying
  // an already-junked message as spam again is a no-op the API doesn't need.
  const isInJunk =
    folders?.find((f) => f.id === primary?.folder_id)?.special_use === "junk";
  // No longer on the mail server -- read/star/keywords/reply/forward keep
  // working against the stored copy, but a spam ruling is not yet
  // supported there, and permanent delete means destroying the only copy
  // rather than emptying a Trash the message already left.
  const isGlacier = primary?.is_glacier ?? false;

  // A conversation reads newest first. The opened message starts expanded and
  // so does every unread one the list's row stands for: the others in the
  // folders it shows, when it groups by conversation. In a list of single
  // mails they have rows of their own and stay folded, with their dot.
  const newestFirst = [...messages].reverse();
  const isThreaded = useAtomValue(threadedViewAtom);
  const isUnified = useAtomValue(isUnifiedViewAtom);
  const unifiedFolder = useAtomValue(selectedUnifiedFolderAtom);
  const { data: unifiedViews } = useUnifiedFolders();
  const expandedIds = useMemo(() => {
    if (expansion.mailId === mailId) return expansion.ids;
    const listed = new Set(
      (isUnified ? unifiedViews?.find((v) => v.unified_name === unifiedFolder)?.folders : undefined)
        ?.map((f) => f.folder_id),
    );
    return new Set(
      (thread?.messages ?? [])
        .filter(
          (m) =>
            m.id === primary?.id ||
            (isThreaded && !m.is_seen && !m.is_draft &&
              (m.folder_id === primary?.folder_id || listed.has(m.folder_id))),
        )
        .map((m) => m.id),
    );
  }, [
    expansion, mailId, thread?.messages, primary?.id, primary?.folder_id, isThreaded, isUnified,
    unifiedFolder, unifiedViews,
  ]);
  // Decided once per opened message: one that is read meanwhile stays unfolded.
  useEffect(() => {
    if (primary && expansion.mailId !== mailId) setExpansion({ mailId, ids: expandedIds });
  }, [primary, expansion.mailId, mailId, expandedIds]);

  // The others count as read only once they were on the screen.
  useSeenOnScreen(
    threadScrollRef,
    mailId,
    messages.filter((m) => !m.is_seen && m.id !== primary?.id && expandedIds.has(m.id)).map((m) => m.id),
    (id) => {
      const mail = messages.find((m) => m.id === id);
      if (!mail) return;
      mailAction.perform(
        { accountId: mail.account_id, mailIds: [id], action: "mark_read" }, { undoable: false },
      );
    },
  );

  useLayoutEffect(() => {
    const container = threadScrollRef.current;
    if (!container || !primary || scrolledForMailIdRef.current === mailId) return;
    const target = container.querySelector(`[data-message-id="${primary.id}"]`);
    if (!target) return;
    scrolledForMailIdRef.current = mailId;
    // The first message of the page has the subject above it on a phone:
    // that stays in view.
    if (target === container.querySelector("[data-message-id]")) {
      container.scrollTop = 0;
      return;
    }
    const offset = target.getBoundingClientRect().top - container.getBoundingClientRect().top;
    container.scrollTop = container.scrollTop + offset;
  });

  // Auto mark-as-read the specific message the user opened -- skipped for a
  // draft (about to be edited or replaced rather than read) and skipped for
  // a message the user just explicitly marked unread while looking at it,
  // so the button's own action is not immediately undone by this effect
  // reacting to the very unread flip it caused.
  useEffect(() => {
    if (
      primary &&
      !isDraft &&
      !primary.is_seen &&
      primary.id !== explicitlyUnreadMailId
    ) {
      mailAction.perform(
        { accountId: primary.account_id, mailIds: [primary.id], action: "mark_read" },
        { undoable: false },
      );
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [primary?.id, primary?.is_seen, isDraft, explicitlyUnreadMailId]);

  // Clears the opened message's own new-mail bell entry, live -- covers
  // both ways a message ends up open here (a row click and arriving from
  // a clicked push notification's ?message= URL both land on primary the
  // same way). Undismissed alerts loaded for a message not yet reflected
  // in the list (or several, though that shouldn't happen in practice)
  // are all dismissed; nothing to do while the list hasn't loaded yet or
  // carries no match.
  useEffect(() => {
    if (!primary) return;
    for (const alert of alerts ?? []) {
      if (alert.message_id === primary.id && alert.dismissed_at === null) {
        dismissAlert.mutate(alert.id);
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [primary?.id, alerts]);

  // The explicit-unread protection lasts only while its message is the one
  // open -- looking at a different message (or none) drops it, so reopening
  // the original later is treated as a fresh read rather than remembered
  // forever the way the single scalar this replaced was.
  useEffect(() => {
    setExplicitlyUnreadMailId((current) => (current === primary?.id ? current : null));
  }, [primary?.id, setExplicitlyUnreadMailId]);

  // Finds text inside the specific message this pane has open -- the
  // shadow root EmailRenderer draws it in is invisible to the browser's
  // own ctrl+F, which is the entire reason this exists. Scoped to primary
  // rather than every message in the thread, matching the singular
  // framing of the feature; findQuery/activeMatchIndex only ever reach the
  // one ThreadMessage instance whose mail.id === primary.id, below.
  const [findOpen, setFindOpen] = useState(false);
  const [findQuery, setFindQuery] = useState("");
  const [activeMatchIndex, setActiveMatchIndex] = useState(0);
  const [matchCount, setMatchCount] = useState(0);
  const findInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    setFindOpen(false);
    setFindQuery("");
    setActiveMatchIndex(0);
    setMatchCount(0);
  }, [mailId]);

  useEffect(() => {
    if (findOpen) findInputRef.current?.focus();
  }, [findOpen]);

  useEffect(() => {
    if (!requestMoveDialog || requestMoveDialog.nonce === consumedMoveNonceRef.current) return;
    consumedMoveNonceRef.current = requestMoveDialog.nonce;
    if (mailId) setMoveOpen(true);
  }, [requestMoveDialog, mailId]);

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (!primary || !(e.ctrlKey || e.metaKey) || e.key.toLowerCase() !== "f") return;
      // Already open: swallow the keystroke rather than falling through to
      // isEditableElement below, which would otherwise defer to the
      // browser's own find while focus sits inside the find input itself.
      if (findOpen) {
        e.preventDefault();
        return;
      }
      if (isEditableElement(e.target)) return;
      e.preventDefault();
      setFindOpen(true);
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [primary, findOpen]);

  const stepMatch = (direction: 1 | -1) => {
    setActiveMatchIndex((prev) => {
      if (matchCount === 0) return 0;
      return (prev + direction + matchCount) % matchCount;
    });
  };

  const toggle = (id: string) => {
    const next = new Set(expandedIds);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setExpansion({ mailId, ids: next });
  };

  // Switches the open message to another one of this same thread, landing
  // in its folder the way a search hit does. The thread is already on
  // screen, so it seeds the new selection's thread query rather than
  // flashing a skeleton while the same messages are fetched again.
  const openInThread = (id: string) => {
    if (thread && !qc.getQueryData(mailKeys.thread(id))) {
      qc.setQueryData(mailKeys.thread(id), thread);
    }
    void openMessageById(id);
  };

  // More than one message selected replaces the reading pane with the
  // bulk panel entirely; a single-or-no selection leaves it exactly as
  // below, whatever message (if any) happens to be open.
  if (selectionCount > 1) {
    return <BulkPanel />;
  }

  if (!mailId) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-3 p-8 text-muted-foreground">
        <Mail className="h-16 w-16 opacity-30" />
        <p className="text-sm">Select a message to read</p>
      </div>
    );
  }

  if (isLoading) {
    return (
      <div className="flex flex-col gap-4 p-6">
        <Skeleton className="h-8 w-3/4" />
        <Skeleton className="h-4 w-1/2" />
        <Skeleton className="h-4 w-1/3" />
        <Separator />
        <Skeleton className="h-64 w-full" />
      </div>
    );
  }

  if (!primary) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-3 p-8 text-muted-foreground">
        <ShieldAlert className="h-12 w-12 opacity-50" />
        <p className="text-sm">Message not found</p>
      </div>
    );
  }

  if (isDraft) {
    return <DraftEditor mail={primary} onDone={() => requestSelectMail(null)} />;
  }

  const act = (action: IntentAction) =>
    mailAction.perform({ accountId: primary.account_id, mailIds: [primary.id], action });

  // Archive, delete and move first: the ones a narrow pane keeps beside the
  // menu. A phone keeps only those.
  const frequent: ReaderAction[] = [
    {
      key: "archive", label: "Archive", icon: <Archive className="h-4 w-4" />,
      onClick: () => (isGlacier ? setPendingGlacierRestore({ action: "archive" }) : act("archive")),
    },
    isInTrash
      ? {
          key: "expunge", label: "Delete forever", destructive: true,
          icon: <Trash2 className="h-4 w-4" />, onClick: () => setConfirmExpunge(true),
        }
      : {
          key: "trash", label: "Move to trash", icon: <Trash2 className="h-4 w-4" />,
          onClick: () => (isGlacier ? setPendingGlacierRestore({ action: "trash" }) : act("trash")),
        },
    {
      key: "move", label: "Move to…", icon: <FolderInput className="h-4 w-4" />,
      render: (
        <MoveToFolderPopover
          accountId={primary.account_id}
          currentFolderId={primary.folder_id}
          open={moveOpen}
          onOpenChange={setMoveOpen}
          onMove={(targetFolderId) => {
            if (isGlacierFolder(targetFolderId, glacierIds)) {
              setPendingGlacierMove(targetFolderId);
              return;
            }
            if (isGlacier) {
              setPendingGlacierRestore({ action: "move", targetFolderId });
              return;
            }
            mailAction.perform({
              accountId: primary.account_id, mailIds: [primary.id],
              action: "move", targetFolderId,
            });
          }}
          trigger={
            <Button variant="ghost" size="icon" className="h-8 w-8 shrink-0" title="Move to…" aria-label="Move to…">
              <FolderInput className="h-4 w-4" />
            </Button>
          }
        />
      ),
    },
    // Glacier mail takes no spam ruling yet: moving it rules nothing on the
    // stored copy. A message the classifier ruled on shows Not spam and Spam in
    // place of the Junk control -- the same two actions, named for what the
    // message is rather than for whether the verdict was right.
    ...(isGlacier ? [] : primary.verdict ? [
      { key: "not_spam", label: "Not spam", icon: <NotSpamIcon className="h-4 w-4" />, onClick: () => act("not_spam") },
      { key: "spam", label: "Spam", icon: <SpamIcon className="h-4 w-4" />, onClick: () => act("spam") },
    ] : isInJunk ? [
      { key: "not_spam", label: "Remove from Junk", icon: <Undo2 className="h-4 w-4" />, onClick: () => act("not_spam") },
    ] : [
      { key: "spam", label: "Move to Junk", icon: <Ban className="h-4 w-4" />, onClick: () => act("spam") },
    ]),
    {
      key: "read", label: primary.is_seen ? "Mark as unread" : "Mark as read",
      icon: primary.is_seen ? <MailIcon className="h-4 w-4" /> : <MailOpen className="h-4 w-4" />,
      onClick: () => act(primary.is_seen ? "mark_unread" : "mark_read"),
    },
    {
      key: "star", label: primary.is_flagged ? "Unstar" : "Star",
      icon: <Star className={primary.is_flagged ? "h-4 w-4 fill-yellow-400 text-yellow-400" : "h-4 w-4"} />,
      onClick: () => act(primary.is_flagged ? "unflag" : "flag"),
    },
    // The glacier's own permanent delete: offered whatever folder the message
    // sits in, since it never reaches Trash on its way there.
    ...(isGlacier ? [{
      key: "expunge-glacier", label: "Delete forever", destructive: true,
      icon: <Trash2 className="h-4 w-4" />, onClick: () => setConfirmExpungeGlacier(true),
    }] : []),
  ];
  const rare: ReaderAction[] = [
    ...conversationActions(messages, primary, isInTrash, (input) => mailAction.perform(input)),
    { key: "find", label: "Find in message", icon: <Search className="h-4 w-4" />, onClick: () => setFindOpen(true) },
    {
      key: "ask", label: "Ask the assistant about this mail", icon: <Sparkles className="h-4 w-4" />,
      onClick: () => launchAssistant({ kind: "mail", messageId: primary.id, intent: "ask" }),
    },
    // A glaciered message has no rule to write: rules run on mail the server
    // delivers, and the assistant searches the mirror.
    ...(isGlacier ? [] : [{
      key: "rule", label: "Add a rule for mail like this", icon: <Filter className="h-4 w-4" />,
      onClick: () => launchAssistant({ kind: "rule", messageId: primary.id }),
    }]),
    {
      key: "link", label: "Copy link to this message", icon: <Link2 className="h-4 w-4" />,
      onClick: () => {
        const written = navigator.clipboard?.writeText(messageLink(primary.id)) ?? Promise.reject();
        written.then(
          () => pushToast("Link copied", "info", 2000),
          () => pushToast("Could not copy to the clipboard", "error"),
        );
      },
    },
    {
      key: "eml", label: "Download as .eml", icon: <FileDown className="h-4 w-4" />,
      href: api.mails.rawUrl(primary.id), download: `${primary.subject ?? "message"}.eml`,
    },
  ];

  // The subject keeps its own line and the actions theirs, so a long subject
  // never squeezes them. A phone scrolls both away with the mail.
  const header = (
    <div className="flex shrink-0 flex-col gap-1 border-b p-4 pb-2">
      <h2
        data-print
        title={primary.subject ?? undefined}
        className={cn("break-words text-lg font-semibold leading-tight", !isMobile && "line-clamp-3")}
      >
        {primary.subject ?? "(no subject)"}
        {primary.pendingSince !== undefined &&
          Date.now() - primary.pendingSince >= PENDING_MARKER_DELAY_MS && (
            <Loader2
              data-testid="reader-action-pending"
              aria-label="Waiting for the server"
              className="ml-2 inline h-3.5 w-3.5 animate-spin align-middle text-muted-foreground"
            />
          )}
      </h2>
      {messages.length > 1 && (
        <p className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          <Badge variant="secondary">{messages.length} messages</Badge>
          {/* Which one the buttons and the reply act on. */}
          <span title="The buttons below and the reply act on this one">
            Open: <span className="font-medium text-foreground">{extractSenderName(primary.from_addr)}</span>
          </span>
        </p>
      )}
      <ReaderToolbar frequent={isMobile ? frequent.slice(0, 3) : frequent} rare={isMobile ? [...frequent.slice(3), ...rare] : rare} />
    </div>
  );

  return (
    <div className="flex h-full flex-col">
      {!isMobile && header}

      <ConfirmDialog
        open={confirmExpunge}
        onOpenChange={setConfirmExpunge}
        title="Delete this message forever?"
        description="This removes it from the mail server. It cannot be undone."
        onConfirm={() => {
          mailAction.perform({
            accountId: primary.account_id, mailIds: [primary.id], action: "expunge",
          });
          setConfirmExpunge(false);
        }}
      />

      <ConfirmDialog
        open={confirmExpungeGlacier}
        onOpenChange={setConfirmExpungeGlacier}
        title="Delete this message forever?"
        description="This is the only copy of this message that exists anywhere. Deleting it destroys it completely, and this cannot be undone."
        onConfirm={() => {
          mailAction.perform({
            accountId: primary.account_id, mailIds: [primary.id], action: "expunge",
            confirmed: true,
          });
          setConfirmExpungeGlacier(false);
        }}
      />

      <ConfirmDialog
        open={pendingGlacierMove !== null}
        onOpenChange={(open) => {
          if (!open) setPendingGlacierMove(null);
        }}
        title="Move to the glacier?"
        description={glacierMoveWarning(1)}
        confirmLabel="Move to Glacier"
        onConfirm={() => {
          if (!pendingGlacierMove) return;
          mailAction.perform(
            {
              accountId: primary.account_id, mailIds: [primary.id],
              action: "move", targetFolderId: pendingGlacierMove,
            },
            { undoable: false },
          );
          setPendingGlacierMove(null);
        }}
      />

      <ConfirmDialog
        open={pendingGlacierRestore !== null}
        onOpenChange={(open) => {
          if (!open) setPendingGlacierRestore(null);
        }}
        title={
          pendingGlacierRestore?.action === "trash"
            ? "Move to trash?"
            : pendingGlacierRestore?.action === "archive"
              ? "Archive?"
              : "Move to this folder?"
        }
        description={glacierRestoreWarning(1)}
        confirmLabel={
          pendingGlacierRestore?.action === "trash"
            ? "Move to Trash"
            : pendingGlacierRestore?.action === "archive"
              ? "Archive"
              : "Move"
        }
        onConfirm={() => {
          if (!pendingGlacierRestore) return;
          mailAction.perform({
            accountId: primary.account_id, mailIds: [primary.id],
            ...(pendingGlacierRestore.action === "move"
              ? { action: "move" as const, targetFolderId: pendingGlacierRestore.targetFolderId }
              : { action: pendingGlacierRestore.action }),
          });
          setPendingGlacierRestore(null);
        }}
      />

      {/* The find bar takes its own row above the thread rather than
          floating over it, so the open message's header and its controls
          stay reachable while finding. */}
      <div className="flex min-h-0 flex-1 flex-col">
        {findOpen && (
          <div className="flex shrink-0 items-center gap-2 border-b bg-background p-2">
            <Search className="h-4 w-4 shrink-0 text-muted-foreground" />
            <Input
              ref={findInputRef}
              value={findQuery}
              onChange={(e) => {
                setFindQuery(e.target.value);
                setActiveMatchIndex(0);
              }}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  stepMatch(e.shiftKey ? -1 : 1);
                } else if (e.key === "Escape") {
                  setFindOpen(false);
                }
              }}
              placeholder="Find in message"
              aria-label="Find in message"
              className="h-7 flex-1"
            />
            <span className="shrink-0 text-xs text-muted-foreground">
              {matchCount > 0
                ? `${activeMatchIndex + 1} of ${matchCount}`
                : findQuery
                  ? "No matches"
                  : ""}
            </span>
            <Button
              variant="ghost"
              size="icon"
              className="h-7 w-7"
              disabled={matchCount === 0}
              onClick={() => stepMatch(-1)}
              title="Previous match"
              aria-label="Previous match"
            >
              <ChevronUp className="h-4 w-4" />
            </Button>
            <Button
              variant="ghost"
              size="icon"
              className="h-7 w-7"
              disabled={matchCount === 0}
              onClick={() => stepMatch(1)}
              title="Next match"
              aria-label="Next match"
            >
              <ChevronDown className="h-4 w-4" />
            </Button>
            <Button
              variant="ghost"
              size="icon"
              className="h-7 w-7"
              onClick={() => setFindOpen(false)}
              title="Close find"
              aria-label="Close find"
            >
              <X className="h-4 w-4" />
            </Button>
          </div>
        )}
        {/* What a print shows, with the subject above (globals.css). */}
        <div
          ref={threadScrollRef}
          data-print
          data-slot="reader-thread"
          className="min-h-0 flex-1 overflow-auto"
        >
          {isMobile && header}
          {newestFirst.map((m) => (
            <ThreadMessage
              key={m.id}
              mail={m}
              expanded={expandedIds.has(m.id)}
              isOpened={m.id === primary.id}
              onToggle={() => toggle(m.id)}
              onOpen={() => openInThread(m.id)}
              onLoadImages={() => loadMessageImages.mutate(m.id)}
              searchQuery={findOpen && m.id === primary.id ? findQuery : undefined}
              activeMatchIndex={findOpen && m.id === primary.id ? activeMatchIndex : undefined}
              onMatchCountChange={m.id === primary.id ? setMatchCount : undefined}
            />
          ))}
        </div>
      </div>

      <ReplyBox
        key={primary.id}
        source={primary}
        ownEmail={account.data?.imap_user ?? ""}
      />

    </div>
  );
}
