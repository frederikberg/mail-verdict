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
 * organizer has nobody to tell and is answered at once. On an occurrence of
 * a series the dialog also asks whether the answer is for that occurrence
 * or the whole series.
 *
 * Accepting or answering tentatively also says which reminder the person
 * will get, and stores that choice with the answer: the server never adds
 * one by itself, so an accepted invitation without one never reminds.
 */

import { useEffect, useRef, useState } from "react";
import { Check, HelpCircle, Loader2, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { allDayInstant } from "@/components/calendar/layout";
import { format } from "@/lib/dates";
import { cn } from "@/lib/utils";
import {
  answerReminderDefault,
  answerReminders,
  offsetLabel,
  presetOffsets,
  reminderLabel,
} from "@/lib/event-reminders";
import { useRespond } from "@/hooks/use-events";
import { useCalendars } from "@/hooks/use-calendars";
import { useIdentities } from "@/hooks/use-identities";
import type { EventInstance, EventReminder, Partstat } from "@/types/api";

export type Answer = "accepted" | "tentative" | "declined";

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

/** The reminder row's choices: none, the reminders the event already has
 * (kept as they are, however many), the calendar's usual one when it is
 * not a preset, and the presets that fit a timed or an all-day event. */
function reminderChoices(
  event: EventInstance, initial: EventReminder[],
): { key: string; label: string; reminders: EventReminder[] }[] {
  const choices: { key: string; label: string; reminders: EventReminder[] }[] = [
    { key: "none", label: "None", reminders: [] },
  ];
  const presets = presetOffsets(event.all_day);
  const single = initial.length === 1 && initial[0].offset_minutes !== null ? initial[0].offset_minutes : null;
  if (initial.length > 0 && (single === null || !presets.includes(single))) {
    choices.push({
      key: "initial",
      label: initial.map((r) => reminderLabel(r, event.all_day)).join(", "),
      reminders: initial,
    });
  }
  for (const offset of presets) {
    choices.push({
      key: `o${offset}`,
      label: offsetLabel(offset, event.all_day),
      reminders: [{ offset_minutes: offset, at: null }],
    });
  }
  return choices;
}

function initialChoiceKey(initial: EventReminder[], allDay: boolean): string {
  if (initial.length === 0) return "none";
  const single = initial.length === 1 ? initial[0].offset_minutes : null;
  return single !== null && presetOffsets(allDay).includes(single) ? `o${single}` : "initial";
}

interface RsvpControlProps {
  event: EventInstance;
  /** Told while the confirmation dialog is up -- a host that dismisses
   * itself on an outside press must not, since the dialog is a layer of
   * its own on top of it. */
  onLayerChange?: (open: boolean) => void;
  /** An answer already chosen before the event existed: asked for as soon as
   * it can be given, once. */
  chosen?: Answer;
}

export function RsvpControl({ event, onLayerChange, chosen }: RsvpControlProps) {
  const respond = useRespond();
  const { data: calendars } = useCalendars();
  const { data: identities } = useIdentities();
  const [pending, setPending] = useState<Answer | null>(null);
  const [comment, setComment] = useState("");
  const [reminderKey, setReminderKey] = useState("none");
  const [wholeSeries, setWholeSeries] = useState(true);

  const calendar = calendars?.find((c) => c.id === event.calendar_id);
  const initialReminders = answerReminderDefault(event, calendar?.resolved_default_reminder_minutes);
  const choices = reminderChoices(event, initialReminders);
  const chosenReminders = choices.find((c) => c.key === reminderKey)?.reminders ?? [];
  const offersReminder = pending === "accepted" || pending === "tentative";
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
  // ...and one to what the organizer changed or cancelled by mail, until
  // that mail is applied.
  const held = event.held_change ?? null;
  // One occurrence of a series can be answered on its own, as the phones
  // offer; the whole series stays the default.
  const isOccurrence = event.is_recurring && event.recurrence_id !== null;
  const occurrenceDay = format(
    event.all_day ? allDayInstant(event.dtstart) : new Date(event.dtstart), "EEE d MMM",
  );

  const send = (value: Answer, sendReply: boolean, reminders?: EventReminder[], occurrence?: string) => {
    if (!identity || readOnly || held) return;
    respond.mutate(
      {
        objectId: event.object_id,
        recurrenceId: event.recurrence_id,
        data: {
          identity_id: identity.id,
          partstat: value,
          recurrence_id: occurrence,
          comment: comment.trim() || undefined,
          send_reply: sendReply,
          reminders,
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
    setReminderKey(initialChoiceKey(initialReminders, event.all_day));
    setWholeSeries(true);
    onLayerChange?.(true);
  };

  const askedRef = useRef(false);
  const answerable = !!identity && !readOnly && !held;
  useEffect(() => {
    if (!chosen || askedRef.current || !answerable) return;
    askedRef.current = true;
    ask(chosen);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chosen, answerable]);

  const close = () => {
    setPending(null);
    onLayerChange?.(false);
  };

  const reply = (sendReply: boolean) => {
    if (!pending) return;
    send(
      pending,
      sendReply,
      answerReminders(pending, chosenReminders, event),
      isOccurrence && !wholeSeries ? (event.recurrence_id ?? undefined) : undefined,
    );
    close();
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
            disabled={!identity || readOnly || held !== null || respond.isPending}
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
      {!readOnly && held === "change" && (
        <span className="text-xs text-muted-foreground">
          The organizer changed this by mail: answer once the change is applied.
        </span>
      )}
      {!readOnly && held === "cancellation" && (
        <span className="text-xs text-muted-foreground">
          The organizer cancelled this by mail, so there is nothing to answer.
        </span>
      )}
      {!readOnly && !held && !identity && (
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
              disabled={held !== null || respond.isPending}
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
                {event.is_recurring && (wholeSeries || !isOccurrence)
                  ? ", and answers every occurrence of the series"
                  : ""}
                {isOccurrence && !wholeSeries ? `, and answers ${occurrenceDay} only` : ""}.
              </p>
              {isOccurrence && (
                <div className="grid gap-1.5">
                  <Label id="rsvp-scope">Applies to</Label>
                  <div role="radiogroup" aria-labelledby="rsvp-scope" className="flex gap-1">
                    {[
                      { series: false, label: `This event, ${occurrenceDay}` },
                      { series: true, label: "The whole series" },
                    ].map((o) => (
                      <Button
                        key={o.label}
                        type="button"
                        role="radio"
                        aria-checked={wholeSeries === o.series}
                        size="sm"
                        variant={wholeSeries === o.series ? "default" : "outline"}
                        className="flex-1"
                        onClick={() => setWholeSeries(o.series)}
                      >
                        {o.label}
                      </Button>
                    ))}
                  </div>
                </div>
              )}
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
              {offersReminder && (
                <div className="grid gap-1.5">
                  <Label htmlFor="rsvp-reminder">Your reminder</Label>
                  <Select value={reminderKey} onValueChange={(v) => v && setReminderKey(v)}>
                    <SelectTrigger id="rsvp-reminder" className="w-full">
                      <SelectValue>
                        {(v: string) => choices.find((c) => c.key === v)?.label ?? "None"}
                      </SelectValue>
                    </SelectTrigger>
                    <SelectContent>
                      {choices.map((c) => (
                        <SelectItem key={c.key} value={c.key}>
                          {c.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  <p className="text-xs text-muted-foreground">
                    Kept in your own calendar; the organizer is not told.
                  </p>
                </div>
              )}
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
                  onClick={() => reply(false)}
                >
                  Don&apos;t send
                </Button>
                <Button onClick={() => reply(true)}>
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
