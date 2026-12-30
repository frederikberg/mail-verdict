"use client";

import {
  Star, Archive, Ban, Undo2, Trash2, MailOpen, Mail as MailIcon, Loader2, Paperclip, Reply,
} from "lucide-react";
import { cn } from "@/lib/utils";
import { extractEmail, extractSenderName, formatRelativeDate, recipientLine } from "@/lib/format";
import { InitialsAvatar } from "@/components/common/initials-avatar";
import { Badge } from "@/components/ui/badge";
import { Checkbox } from "@/components/ui/checkbox";
import { useContactPhotoIndex } from "@/hooks/use-contacts";
import { isRowUnread } from "@/lib/mail-unread";
import { ACTION_LABELS, PENDING_MARKER_DELAY_MS, type RowIntentMarks } from "@/lib/mail-intents";
import type { MailRowAction, MessageSummary } from "@/types/api";

// Opacity/pointer-events only -- these are ordinary flex children (or, for
// the checkbox slot, absolutely positioned over the avatar) rather than a
// second layer floating over the row's content, so nothing here can ever
// overprint the subject or snippet text below.
//
// Keyed on DragMail's own [data-kbd-focus], not :focus-within: its wrapper
// is the row's one real tab stop (dnd-kit puts tabIndex there for
// keyboard-driven dragging), and an ordinary mouse click focuses it the
// same as a Tab press does. :focus-within cannot tell those apart, so a
// clicked-open row kept showing its hover state -- checkbox instead of
// avatar, actions pinned open -- for as long as it stayed selected.
// :focus-visible would answer this correctly for a real Tab press, but
// not for a *programmatic* .focus() call (an accessibility test, an
// assistive technology), which Chromium's own heuristic there often does
// not grant -- data-kbd-focus is DragMail's own hand-rolled equivalent,
// which does.
// Hidden controls take a hairline each rather than a button's width -- still there
// for focus and assistive technology -- so a sender name uses the line until
// the row is hovered or reached by keyboard.
const revealOnHoverClass =
  "w-px overflow-hidden px-0 group-hover/row:w-auto group-hover/row:px-1 group-data-[kbd-focus]/row:w-auto group-data-[kbd-focus]/row:px-1 opacity-0 pointer-events-none group-hover/row:opacity-100 group-hover/row:pointer-events-auto group-data-[kbd-focus]/row:opacity-100 group-data-[kbd-focus]/row:pointer-events-auto";

/** The first recipient, for a row's avatar. */
function recipientName(to: string[] | null, names?: (string | null)[]): string {
  return names?.[0] ?? (to?.[0] ? extractSenderName(to[0]) : "?");
}

interface MailListItemProps {
  /** The row as shown: the server's fields with pending mail actions on top. */
  mail: MessageSummary & RowIntentMarks;
  /** The row's account, as the avatar's badge -- given only where rows from
   * several accounts share one list (a unified view). The avatar is the
   * one place it is shown; the sender line never repeats it. */
  accountEmoji?: string | null;
  accountName?: string;
  isSelected: boolean;
  isFocused?: boolean;
  isChecked: boolean;
  selectionMode: boolean;
  /** True when the row's folder is Junk -- swaps the Junk control for Remove from Junk. */
  isJunk?: boolean;
  /** The row's folder holds mail this person wrote (Sent, Drafts): the row
   * names who it went to instead of who sent it. */
  isOutgoing?: boolean;
  /** True for a message already in the glacier -- a stray hover-click
   * here must never restore it to the mail server with no confirmation,
   * so the row offers only what it can do without one (star, read
   * state); Junk and a restore both need the reading pane, which has
   * room for the confirmation either one takes. */
  isGlacier?: boolean;
  /** A row action here is scoped to the thread's latest message only --
   * the tooltip says so rather than leaving it ambiguous. */
  isThreaded?: boolean;
  onOpen: (mailId: string) => void;
  /** A primary press on the row -- the click that opens it follows a
   * hundred milliseconds or so later, time enough to start fetching. */
  onPressStart?: (mailId: string) => void;
  onCheckToggle: (mailId: string, shiftKey: boolean) => void;
  onAction?: (mailId: string, action: MailRowAction, mailAccountId?: string) => void;
  /** Send a failed action on this row again. */
  onRetryIntent?: (intentId: string) => void;
  /** Give up on a failed action on this row. */
  onDiscardIntent?: (intentId: string) => void;
}

/**
 * One row of any mail list -- a folder's or a unified view's.
 *
 * Unread is carried by four things at once, so it survives a glance in
 * either theme: a dot in a gutter column of its own (every sender lines up
 * whatever the state), a tinted row, a bold sender and a full-contrast
 * subject. A read row is quieter throughout. The subject is bold on every
 * row, a step smaller than the sender, so weight alone never has to tell
 * the two states apart.
 */
export function MailListItem({
  mail,
  accountEmoji,
  accountName,
  isSelected,
  isFocused,
  isChecked,
  selectionMode,
  isJunk,
  isOutgoing,
  isGlacier,
  isThreaded,
  onOpen,
  onPressStart,
  onCheckToggle,
  onAction,
  onRetryIntent,
  onDiscardIntent,
}: MailListItemProps) {
  // Sent and Drafts would say one's own name on every row.
  const person = isOutgoing ? mail.to_addrs?.[0] ?? null : mail.from_addr;
  const senderName = isOutgoing ? recipientName(mail.to_addrs, mail.to_names) : extractSenderName(person);
  const senderLine = isOutgoing ? recipientLine(mail.to_addrs, mail.is_draft, mail.to_names) : senderName;
  const threadSuffix = isThreaded ? " (latest message in thread)" : "";
  const unread = isRowUnread(mail);
  // An action the server has not confirmed yet shows only once it has taken
  // long enough to notice -- the ledger re-renders the row at that moment.
  const actionPending =
    mail.pendingSince !== undefined && Date.now() - mail.pendingSince >= PENDING_MARKER_DELAY_MS;
  const failed = mail.failedIntent;

  // One request per account rendered (deduped/cached by TanStack Query
  // across every row sharing it), never one per row -- see
  // useContactPhotoIndex.
  const { data: photoIndex } = useContactPhotoIndex(mail.account_id);
  const senderEmail = extractEmail(person).toLowerCase();
  const photoUrl = photoIndex?.by_email[senderEmail]?.photo_url ?? null;

  const act = (action: MailRowAction) => onAction?.(mail.id, action, mail.account_id);

  const handleRowClick = (e: React.MouseEvent) => {
    // ctrl/cmd+click and shift+click on the row's own text are selection
    // gestures, not "open" -- routed through the same toggle the checkbox
    // uses, which already understands shiftKey as a range extension.
    if (e.ctrlKey || e.metaKey || e.shiftKey) {
      onCheckToggle(mail.id, e.shiftKey);
      return;
    }
    onOpen(mail.id);
  };

  return (
    <div
      data-unread={unread ? "true" : "false"}
      className={cn(
        // No "group"/tabIndex here -- DragMail's own wrapper is the row's
        // one real tab stop (dnd-kit's keyboard-drag support already
        // needs it) and declares the named group every hover/focus
        // reveal below keys off instead.
        "relative flex cursor-pointer select-none items-start gap-3 border-b px-4 py-3 transition-colors",
        isSelected
          ? "bg-accent border-l-2 border-l-primary"
          : isChecked
            ? "bg-accent/70"
            : unread
              ? "bg-sky-500/[0.07] hover:bg-sky-500/[0.12] dark:bg-sky-400/[0.08] dark:hover:bg-sky-400/[0.13]"
              : "hover:bg-accent/50",
        isFocused && "ring-2 ring-inset ring-ring",
        mail.pending_sync && "opacity-60",
      )}
      onClick={handleRowClick}
      onPointerDown={(e) => {
        // A mouse press only: a touch pointerdown also starts every scroll
        // that begins on a row, and a press on one of the row's own
        // controls opens nothing.
        if (e.pointerType !== "mouse" || e.button !== 0) return;
        if (e.ctrlKey || e.metaKey || e.shiftKey) return;
        if ((e.target as HTMLElement).closest("button, a, input, [role='checkbox']")) return;
        onPressStart?.(mail.id);
      }}
    >
      {/* The unread marker's own column: the row's left padding, centred on
          the sender line. */}
      {unread && (
        <span
          data-testid="unread-dot"
          className="absolute left-1.5 top-[18px] h-2 w-2 rounded-full bg-sky-500 dark:bg-sky-400"
        >
          <span className="sr-only">Unread</span>
        </span>
      )}

      {/* Avatar/checkbox slot -- the checkbox is how selection starts. */}
      <div className="relative h-8 w-8 shrink-0">
        <InitialsAvatar
          name={senderName}
          photoUrl={photoUrl}
          colorSeed={senderEmail || senderName}
          className={cn(
            "absolute inset-0",
            selectionMode
              ? "hidden"
              : "opacity-100 transition-opacity group-hover/row:opacity-0 group-data-[kbd-focus]/row:opacity-0",
          )}
          badge={
            accountEmoji && (
              <span data-testid="account-badge" title={accountName}>
                {accountEmoji}
              </span>
            )
          }
        />
        <div
          className={cn(
            "absolute inset-0 flex items-center justify-center",
            selectionMode
              ? "opacity-100"
              : "opacity-0 pointer-events-none transition-opacity group-hover/row:opacity-100 group-hover/row:pointer-events-auto group-data-[kbd-focus]/row:opacity-100 group-data-[kbd-focus]/row:pointer-events-auto",
          )}
        >
          <Checkbox
            checked={isChecked}
            onCheckedChange={() => {}}
            onClick={(e) => {
              e.stopPropagation();
              onCheckToggle(mail.id, e.shiftKey);
            }}
            className="h-4 w-4"
          />
        </div>
      </div>

      {/* Content -- always the row's full width; every hover-only control
          lives in the header line's trailing group below rather than
          floating over this area, so nothing here is ever at risk of
          overprinting the subject or snippet. Star (once flagged) is the
          one control a row shows *persistently*. */}
      <div className="flex min-w-0 flex-1 flex-col justify-center overflow-hidden">
        <div data-slot="row-sender-line" className="flex items-center gap-2">
          <span
            data-slot="row-sender"
            className={cn(
              "truncate text-sm",
              unread ? "font-bold text-foreground" : "font-normal text-foreground/75",
            )}
          >
            {senderLine}
          </span>
          {(mail.pending_sync || actionPending) && (
            <Loader2
              data-testid={actionPending ? "row-action-pending" : undefined}
              className="h-3 w-3 shrink-0 animate-spin text-muted-foreground"
            />
          )}
          {/* Every button here stays in the DOM at all times -- only
              opacity/pointer-events toggle on hover or keyboard focus --
              so nothing shifts under the pointer as the row reveals
              itself, and the reserved width keeps the sender/date apart
              whether or not anything is actually shown. Ordinary flex
              children, not an absolutely positioned overlay: they can
              only ever push the sender name to truncate further, never
              sit on top of text below. */}
          <div className="ml-auto flex shrink-0 items-center gap-0.5">
            <button
              className={cn(
                "rounded-md p-1 text-muted-foreground hover:bg-muted hover:text-foreground transition-colors",
                !mail.is_flagged && revealOnHoverClass,
              )}
              onClick={(e) => {
                e.stopPropagation();
                act(mail.is_flagged ? "unflag" : "flag");
              }}
              title={mail.is_flagged ? "Unstar" : "Star"}
              aria-label={mail.is_flagged ? "Unstar" : "Star"}
            >
              <Star
                className={cn(
                  "h-3.5 w-3.5",
                  mail.is_flagged
                    ? "fill-yellow-400 text-yellow-400"
                    : "text-muted-foreground",
                )}
              />
            </button>
            {/* Archive, Junk and Move to trash all restore a glaciered
                message to the mail server -- offered nowhere on the row,
                which has no room for the confirmation that takes. The
                reading pane has both the spam ruling and the restore
                confirmation for a glacier row; this row keeps only what
                it can do without either. */}
            {!isGlacier && (
              <button
                className={cn(
                  "rounded-md p-1 text-muted-foreground hover:bg-muted hover:text-foreground transition-colors",
                  revealOnHoverClass,
                )}
                onClick={(e) => {
                  e.stopPropagation();
                  act("archive");
                }}
                title={`Archive${threadSuffix}`}
                aria-label={`Archive${threadSuffix}`}
              >
                <Archive className="h-3.5 w-3.5" />
              </button>
            )}
            {!isGlacier && (isJunk ? (
              <button
                className={cn(
                  "rounded-md p-1 text-muted-foreground hover:bg-muted hover:text-foreground transition-colors",
                  revealOnHoverClass,
                )}
                onClick={(e) => {
                  e.stopPropagation();
                  act("not_spam");
                }}
                title={`Remove from Junk${threadSuffix}`}
                aria-label={`Remove from Junk${threadSuffix}`}
              >
                <Undo2 className="h-3.5 w-3.5" />
              </button>
            ) : (
              <button
                className={cn(
                  "rounded-md p-1 text-muted-foreground hover:bg-muted hover:text-foreground transition-colors",
                  revealOnHoverClass,
                )}
                onClick={(e) => {
                  e.stopPropagation();
                  act("spam");
                }}
                title={`Move to Junk${threadSuffix}`}
                aria-label={`Move to Junk${threadSuffix}`}
              >
                <Ban className="h-3.5 w-3.5" />
              </button>
            ))}
            {!isGlacier && (
              <button
                className={cn(
                  "rounded-md p-1 text-muted-foreground hover:bg-muted hover:text-destructive transition-colors",
                  revealOnHoverClass,
                )}
                onClick={(e) => {
                  e.stopPropagation();
                  act("trash");
                }}
                title={`Move to trash${threadSuffix}`}
                aria-label={`Move to trash${threadSuffix}`}
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            )}
            {/* Revealed on hover like every other row action. The dot says
                whether the row is unread; this icon shows the action it
                takes -- the opposite state -- so left visible it would be a
                second, contradicting state marker. */}
            <button
              className={cn(
                "rounded-md p-1 text-muted-foreground hover:bg-muted hover:text-foreground transition-colors",
                revealOnHoverClass,
              )}
              onClick={(e) => {
                e.stopPropagation();
                act(unread ? "mark_read" : "mark_unread");
              }}
              title={unread ? "Mark as read" : "Mark as unread"}
              aria-label={unread ? "Mark as read" : "Mark as unread"}
            >
              {unread ? (
                <MailOpen className="h-3.5 w-3.5" />
              ) : (
                <MailIcon className="h-3.5 w-3.5" />
              )}
            </button>
            {mail.is_answered && (
              <Reply className="h-3 w-3 shrink-0 text-muted-foreground" role="img" aria-label="Answered" />
            )}
            {mail.has_attachments && (
              <Paperclip className="h-3 w-3 shrink-0 text-muted-foreground" role="img" aria-label="Has attachments" />
            )}
            <span
              data-slot="row-date"
              className={cn(
                "text-xs",
                unread ? "font-semibold text-foreground" : "text-muted-foreground",
              )}
            >
              {formatRelativeDate(mail.received_at)}
            </span>
          </div>
        </div>
        <div className="flex items-center gap-1.5 truncate">
          <span
            data-slot="row-subject"
            className={cn(
              "truncate text-[13px] font-semibold",
              unread ? "text-foreground" : "text-muted-foreground",
            )}
          >
            {mail.subject ?? "(no subject)"}
          </span>
          {mail.conversation_count && mail.conversation_count > 1 && (
            <Badge variant="secondary" className="h-4 shrink-0 px-1 text-[10px]">
              {mail.conversation_count}
            </Badge>
          )}
          {/* Within the subject line's own height, so a row that fails never
              changes size under the list's measurements. */}
          {failed && (
            <span
              data-slot="row-action-failed"
              title={failed.error}
              className="ml-auto flex h-4 shrink-0 items-center gap-1.5 text-[11px] leading-4 text-destructive"
            >
              Could not {ACTION_LABELS[failed.action]}
              <button
                type="button"
                className="font-medium underline underline-offset-2"
                onClick={(e) => {
                  e.stopPropagation();
                  onRetryIntent?.(failed.id);
                }}
              >
                Retry
              </button>
              <button
                type="button"
                className="font-medium underline underline-offset-2"
                onClick={(e) => {
                  e.stopPropagation();
                  onDiscardIntent?.(failed.id);
                }}
              >
                Discard
              </button>
            </span>
          )}
        </div>
        {mail.snippet && (
          <div className="line-clamp-1 text-xs text-muted-foreground">
            {mail.snippet}
          </div>
        )}
      </div>
    </div>
  );
}
