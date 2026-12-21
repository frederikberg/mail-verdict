"use client";

/**
 * Accept / Tentative / Decline, shared by the invitation card and the
 * calendar popover so a reply that never left reads identically everywhere.
 * The backend writes PARTSTAT immediately even while the reply itself is
 * still in flight, so filling the clicked button optimistically is honest,
 * not optimistic in the risky sense.
 *
 * An answer mails the organizer, so a click first shows what goes out --
 * to whom, from which address, the subject, the text with the note -- and
 * offers to record the answer without mailing anyone. An event without an
 * organizer has nobody to tell and is answered at once.
 */

import { useState } from "react";
import { Check, HelpCircle, Loader2, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";
import { useRespond } from "@/hooks/use-events";
import { useCalendars } from "@/hooks/use-calendars";
import { useIdentities } from "@/hooks/use-identities";
import type { EventInstance, Partstat } from "@/types/api";

type Answer = "accepted" | "tentative" | "declined";

const OPTIONS: { value: Answer; label: string; icon: typeof Check }[] = [
  { value: "accepted", label: "Accept", icon: Check },
  { value: "tentative", label: "Tentative", icon: HelpCircle },
  { value: "declined", label: "Decline", icon: X },
];

/** The dialog's title, by answer. */
const QUESTION: Record<Answer, string> = {
  accepted: "Accept",
  tentative: "Answer tentatively to",
  declined: "Decline",
};

interface RsvpControlProps {
  event: EventInstance;
  /** Told while the confirmation dialog is up -- a host that dismisses
   * itself on an outside press must not, since the dialog is a layer of
   * its own on top of it. */
  onLayerChange?: (open: boolean) => void;
}

export function RsvpControl({ event, onLayerChange }: RsvpControlProps) {
  const respond = useRespond();
  const { data: calendars } = useCalendars();
  const { data: identities } = useIdentities();
  const [pending, setPending] = useState<Answer | null>(null);
  const [comment, setComment] = useState("");

  const calendar = calendars?.find((c) => c.id === event.calendar_id);
  const identity = identities?.find((i) => i.id === calendar?.identity_id);
  const partstat: Partstat | null = event.partstat;
  // The last reply mailed from here speaks for the answer shown only while
  // it carries that answer: one recorded later without a reply has not
  // been sent, whatever happened to the earlier one.
  const ownReply = event.own_reply?.partstat === partstat ? event.own_reply : null;
  const answeredSilently =
    event.own_reply !== null && ownReply === null && partstat !== null && !respond.isPending;
  const organizer = event.organizer;

  // The server refuses an answer written into a read-only calendar.
  const readOnly = event.read_only;

  const send = (value: Answer, sendReply: boolean) => {
    if (!identity || readOnly) return;
    respond.mutate(
      {
        objectId: event.object_id,
        recurrenceId: event.recurrence_id,
        data: {
          identity_id: identity.id,
          partstat: value,
          comment: comment.trim() || undefined,
          send_reply: sendReply,
        },
      },
      { onSuccess: () => setComment("") },
    );
  };

  const ask = (value: Answer) => {
    if (!organizer) {
      send(value, false);
      return;
    }
    setPending(value);
    onLayerChange?.(true);
  };

  const close = () => {
    setPending(null);
    onLayerChange?.(false);
  };

  const subject = pending
    ? `${pending.charAt(0).toUpperCase()}${pending.slice(1)}: ${event.summary}`
    : "";

  return (
    <div data-testid="rsvp" data-partstat={partstat ?? ""} className="flex flex-col gap-1.5">
      <div className="flex gap-1">
        {OPTIONS.map(({ value, label, icon: Icon }) => (
          <Button
            key={value}
            size="sm"
            variant={partstat === value ? "default" : "outline"}
            className={cn("h-9 flex-1 gap-1.5", "sm:h-7")}
            disabled={!identity || readOnly || respond.isPending}
            onClick={() => ask(value)}
          >
            <Icon className="h-3.5 w-3.5" />
            {label}
          </Button>
        ))}
      </div>

      {readOnly && (
        <span className="text-xs text-muted-foreground">
          This calendar is read-only, so the invitation cannot be answered here.
        </span>
      )}
      {!readOnly && !identity && (
        <span className="text-xs text-muted-foreground">
          This calendar has no identity to reply from.
        </span>
      )}

      {identity &&
        (ownReply?.outbox_status === "pending" || ownReply?.outbox_status === "processing") && (
          <span className="flex items-center gap-1 text-xs text-muted-foreground">
            <Loader2 className="h-3 w-3 animate-spin" />
            Sending reply from {identity.address}…
          </span>
        )}
      {answeredSilently && (
        <span className="text-xs text-muted-foreground">Not sent to the organizer</span>
      )}
      {ownReply?.outbox_status === "unknown" && (
        <span className="text-xs text-muted-foreground">Reply status unknown</span>
      )}
      {ownReply?.outbox_status === "sent" && (
        <span className="text-xs text-muted-foreground">Reply sent</span>
      )}
      {ownReply?.outbox_status === "failed" && (
        <span className="text-xs text-muted-foreground">Retrying…</span>
      )}
      {ownReply?.outbox_status === "dead" && (
        <div className="rounded-md bg-destructive/10 p-2 text-xs text-destructive">
          <p>
            You {partstat === "accepted" ? "accepted" : "responded"}, but the organizer has not
            been told. The reply could not be sent
            {ownReply.error ? `: ${ownReply.error}` : "."}
          </p>
          <div className="mt-1 flex items-center gap-2">
            <Button
              size="sm"
              variant="outline"
              className="h-6 px-2 text-xs"
              disabled={respond.isPending}
              onClick={() => send((partstat ?? "accepted") as Answer, true)}
            >
              Send again
            </Button>
          </div>
        </div>
      )}

      <Dialog open={pending !== null} onOpenChange={(open) => !open && close()}>
        <DialogContent size="md" data-testid="rsvp-confirm">
          <DialogHeader>
            <DialogTitle>
              {pending && QUESTION[pending]} “{event.summary || "(no title)"}”?
            </DialogTitle>
          </DialogHeader>
          {pending && organizer && identity && (
            <div className="flex flex-col gap-3">
              <p className="text-sm text-muted-foreground">
                Your answer is mailed to{" "}
                <span className="font-medium text-foreground">
                  {organizer.cn ? `${organizer.cn} <${organizer.email}>` : organizer.email}
                </span>{" "}
                from <span className="font-medium text-foreground">{identity.address}</span>
                {event.is_recurring && ", and answers every occurrence of the series"}.
              </p>
              <div className="rounded-md border bg-muted/30 p-2 text-xs">
                <p className="font-medium">{subject}</p>
                <p className="mt-1 whitespace-pre-wrap text-muted-foreground">
                  {identity.address} has {pending} the invitation.
                  {comment.trim() && `\n\n${comment.trim()}`}
                </p>
                <p className="mt-1 text-muted-foreground">
                  With a calendar reply attached, which updates your answer in the organizer&apos;s
                  calendar.
                </p>
              </div>
              <div className="grid gap-1.5">
                <Label htmlFor="rsvp-note">Note to the organizer (optional)</Label>
                <Textarea
                  id="rsvp-note"
                  value={comment}
                  onChange={(e) => setComment(e.target.value)}
                  rows={2}
                />
              </div>
              <div className="flex flex-wrap justify-end gap-2">
                <Button variant="outline" onClick={close}>
                  Cancel
                </Button>
                <Button
                  variant="outline"
                  title="Mark your answer in your own calendar; the organizer is not told"
                  onClick={() => {
                    send(pending, false);
                    close();
                  }}
                >
                  Don&apos;t send
                </Button>
                <Button
                  onClick={() => {
                    send(pending, true);
                    close();
                  }}
                >
                  Send reply
                </Button>
              </div>
            </div>
          )}
        </DialogContent>
      </Dialog>
    </div>
  );
}
