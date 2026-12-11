"use client";

/**
 * What a chip points at, shown beside the chat so the conversation stays
 * where it was: a mail as the reader draws it, an event, a contact, an
 * order or a rule, each with a way into its own page.
 */

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useQuery } from "@tanstack/react-query";
import { format } from "date-fns";
import { ExternalLink, Filter, X } from "lucide-react";

import { Button, buttonVariants } from "@/components/ui/button";
import { ContactDetail } from "@/components/contacts/contact-detail";
import { ThreadMessage } from "@/components/mail/thread-message";
import { OrderDetailPane } from "@/components/orders/order-detail";
import { useLoadMessageImages, useMailDetail } from "@/hooks/use-mails";
import { useOpenMessage } from "@/hooks/use-open-message";
import { EventDot } from "@/components/assistant/chip";
import { api, ApiError } from "@/lib/api";
import type { PreviewTarget } from "@/lib/assistant/chips";
import { calendarUrl } from "@/lib/calendar-url";
import { splitLinks } from "@/lib/links";
import { cn } from "@/lib/utils";

/** Plain text with its web addresses as links that open in a new tab. */
function linkifyLabel(text: string): React.ReactNode {
  return splitLinks(text).map((part, i) =>
    "url" in part ? (
      <a key={i} href={part.url} target="_blank" rel="noopener noreferrer" className="text-primary underline">
        {part.url}
      </a>
    ) : (
      <span key={i}>{part.text}</span>
    ),
  );
}

function PreviewBar({ open, onClose }: { open: React.ReactNode; onClose: () => void }) {
  return (
    <div className="flex h-12 shrink-0 items-center gap-2 border-b px-3">
      <div className="min-w-0 flex-1">{open}</div>
      <Button variant="ghost" size="icon" className="h-8 w-8" aria-label="Close the preview" onClick={onClose}>
        <X className="h-4 w-4" />
      </Button>
    </div>
  );
}

function MailPreview({ id, onClose }: { id: string; onClose: () => void }) {
  const { data: mail, isLoading, error } = useMailDetail(id);
  const { openMessageById } = useOpenMessage();
  const loadImages = useLoadMessageImages();
  return (
    <>
      <PreviewBar
        onClose={onClose}
        open={
          <Button size="sm" variant="outline" onClick={() => void openMessageById(id)}>
            <ExternalLink className="mr-1 h-3.5 w-3.5" />
            Open in Mail
          </Button>
        }
      />
      <div className="min-h-0 flex-1 overflow-y-auto">
        {isLoading && <p className="p-4 text-sm text-muted-foreground">Loading…</p>}
        {error && <p className="p-4 text-sm text-muted-foreground">This mail could not be opened. It may have been deleted.</p>}
        {mail && (
          <>
            <h3 className="px-4 pt-3 text-base font-semibold">{mail.subject ?? "(no subject)"}</h3>
            <ThreadMessage
              mail={mail}
              expanded
              isOpened={false}
              onToggle={() => {}}
              onOpen={() => void openMessageById(id)}
              onLoadImages={() => loadImages.mutate(id)}
            />
          </>
        )}
      </div>
    </>
  );
}

function EventPreview({ target, onClose }: { target: Extract<PreviewTarget, { kind: "event" }>; onClose: () => void }) {
  const chip = target.chip;
  const { data: event, error } = useQuery({
    queryKey: ["calendar-event", chip.id, chip.recurrence_id ?? null],
    queryFn: () => api.events.get(chip.id, chip.recurrence_id ?? undefined),
    staleTime: 60_000,
    enabled: !chip.missing,
  });
  const start = event?.dtstart ?? chip.starts_at ?? null;
  const end = event?.dtend ?? chip.ends_at ?? null;
  const allDay = event?.all_day ?? chip.all_day ?? false;
  const when = start ? whenText(start, end, allDay) : null;
  const gone = chip.missing || (error instanceof ApiError && error.status === 404);
  return (
    <>
      <PreviewBar
        onClose={onClose}
        open={
          start ? (
            <Link href={calendarUrl("day", new Date(start))} prefetch={false} className={buttonVariants({ variant: "outline", size: "sm" })}>
              <ExternalLink className="mr-1 h-3.5 w-3.5" />
              Open in Calendar
            </Link>
          ) : null
        }
      />
      <div className="flex min-h-0 flex-1 flex-col gap-2 overflow-y-auto p-4 text-sm">
        <h3 className="flex items-center gap-2 text-base font-semibold">
          <EventDot calendarId={event?.calendar_id ?? chip.collection_id} className="h-3 w-3" />
          <span className={cn(gone && "text-muted-foreground line-through")}>{event?.summary ?? chip.label}</span>
        </h3>
        {gone && <p className="text-muted-foreground">This event no longer exists.</p>}
        {when && <p>{when}</p>}
        {event?.location && <p className="text-muted-foreground">{linkifyLabel(event.location)}</p>}
        {event?.description && <p className="whitespace-pre-wrap break-words">{linkifyLabel(event.description)}</p>}
        {(event?.attendees?.length ?? 0) > 0 && (
          <p className="text-muted-foreground">
            With {event!.attendees.map((a) => a.cn || a.email).join(", ")}
          </p>
        )}
        {error && !gone && <p className="text-muted-foreground">More about this event could not be loaded.</p>}
      </div>
    </>
  );
}

function whenText(start: string, end: string | null, allDay: boolean): string {
  const s = new Date(start);
  const day = format(s, "EEE d MMM yyyy");
  if (allDay) return `${day}, all day`;
  const time = (d: Date) => format(d, "HH:mm");
  return end ? `${day}, ${time(s)} to ${time(new Date(end))}` : `${day}, ${time(s)}`;
}

function OrderPreview({ id, onClose }: { id: string; onClose: () => void }) {
  const router = useRouter();
  const href = `/orders?order=${encodeURIComponent(id)}`;
  return (
    <>
      <PreviewBar
        onClose={onClose}
        open={
          <Link href={href} prefetch={false} className={buttonVariants({ variant: "outline", size: "sm" })}>
            <ExternalLink className="mr-1 h-3.5 w-3.5" />
            Open in Orders
          </Link>
        }
      />
      <div className="min-h-0 flex-1 overflow-y-auto">
        {/* Merging, moving and deleting live with the orders list, which
            owns their dialogs: an action from here continues there. */}
        <OrderDetailPane orderId={id} onAction={() => router.push(href)} />
      </div>
    </>
  );
}

export function PreviewPane({ target, onClose }: { target: PreviewTarget; onClose: () => void }) {
  switch (target.kind) {
    case "mail":
      return <MailPreview id={target.id} onClose={onClose} />;
    case "event":
      return <EventPreview target={target} onClose={onClose} />;
    case "contact":
      return (
        <>
          <PreviewBar
            onClose={onClose}
            open={
              <Link href="/contacts" prefetch={false} className={buttonVariants({ variant: "outline", size: "sm" })}>
                <ExternalLink className="mr-1 h-3.5 w-3.5" />
                Open Contacts
              </Link>
            }
          />
          <div className="min-h-0 flex-1 overflow-y-auto">
            <ContactDetail contactId={target.id} />
          </div>
        </>
      );
    case "order":
      return <OrderPreview id={target.id} onClose={onClose} />;
    case "rule":
      return (
        <>
          <PreviewBar
            onClose={onClose}
            open={
              <Link href="/rules" prefetch={false} className={buttonVariants({ variant: "outline", size: "sm" })}>
                <ExternalLink className="mr-1 h-3.5 w-3.5" />
                Open Rules
              </Link>
            }
          />
          <div className="flex flex-col gap-2 p-4 text-sm">
            <h3 className="flex items-center gap-2 text-base font-semibold">
              <Filter className="h-4 w-4 text-muted-foreground" />
              {target.chip.label}
            </h3>
            {target.chip.detail && <p>{target.chip.detail}</p>}
            {target.chip.missing && <p className="text-muted-foreground">This rule no longer exists.</p>}
          </div>
        </>
      );
  }
}
