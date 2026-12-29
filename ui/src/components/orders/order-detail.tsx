"use client";

import { useLayoutEffect, useRef, useState } from "react";
import { format, isSameDay, isSameYear } from "date-fns";
import {
  CalendarDays,
  FileText,
  ImageIcon,
  Lock,
  MoreHorizontal,
  Star,
  Ticket as TicketIcon,
  Trash2,
} from "lucide-react";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { LoadFailed } from "@/components/common/load-failed";
import { ApiError } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { AttachmentPreviewDialog } from "@/components/mail/attachment-preview-dialog";
import { OrderMenuItems } from "@/components/orders/order-actions";
import { OrderFacts } from "@/components/orders/order-facts";
import { OrderFileUploadButton } from "@/components/orders/order-file-upload";
import { OrderPickerDialog } from "@/components/orders/order-picker-dialog";
import { OrderSummaryView } from "@/components/orders/order-summary-view";
import { useDeleteOrderFile, useDetachMail, useOrderDetail } from "@/hooks/use-orders";
import { useOpenMessage } from "@/hooks/use-open-message";
import { useToast } from "@/hooks/use-toast";
import { formatRelativeDate, formatSize } from "@/lib/format";
import { formatEventRange } from "@/lib/order-dates";
import { clearOrderScrollAnchor, readOrderScrollAnchor } from "@/lib/order-scroll-anchor";
import { orderIconEntry } from "@/lib/order-icon";
import { cn } from "@/lib/utils";
import type { OrderActionId } from "@/lib/order-actions";
import type { OrderDocument, OrderListItem, OrderMail } from "@/types/api";

function formatDateRange(first: string | null, last: string | null): string {
  if (!first && !last) return "";
  const start = first ? new Date(first) : null;
  const end = last ? new Date(last) : null;
  const now = new Date();
  const fmt = (d: Date) => format(d, isSameYear(d, now) ? "d MMM" : "d MMM yyyy");
  if (start && end) return isSameDay(start, end) ? fmt(end) : `${fmt(start)} – ${fmt(end)}`;
  return fmt((start ?? end) as Date);
}

const KIND_BADGES: Partial<Record<OrderListItem["kind"], string>> = {
  ticket: "Ticket",
  other: "Other",
};

function documentIcon(contentType: string): typeof FileText {
  if (contentType.startsWith("image/")) return ImageIcon;
  return DOCUMENT_ICONS[contentType] ?? FileText;
}

/** What a click on a document does: a PDF or picture previews in the app,
 * anything else opens in a new tab. */
function isPreviewable(contentType: string): boolean {
  return contentType === "application/pdf" || contentType.startsWith("image/");
}

const DOCUMENT_ICONS: Record<string, typeof FileText> = {
  "application/pdf": FileText,
  "application/vnd.apple.pkpass": TicketIcon,
  "text/calendar": CalendarDays,
  "application/ics": CalendarDays,
};

/** "2 mails · 1 file", whichever of the two the entry has. */
function contentCounts(order: Pick<OrderListItem, "mail_count" | "file_count">): string {
  const parts: string[] = [];
  if (order.mail_count > 0 || order.file_count === 0) {
    parts.push(`${order.mail_count} mail${order.mail_count === 1 ? "" : "s"}`);
  }
  if (order.file_count > 0) {
    parts.push(`${order.file_count} file${order.file_count === 1 ? "" : "s"}`);
  }
  return parts.join(" · ");
}

interface OrderDetailProps {
  orderId: string;
  onBack?: () => void;
  /** Runs an action from the order's menu -- the same runner the list's
   * row menu uses, which also owns the merge and delete dialogs. */
  onAction: (order: OrderListItem, id: OrderActionId) => void;
  /** The pane's own scroll container -- one level up in orders-page.tsx,
   * since it also hosts the phone-width back bar above this component.
   *
   * The element itself rather than a ref to it: React attaches a ref
   * during the commit that renders its own component, so a parent's ref
   * is still null while this child's layout effects run. Handed a ref,
   * the scroll restore below would find nothing on the one commit that
   * matters -- the first after a Back navigation -- and would then depend
   * on some unrelated later render happening to re-run it. As a prop it
   * arrives as an ordinary dependency change instead. */
  scrollContainer?: HTMLDivElement | null;
  /** Called just before a mail row hands off to the normal mail view, so
   * the caller can remember where the list itself was sitting too. */
  onBeforeOpenMail?: (mailKey: string, rowTop: number) => void;
}

export function OrderDetailPane({
  orderId,
  onBack,
  onAction,
  scrollContainer,
  onBeforeOpenMail,
}: OrderDetailProps) {
  const query = useOrderDetail(orderId);
  const order = query.data;
  const { openMessageById } = useOpenMessage();
  const { push: pushToast } = useToast();
  const detachMail = useDetachMail();
  const deleteFile = useDeleteOrderFile();

  const [movingMail, setMovingMail] = useState<OrderMail | null>(null);
  const [previewDoc, setPreviewDoc] = useState<OrderDocument | null>(null);
  const [deletingDoc, setDeletingDoc] = useState<OrderDocument | null>(null);

  const mailRowRefs = useRef<Map<string, HTMLDivElement>>(new Map());
  // Which anchor ("orderId:mailKey") has already been applied -- not
  // which order.id has been "seen": on a Back navigation the browser can
  // restore this same mounted component rather than remounting it, so a
  // guard keyed on order.id alone would have already marked this order
  // "attempted" on the very first visit, before any anchor existed, and
  // then silently skip the real one written moments later by opening a
  // mail. Keying on the anchor's own identity means a fresh anchor is
  // never mistaken for one already handled.
  const appliedAnchorKeyRef = useRef<string | null>(null);

  // Coming back to this order after opening one of its mails: put the mail
  // row back exactly where it sat on screen. Held while the surrounding
  // content settles (documents/summary can still be loading), released on
  // the reader's first gesture or after 1.5s -- see the scrolling notes on
  // never leaving a hold running forever.
  //
  // A Back navigation is not guaranteed to change `order` or
  // `scrollContainer`'s own identity -- the router can restore this
  // same mounted component rather than remounting it, and React then
  // never re-runs an effect whose dependencies read as unchanged, even
  // though the anchor a click just wrote (external to React state) is
  // new. popstate/pageshow/visibilitychange are the ordinary signals a
  // Back navigation fires regardless of whether React itself re-renders,
  // so the check also runs from those, not only from the dependency
  // array.
  useLayoutEffect(() => {
    // The active hold's own release, if one is running -- so the outer
    // effect's cleanup (an actual unmount, or order/scrollContainer
    // genuinely changing) can tear it down too, not only its own natural
    // end. tryApply can run more than once (mount, then again on a later
    // popstate); without this, an earlier call's listeners would outlive
    // whatever tore this effect down.
    let currentRelease: (() => void) | null = null;

    const tryApply = () => {
      const container = scrollContainer;
      if (!order || !container) return;
      const anchor = readOrderScrollAnchor(order.id);
      if (!anchor) return;
      const anchorKey = `${anchor.orderId}:${anchor.mailKey}`;
      if (appliedAnchorKeyRef.current === anchorKey) return;
      const rowEl = mailRowRefs.current.get(anchor.mailKey);
      if (!rowEl) return; // Mail rows not painted yet -- retry once they are.

      appliedAnchorKeyRef.current = anchorKey;

      const apply = () => {
        const containerRect = container.getBoundingClientRect();
        const rowRect = rowEl.getBoundingClientRect();
        container.scrollTop += rowRect.top - containerRect.top - anchor.rowTop;
      };
      apply();

      let released = false;
      const release = () => {
        if (released) return;
        released = true;
        resizeObserver.disconnect();
        container.removeEventListener("wheel", release);
        container.removeEventListener("touchstart", release);
        container.removeEventListener("pointerdown", release);
        container.removeEventListener("keydown", release);
        window.clearTimeout(timeoutId);
        clearOrderScrollAnchor();
        if (currentRelease === release) currentRelease = null;
      };
      currentRelease = release;

      const resizeObserver = new ResizeObserver(() => {
        if (!released) apply();
      });
      resizeObserver.observe(container);

      container.addEventListener("wheel", release, { passive: true });
      container.addEventListener("touchstart", release, { passive: true });
      container.addEventListener("pointerdown", release);
      container.addEventListener("keydown", release);
      const timeoutId = window.setTimeout(release, 1500);
    };

    tryApply();
    window.addEventListener("popstate", tryApply);
    window.addEventListener("pageshow", tryApply);
    document.addEventListener("visibilitychange", tryApply);
    return () => {
      window.removeEventListener("popstate", tryApply);
      window.removeEventListener("pageshow", tryApply);
      document.removeEventListener("visibilitychange", tryApply);
      currentRelease?.();
    };
  }, [order, scrollContainer]);

  // Taking the last mail out of an order deletes the order, and merging
  // one away deletes it too -- the detail query then answers 404 for an
  // id the URL still names. Without this the pane holds its loading
  // skeleton for good, which reads as a screen that hung rather than as
  // an order that is gone.
  if (query.error instanceof ApiError && query.error.status === 404) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-2 p-8 text-center">
        <p className="text-sm text-muted-foreground">This order no longer exists</p>
      </div>
    );
  }

  if (!order && query.isError) {
    return <LoadFailed what="The order could not be loaded." query={query} />;
  }

  if (!order) {
    return (
      <div className="mx-auto max-w-[720px] px-6 py-6 flex flex-col gap-6">
        <div className="flex items-start gap-4">
          <Skeleton className="h-12 w-12 rounded-2xl" />
          <div className="flex-1 space-y-2">
            <Skeleton className="h-4 w-1/3" />
            <Skeleton className="h-6 w-2/3" />
          </div>
        </div>
        <Skeleton className="h-40 w-full rounded-xl" />
      </div>
    );
  }

  const { Icon, tileClass } = orderIconEntry(order.icon);

  const handleOpenMail = async (mail: OrderMail) => {
    if (mail.location !== "mailbox" || !mail.message_id) return;
    const rowEl = mailRowRefs.current.get(mail.key);
    const container = scrollContainer;
    const rowTop =
      rowEl && container
        ? rowEl.getBoundingClientRect().top - container.getBoundingClientRect().top
        : 0;
    onBeforeOpenMail?.(mail.key, rowTop);
    await openMessageById(mail.message_id);
  };

  return (
    <div className="mx-auto max-w-[720px] px-6 py-6 flex flex-col gap-6">
      {onBack && (
        <Button variant="ghost" size="sm" className="w-fit" onClick={onBack}>
          Back
        </Button>
      )}
      <div className="flex items-start gap-4">
        <div className={cn("h-12 w-12 rounded-2xl flex items-center justify-center", tileClass)}>
          <Icon className="h-6 w-6" />
        </div>
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
            {order.is_favorite && (
              <Star
                className="h-3 w-3 shrink-0 text-amber-500"
                fill="currentColor"
                aria-label="Favorite"
              />
            )}
            {order.merchant}
          </div>
          <h1 className="text-xl font-semibold leading-7 line-clamp-3">{order.subject}</h1>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <span
              className={cn(
                "inline-flex h-6 items-center rounded-full px-2.5 text-sm font-medium",
                order.is_open
                  ? "bg-sky-500/10 text-sky-700 dark:text-sky-300"
                  : "bg-muted text-muted-foreground",
              )}
            >
              {order.status || (order.is_open ? "open" : "finished")}
            </span>
            {KIND_BADGES[order.kind] && (
              <span className="inline-flex h-6 items-center gap-1 rounded-full border px-2.5 text-sm text-muted-foreground">
                {order.kind === "ticket" && <TicketIcon className="h-3.5 w-3.5" />}
                {KIND_BADGES[order.kind]}
              </span>
            )}
            {order.event_start && (
              <span className="inline-flex items-center gap-1 text-sm font-medium">
                <CalendarDays className="h-3.5 w-3.5 text-muted-foreground" />
                {formatEventRange(order.event_start, order.event_end, new Date())}
              </span>
            )}
            <span className="text-xs text-muted-foreground">
              {contentCounts(order)}
              {formatDateRange(order.first_activity_at, order.last_activity_at) &&
                ` · ${formatDateRange(order.first_activity_at, order.last_activity_at)}`}
            </span>
            {!order.is_open && order.open_set_by === "auto" && (
              <span className="text-xs text-muted-foreground">· closed automatically</span>
            )}
            {order.is_sealed && (
              <span
                className="inline-flex items-center gap-1 text-xs text-muted-foreground"
                title="No more mail is added to this order"
              >
                <Lock className="h-3 w-3" />
                Sealed
              </span>
            )}
          </div>
        </div>
        <DropdownMenu>
          <DropdownMenuTrigger render={<Button variant="ghost" size="icon" aria-label="Order actions" />}>
            <MoreHorizontal className="h-4 w-4" />
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="w-auto min-w-52">
            <OrderMenuItems order={order} onAction={onAction} />
          </DropdownMenuContent>
        </DropdownMenu>
      </div>

      <div className="rounded-xl border bg-card p-4 text-sm leading-6">
        <OrderSummaryView text={order.summary} />
        {order.text_stale && (
          <p className="mt-2 text-xs text-muted-foreground">Updating the summary…</p>
        )}
      </div>

      <OrderFacts facts={order.facts} />

      <div>
        <div className="mb-2 flex items-center justify-between gap-2">
          <div className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
            Documents
          </div>
          <OrderFileUploadButton orderId={order.id} />
        </div>
        {order.documents.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            Attachments of its mails and files you add show up here.
          </p>
        ) : (
          <div className="flex flex-wrap gap-2">
            {order.documents.map((doc) => {
              const DocIcon = documentIcon(doc.content_type);
              return (
                <div
                  key={doc.id}
                  data-testid="order-document"
                  className="inline-flex items-stretch overflow-hidden rounded-md border text-xs"
                >
                  <button
                    type="button"
                    disabled={doc.download_url === null}
                    title={doc.download_url === null ? "No longer available" : undefined}
                    className="inline-flex min-h-8 items-center gap-1.5 px-2 py-1 hover:bg-accent/50 disabled:cursor-default disabled:opacity-50"
                    onClick={() => {
                      if (!doc.download_url) return;
                      if (isPreviewable(doc.content_type)) setPreviewDoc(doc);
                      else window.open(doc.download_url, "_blank", "noopener");
                    }}
                  >
                    <DocIcon className="h-3.5 w-3.5" />
                    <span>{doc.filename.slice(0, 28)}</span>
                    <span className="text-muted-foreground">{formatSize(doc.size_bytes)}</span>
                  </button>
                  {doc.source === "file" && (
                    <button
                      type="button"
                      aria-label={`Delete ${doc.filename}`}
                      className="flex w-8 items-center justify-center border-l text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
                      onClick={() => setDeletingDoc(doc)}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>

      {order.mails.length > 0 && (
        <div>
          <div className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground mb-2">
            Mails
          </div>
          <div className="rounded-xl border overflow-hidden">
            {order.mails.map((mail) => (
              <div
                key={mail.key}
                ref={(el) => {
                  if (el) mailRowRefs.current.set(mail.key, el);
                  else mailRowRefs.current.delete(mail.key);
                }}
                data-testid="order-mail-row"
                data-mail-key={mail.key}
                className={cn(
                  "h-14 px-4 flex items-center gap-3 border-b last:border-b-0",
                  mail.location === "gone" && "opacity-50",
                )}
                title={mail.location === "gone" ? "No longer in the mailbox" : undefined}
              >
                <button
                  type="button"
                  disabled={mail.location === "gone"}
                  onClick={() => handleOpenMail(mail)}
                  className="min-w-0 flex-1 text-left disabled:cursor-default"
                >
                  <div className="flex items-center gap-2">
                    <span
                      className={cn(
                        "h-2 w-2 rounded-full shrink-0",
                        mail.is_seen === false
                          ? "bg-sky-500"
                          : "border border-muted-foreground/40",
                      )}
                    />
                    <span className="text-sm font-medium truncate">{mail.from_addr}</span>
                    <span className="ml-auto text-xs text-muted-foreground tabular-nums shrink-0">
                      {formatRelativeDate(mail.received_at)}
                    </span>
                  </div>
                  <div className="text-sm text-muted-foreground truncate">{mail.subject}</div>
                </button>
                {mail.location !== "gone" && (
                  <DropdownMenu>
                    <DropdownMenuTrigger
                      render={
                        <Button
                          variant="ghost"
                          size="icon"
                          aria-label={`Actions for ${mail.subject}`}
                        />
                      }
                    >
                      <MoreHorizontal className="h-4 w-4" />
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end">
                      <DropdownMenuItem
                        onClick={() => detachMail.mutate({ orderId: order.id, mailKey: mail.key })}
                      >
                        Remove from this order
                      </DropdownMenuItem>
                      <DropdownMenuItem onClick={() => setMovingMail(mail)}>
                        Move to another order…
                      </DropdownMenuItem>
                    </DropdownMenuContent>
                  </DropdownMenu>
                )}
              </div>
            ))}
          </div>
        </div>
      )}

      <OrderPickerDialog
        open={movingMail !== null}
        onOpenChange={(open) => {
          if (!open) setMovingMail(null);
        }}
        excludeId={order.id}
        onChoose={(targetId) => {
          if (movingMail) {
            detachMail.mutate({ orderId: order.id, mailKey: movingMail.key, moveTo: targetId });
          }
          setMovingMail(null);
        }}
      />

      {previewDoc?.download_url && (
        <AttachmentPreviewDialog
          url={previewDoc.download_url}
          attachment={{
            id: previewDoc.id,
            filename: previewDoc.filename,
            content_type: previewDoc.content_type,
            size_bytes: previewDoc.size_bytes,
          }}
          onOpenChange={(open) => {
            if (!open) setPreviewDoc(null);
          }}
        />
      )}

      <ConfirmDialog
        open={deletingDoc !== null}
        onOpenChange={(open) => {
          if (!open) setDeletingDoc(null);
        }}
        title="Delete this file?"
        description={`${deletingDoc?.filename ?? "The file"} and what was read from it are removed. An entry that holds nothing else goes with it.`}
        confirmLabel="Delete file"
        onConfirm={() => {
          const target = deletingDoc;
          setDeletingDoc(null);
          if (target?.file_id) deleteFile.mutate({ orderId: order.id, fileId: target.file_id });
        }}
      />
    </div>
  );
}
