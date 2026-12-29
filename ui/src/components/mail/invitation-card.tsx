"use client";

/**
 * The card rendered inside a mail message when it carries a calendar
 * invitation (`text/calendar` / `application/ics`). This is where the
 * calendar stops being generic and becomes a mail client's calendar --
 * every status the backend can produce reads as one sentence and one
 * action, never a button that would always fail (a forwarded invitation
 * offers no RSVP, since the identity was never among the attendees).
 */

import { useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useSetAtom } from "jotai";
import { CalendarDays, Loader2, Users, Video } from "lucide-react";
import { Button, buttonVariants } from "@/components/ui/button";
import { LinkedText } from "@/components/common/linked-text";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { RsvpControl, type Answer } from "@/components/calendar/rsvp-control";
import { useIdentities } from "@/hooks/use-identities";
import { resolveCalendarColor } from "@/components/calendar/colors";
import { useCalendars } from "@/hooks/use-calendars";
import { useEventDetail } from "@/hooks/use-events";
import { useImportInvitation, useInvitation } from "@/hooks/use-invitation";
import { calendarDateAtom, selectedEventAtom } from "@/lib/atoms";
import { format } from "@/lib/dates";
import { findMeetingLink } from "@/lib/links";
import { cn } from "@/lib/utils";

const ANSWERS: { value: Answer; label: string }[] = [
  { value: "accepted", label: "Accept" },
  { value: "tentative", label: "Tentative" },
  { value: "declined", label: "Decline" },
];

interface InvitationCardProps {
  messageId: string;
}

export function InvitationCard({ messageId }: InvitationCardProps) {
  const router = useRouter();
  const { data: invitation, isLoading } = useInvitation(messageId);
  const { data: calendars } = useCalendars();
  const importInvitation = useImportInvitation();
  const setCalendarDate = useSetAtom(calendarDateAtom);
  const setSelectedEvent = useSetAtom(selectedEventAtom);
  const [chosenCalendarId, setChosenCalendarId] = useState<string | undefined>();
  const [alwaysUse, setAlwaysUse] = useState(false);
  const [answer, setAnswer] = useState<Answer | undefined>();
  const { data: identities } = useIdentities();

  const { data: fullEvent } = useEventDetail(
    invitation?.status === "imported" || invitation?.status === "updated"
      ? invitation.object_id
      : null,
    null,
  );

  if (isLoading || !invitation) return null;

  const calendar = calendars?.find((c) => c.id === invitation.calendar_id);
  const writableCalendars = (calendars ?? []).filter((c) => !c.read_only);
  // An answer goes out from the calendar's own address, so only a calendar
  // holding the invited one can give it.
  const answersInvited = (identityId: string | null | undefined) => {
    const address = identities?.find((i) => i.id === identityId)?.address;
    return !!address && address.toLowerCase() === invitation.own_address?.toLowerCase();
  };
  // The calendar that can answer, or the only one there is, stands chosen.
  const linkedCalendar = writableCalendars.find((c) => answersInvited(c.identity_id));
  const calendarId =
    chosenCalendarId ?? linkedCalendar?.id ?? (writableCalendars.length === 1 ? writableCalendars[0].id : undefined);
  // "Always use this calendar" gives it the invited address as it is added.
  const canAnswer = alwaysUse || answersInvited(writableCalendars.find((c) => c.id === calendarId)?.identity_id);
  const add = (then?: Answer) => {
    if (!calendarId) return;
    setAnswer(then);
    importInvitation.mutate({ messageId, data: { calendar_id: calendarId, link: alwaysUse } });
  };
  const isForwarded = invitation.own_address === null && invitation.method === "REQUEST";
  const meeting = findMeetingLink(invitation.location, fullEvent?.description);

  const openInCalendar = () => {
    setCalendarDate(new Date(invitation.dtstart));
    if (invitation.object_id) {
      setSelectedEvent({ objectId: invitation.object_id, recurrenceId: null });
    }
    router.push("/calendar");
  };

  return (
    <div
      className={cn(
        "mx-4 mb-3 flex flex-col gap-2 rounded-lg border-l-4 bg-muted/20 p-3",
        invitation.status === "cancelled" && "border-l-destructive bg-destructive/5",
      )}
      style={{
        borderLeftColor:
          invitation.status !== "cancelled"
            ? calendar
              ? resolveCalendarColor(calendar)
              : "var(--muted-foreground)"
            : undefined,
      }}
    >
      <div className="flex items-start gap-2">
        <CalendarDays className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />
        <div className="flex-1">
          <p className="text-sm font-medium">{invitation.summary || "(no title)"}</p>
          <p className="text-xs text-muted-foreground">
            {invitation.all_day
              ? format(new Date(invitation.dtstart), "EEE, d MMM") + " · All day"
              : `${format(new Date(invitation.dtstart), "EEE, d MMM · HH:mm")}–${format(new Date(invitation.dtend), "HH:mm")}`}
          </p>
          {invitation.location && (
            <p className="break-words text-xs text-muted-foreground">
              <LinkedText text={invitation.location} />
            </p>
          )}
          {invitation.organizer && (
            <p className="text-xs text-muted-foreground">
              Invitation from {invitation.organizer.cn || invitation.organizer.email}
            </p>
          )}
          {invitation.attendees.length > 0 && (
            <p className="flex items-center gap-1 text-xs text-muted-foreground">
              <Users className="h-3 w-3" />
              {invitation.attendees.length} attendee{invitation.attendees.length === 1 ? "" : "s"}
              {invitation.own_address && ` — you, as ${invitation.own_address}`}
            </p>
          )}
        </div>
      </div>

      {meeting && invitation.status !== "cancelled" && (
        <a
          href={meeting.url}
          target="_blank"
          rel="noopener noreferrer"
          className={buttonVariants({ size: "sm", className: "w-fit" })}
        >
          <Video className="mr-1 h-3.5 w-3.5" />
          {meeting.label}
        </a>
      )}

      {(invitation.status === "imported" || invitation.status === "updated") && calendar && (
        <div className="text-xs">
          {invitation.status === "updated" ? "Updated in " : "Added to "}
          <span className="font-medium">{calendar.display_name}</span>
          {invitation.status === "updated" && ` (version ${invitation.sequence})`}
        </div>
      )}

      {(invitation.status === "imported" || invitation.status === "updated") &&
        fullEvent &&
        fullEvent.partstat !== null && <RsvpControl event={fullEvent} chosen={answer} />}

      {(invitation.status === "imported" || invitation.status === "updated") &&
        calendar && fullEvent && fullEvent.partstat === null && invitation.own_address !== null && (
          <span className="text-xs text-muted-foreground">
            {calendar.display_name} has no address to answer from: set one under{" "}
            <Link href="/settings/calendar" className="underline">Settings, Calendar</Link>.
          </span>
        )}

      {(invitation.status === "imported" || invitation.status === "updated") && (
        <Button variant="link" size="sm" className="h-auto w-fit p-0 text-xs" onClick={openInCalendar}>
          Open in calendar
        </Button>
      )}

      {invitation.status === "unlinked" && !isForwarded && (
        <div className="flex flex-col gap-2">
          <span className="text-xs text-muted-foreground">Not in a calendar yet</span>
          {/* Answering adds it first; the reply is then shown before it goes. */}
          {calendarId && !canAnswer && (
            <span className="text-xs text-muted-foreground">
              This calendar has no address to answer from. Tick the box below, or set one under{" "}
              <Link href="/settings/calendar" className="underline">Settings, Calendar</Link>.
            </span>
          )}
          <div className={cn("flex gap-1", calendarId && !canAnswer && "hidden")}>
            {ANSWERS.map(({ value, label }) => (
              <Button
                key={value}
                size="sm"
                variant="outline"
                className="h-9 flex-1 sm:h-7"
                disabled={!calendarId || importInvitation.isPending}
                onClick={() => add(value)}
              >
                {label}
              </Button>
            ))}
          </div>
          <div className="flex items-center gap-2">
            <Select value={calendarId ?? ""} onValueChange={(v) => v && setChosenCalendarId(v)}>
              <SelectTrigger size="sm" className="w-48">
                {/* The underlying control only resolves a label itself when
                    given an item list, which nothing here passes -- without
                    this it renders the calendar's raw id. */}
                <SelectValue placeholder="Add to calendar…">
                  {(v: string) =>
                    writableCalendars.find((c) => c.id === v)?.display_name ??
                    "Add to calendar…"
                  }
                </SelectValue>
              </SelectTrigger>
              <SelectContent>
                {writableCalendars.map((c) => (
                  <SelectItem key={c.id} value={c.id}>
                    {c.display_name}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <Button
              size="sm"
              variant="outline"
              disabled={!calendarId || importInvitation.isPending}
              onClick={() => add()}
            >
              {importInvitation.isPending && <Loader2 className="mr-1 h-3 w-3 animate-spin" />}
              Add
            </Button>
          </div>
          <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
            <input
              type="checkbox"
              checked={alwaysUse}
              onChange={(e) => setAlwaysUse(e.target.checked)}
              className="h-3 w-3"
            />
            Always use this calendar for {invitation.organizer?.email ?? "this sender"}
          </label>
        </div>
      )}

      {invitation.status === "unlinked" && isForwarded && (
        <div className="flex flex-col gap-1">
          <span className="text-xs text-muted-foreground">
            You were not invited directly, so a reply cannot be sent.
          </span>
          <div className="flex items-center gap-2">
            <Select value={calendarId ?? ""} onValueChange={(v) => v && setChosenCalendarId(v)}>
              <SelectTrigger size="sm" className="w-48">
                {/* The underlying control only resolves a label itself when
                    given an item list, which nothing here passes -- without
                    this it renders the calendar's raw id. */}
                <SelectValue placeholder="Add to calendar…">
                  {(v: string) =>
                    writableCalendars.find((c) => c.id === v)?.display_name ??
                    "Add to calendar…"
                  }
                </SelectValue>
              </SelectTrigger>
              <SelectContent>
                {writableCalendars.map((c) => (
                  <SelectItem key={c.id} value={c.id}>
                    {c.display_name}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <Button
              size="sm"
              disabled={!calendarId || importInvitation.isPending}
              onClick={() =>
                calendarId &&
                importInvitation.mutate({ messageId, data: { calendar_id: calendarId } })
              }
            >
              {importInvitation.isPending && <Loader2 className="mr-1 h-3 w-3 animate-spin" />}
              Add
            </Button>
          </div>
        </div>
      )}

      {invitation.status === "cancelled" && (
        <p className="text-xs text-destructive">This event was cancelled by the organizer.</p>
      )}

      {invitation.status === "pending_review" && (
        <div className="flex flex-col gap-2 rounded-md border border-amber-500/40 bg-amber-500/5 p-2 text-xs">
          <p className="text-amber-700 dark:text-amber-400">
            This message claims to {invitation.method === "CANCEL" ? "cancel" : "update"} an
            event already in your calendar. Nothing has changed yet — review it before accepting.
          </p>
          <div className="flex flex-col gap-0.5 text-muted-foreground">
            <span>
              Claims to be from{" "}
              <span className="font-medium text-foreground">
                {invitation.organizer?.cn || invitation.organizer?.email || "unknown"}
              </span>
            </span>
            <span>
              Actually sent from{" "}
              <span className="font-medium text-foreground">
                {invitation.from_addr ?? "unknown"}
              </span>
            </span>
          </div>
          <p>
            {invitation.method === "CANCEL"
              ? `Accepting will cancel "${invitation.summary || "this event"}"${calendar ? ` in ${calendar.display_name}` : ""}.`
              : `Accepting will change "${invitation.summary || "this event"}"${calendar ? ` in ${calendar.display_name}` : ""} to the details shown above.`}
          </p>
          <div className="flex items-center gap-2">
            <Button
              size="sm"
              variant={invitation.method === "CANCEL" ? "destructive" : "default"}
              disabled={importInvitation.isPending}
              onClick={() => importInvitation.mutate({ messageId, data: {} })}
            >
              {importInvitation.isPending && <Loader2 className="mr-1 h-3 w-3 animate-spin" />}
              {invitation.method === "CANCEL" ? "Confirm cancellation" : "Accept change"}
            </Button>
            <Button
              variant="link" size="sm" className="h-auto p-0 text-xs" onClick={openInCalendar}
            >
              View current event
            </Button>
          </div>
        </div>
      )}

      {invitation.status === "unauthorized" && (
        <div className="text-xs text-destructive">
          This reply claims to be from an attendee but was not sent by them, so it was not
          applied.{" "}
          <Button variant="link" size="sm" className="h-auto p-0 text-xs" onClick={openInCalendar}>
            View the event
          </Button>
        </div>
      )}

      {invitation.status === "ignored_stale" && (
        <div className="text-xs text-muted-foreground">
          Outdated — a newer version of this invitation has already been applied.{" "}
          <Button variant="link" size="sm" className="h-auto p-0 text-xs" onClick={openInCalendar}>
            View the event
          </Button>
        </div>
      )}

      {invitation.status === "failed" && (
        <div className="flex items-center justify-between gap-2 text-xs text-destructive">
          <span>
            Could not add to {calendar?.display_name ?? "the calendar"}
            {invitation.error ? `: ${invitation.error}` : "."}
          </span>
          <Button
            variant="outline"
            size="sm"
            className="h-6 px-2 text-xs"
            disabled={!invitation.calendar_id || importInvitation.isPending}
            onClick={() =>
              invitation.calendar_id &&
              importInvitation.mutate({ messageId, data: { calendar_id: invitation.calendar_id } })
            }
          >
            Retry
          </Button>
        </div>
      )}

      {invitation.method === "REPLY" && (
        <div className="flex flex-col gap-1 text-xs">
          {invitation.attendees.map((a) => (
            <div key={a.email} className="flex items-center justify-between">
              <span>{a.cn || a.email}</span>
              <span className="text-muted-foreground">{a.partstat}</span>
            </div>
          ))}
          <Button variant="link" size="sm" className="h-auto w-fit p-0 text-xs" onClick={openInCalendar}>
            Open event
          </Button>
        </div>
      )}
    </div>
  );
}
