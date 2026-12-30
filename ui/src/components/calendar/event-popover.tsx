"use client";

/**
 * The event's details, opened by clicking an event chip anywhere in the
 * calendar: times, how it repeats, location and description with their
 * links live (and a button for a video meeting), calendar, organizer,
 * attendees with their answers, RSVP, Edit, Delete -- everything readable
 * without opening the editor. Anchored to the chip's bounding rect
 * captured at click time (`eventPopoverAnchorAtom`), since chips live in
 * several different views; taller than the room below it, it scrolls.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { useAtom, useAtomValue, useSetAtom } from "jotai";
import { useRouter } from "next/navigation";
import {
  AlertTriangle, Check, CircleHelp, Loader2, MapPin, Pencil, Repeat, Trash2, User, Users, Video, X,
} from "lucide-react";
import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { Button, buttonVariants } from "@/components/ui/button";
import { EventChangeDialog } from "@/components/calendar/event-change-dialog";
import { EventEditor } from "@/components/calendar/event-editor";
import { RsvpControl } from "@/components/calendar/rsvp-control";
import { LinkedText } from "@/components/common/linked-text";
import { useCalendars } from "@/hooks/use-calendars";
import { useDeleteEvent, useEventDetail } from "@/hooks/use-events";
import { useToast } from "@/hooks/use-toast";
import { resolveCalendarColor } from "@/components/calendar/colors";
import {
  allDayInstant,
  deriveEventLook,
  isEventOrganizedBySelf,
} from "@/components/calendar/layout";
import { useIdentities } from "@/hooks/use-identities";
import {
  eventDeleteRequestAtom,
  eventPopoverAnchorAtom,
  invitationsOpenAtom,
  requestSelectMailAtom,
  selectedEventAtom,
} from "@/lib/atoms";
import { format } from "@/lib/dates";
import { getInitials } from "@/lib/format";
import { deleteToast, mailedCount } from "@/lib/event-mail";
import { findMeetingLink } from "@/lib/links";
import { describeRrule } from "@/lib/recurrence";
import type { Partstat, RecurrenceScope } from "@/types/api";

/** Wide enough for a description to read as text, narrow enough for a phone. */
const WIDTH = 368;
/** The room the popover asks for below its chip before it moves up. */
const WANTED_HEIGHT = 480;

const ANSWER: Partial<Record<Partstat, { label: string; icon: typeof Check; className: string }>> = {
  accepted: { label: "Accepted", icon: Check, className: "text-emerald-600 dark:text-emerald-400" },
  tentative: { label: "Tentative", icon: CircleHelp, className: "text-amber-600 dark:text-amber-400" },
  declined: { label: "Declined", icon: X, className: "text-destructive" },
};

export function EventPopover() {
  const router = useRouter();
  const [selected, setSelected] = useAtom(selectedEventAtom);
  const requestSelectMail = useSetAtom(requestSelectMailAtom);
  const openInvitations = useSetAtom(invitationsOpenAtom);
  const anchor = useAtomValue(eventPopoverAnchorAtom);
  const [deleteRequest, setDeleteRequest] = useAtom(eventDeleteRequestAtom);
  const ref = useRef<HTMLDivElement>(null);
  const [editorOpen, setEditorOpen] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [rsvpLayer, setRsvpLayer] = useState(false);

  const { data: event, isLoading, error } = useEventDetail(
    selected?.objectId ?? null,
    selected?.recurrenceId ?? null,
  );
  const { data: calendars } = useCalendars();
  const { data: identities } = useIdentities();
  const deleteEvent = useDeleteEvent();
  const { push: pushToast } = useToast();
  const calendar = calendars?.find((c) => c.id === event?.calendar_id);
  const calendarIdentityEmail = identities?.find((i) => i.id === calendar?.identity_id)?.address;
  const isRecurring = event?.is_recurring ?? false;
  // A delete cancels for every guest of an event the person organizes.
  const deleteMail =
    event && isEventOrganizedBySelf(event.organizer, calendarIdentityEmail) && event.attendees.length > 0
      ? { invite: [], cancel: [], update: event.attendees.map((a) => a.email) }
      : undefined;

  const requestDelete = useCallback(() => setConfirmDelete(true), []);

  // The editor Sheet and the two confirmation dialogs are layers this
  // popover puts on top of itself, and every one of them -- along with
  // anything they open in turn, such as a Select's own popup -- renders
  // into a portal outside this popover's DOM subtree. So while one is up,
  // this popover is not the topmost layer and must not dismiss itself:
  // any press inside the layer would otherwise read as an outside press
  // and unmount the popover, taking the layer down with it before its own
  // click ever completes. Each layer dismisses itself.
  const hasLayerAbove = editorOpen || confirmDelete || rsvpLayer;

  useEffect(() => {
    if (hasLayerAbove) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") setSelected(null);
    }
    function onPointerDown(e: PointerEvent) {
      if (ref.current?.contains(e.target as Node)) return;
      setSelected(null);
    }
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("pointerdown", onPointerDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("pointerdown", onPointerDown);
    };
  }, [hasLayerAbove, setSelected]);

  // The Delete key has no direct handle on this popover's own confirmation
  // state, so it comes in as an atom instead -- only acted on once the event
  // it named is the one actually loaded here, and only if it can be deleted
  // at all (the Delete button itself is hidden for a read-only event).
  useEffect(() => {
    if (!deleteRequest || !event || event.read_only) return;
    if (deleteRequest.objectId !== event.object_id) return;
    if (deleteRequest.recurrenceId !== (event.recurrence_id ?? null)) return;
    requestDelete();
    setDeleteRequest(null);
  }, [deleteRequest, event, requestDelete, setDeleteRequest]);

  if (!selected) return null;

  const width = Math.min(WIDTH, window.innerWidth - 16);
  const top = anchor
    ? Math.max(8, Math.min(anchor.bottom + 6, window.innerHeight - Math.min(WANTED_HEIGHT, window.innerHeight - 16) - 8))
    : Math.round(window.innerHeight * 0.2);
  const style: React.CSSProperties = anchor
    ? {
        position: "fixed",
        top,
        left: Math.max(8, Math.min(anchor.left, window.innerWidth - width - 8)),
        width,
        maxHeight: window.innerHeight - top - 8,
      }
    : {
        position: "fixed", top, left: "50%", transform: "translateX(-50%)", width,
        maxHeight: window.innerHeight - top - 8,
      };
  const meeting = event ? findMeetingLink(event.location, event.description) : null;
  const repeats = event
    ? describeRrule(event.rrule, event.all_day ? allDayInstant(event.dtstart) : new Date(event.dtstart))
    : null;
  const organizerIsSelf = event ? isEventOrganizedBySelf(event.organizer, calendarIdentityEmail) : false;

  const doDelete = (scope: RecurrenceScope | undefined, notify: boolean) => {
    if (!event) return;
    deleteEvent.mutate(
      { objectId: event.object_id, data: { scope, recurrence_id: event.recurrence_id ?? undefined, notify } },
      {
        onSuccess: (answer) => {
          setConfirmDelete(false);
          setSelected(null);
          // Said when it tells more than the event leaving the calendar:
          // whom the server mailed, or that the guests were not told.
          const chosenNotToMail = !!deleteMail && !notify;
          if (mailedCount(answer?.mailed) > 0 || chosenNotToMail) {
            pushToast(deleteToast(answer, chosenNotToMail), "success");
          }
        },
        onError: (err) => pushToast(`Could not delete event: ${err.message}`, "error", 0),
      },
    );
  };

  return (
    <>
      <div
        ref={ref}
        style={style}
        data-testid="event-popover"
        className="z-50 flex flex-col gap-2 overflow-y-auto overscroll-contain rounded-lg border bg-popover p-3 shadow-lg"
      >
        {isLoading ? (
          <div className="flex items-center justify-center py-6">
            <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
          </div>
        ) : !event ? (
          // A spinner that never stops is indistinguishable from one still
          // loading, so a fetch that came back with nothing says so and
          // carries its reason, rather than presenting as a hang.
          <div className="flex items-start justify-between gap-2">
            <div className="flex items-start gap-1.5 py-1 text-sm text-muted-foreground">
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-destructive" />
              <span>
                This event could not be loaded
                {error ? `: ${error.message}` : "."}
              </span>
            </div>
            <Button variant="ghost" size="icon-xs" onClick={() => setSelected(null)}>
              <X className="h-3.5 w-3.5" />
            </Button>
          </div>
        ) : (
          <>
            <div className="flex items-start justify-between gap-2">
              <div className="flex items-start gap-2">
                <span
                  className="mt-1 h-2.5 w-2.5 shrink-0 rounded-full"
                  style={{
                    background: calendar ? resolveCalendarColor(calendar) : "var(--muted-foreground)",
                  }}
                />
                <div>
                  <p
                    className={
                      deriveEventLook(event).cancelled
                        ? "text-sm font-medium text-muted-foreground line-through"
                        : "text-sm font-medium"
                    }
                  >
                    {deriveEventLook(event).cancelled ? "Cancelled: " : ""}
                    {event.summary || "(no title)"}
                  </p>
                  <p className="text-xs text-muted-foreground">
                    {event.all_day
                      ? format(allDayInstant(event.dtstart), "EEE, d MMM") + " · All day"
                      : `${format(new Date(event.dtstart), "EEE, d MMM · HH:mm")} – ${format(new Date(event.dtend), "HH:mm")}`}
                  </p>
                </div>
              </div>
              <Button variant="ghost" size="icon-xs" onClick={() => setSelected(null)}>
                <X className="h-3.5 w-3.5" />
              </Button>
            </div>

            {/* An organizer's change or cancellation that waits in a mail
                for the person to confirm: the event shows as it was. Said
                until the event is cancelled itself. */}
            {event.held_change && !deriveEventLook(event).cancelled && (
              <div
                data-testid="event-held-change"
                className="flex flex-col gap-1.5 rounded-md bg-amber-500/10 p-2 text-xs"
              >
                <p className="font-medium text-amber-700 dark:text-amber-300">
                  {event.organizer?.cn || event.organizer?.email || "The organizer"}{" "}
                  {event.held_change === "change" ? "changed" : "cancelled"} this by mail.
                </p>
                <p className="text-muted-foreground">
                  {event.held_change === "change"
                    ? "The change is not applied yet; this is the event as it was."
                    : "The cancellation is not applied yet, and the event does not remind."}
                </p>
                <Button
                  variant="outline"
                  size="sm"
                  className="h-7 w-fit"
                  onClick={() => {
                    setSelected(null);
                    openInvitations(true);
                  }}
                >
                  Invitations
                </Button>
              </div>
            )}

            {repeats && (
              <div className="flex items-start gap-1.5 text-xs text-muted-foreground">
                <Repeat className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                <span>{repeats}</span>
              </div>
            )}

            {meeting && (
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

            {event.location && (
              <div className="flex items-start gap-1.5 text-xs text-muted-foreground">
                <MapPin className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                <LinkedText text={event.location} className="min-w-0 break-words" />
              </div>
            )}

            {calendar && (
              <div className="text-xs text-muted-foreground">{calendar.display_name}</div>
            )}

            {event.organizer && !organizerIsSelf && (
              <div className="flex items-start gap-1.5 text-xs text-muted-foreground">
                <User className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                <span className="min-w-0 break-words">
                  Organized by {event.organizer.cn || event.organizer.email}
                </span>
              </div>
            )}

            {event.attendees.length > 0 && (
              <div className="flex items-start gap-1.5 text-xs">
                <Users className="mt-0.5 h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                <div className="flex min-w-0 flex-col gap-1">
                  {event.attendees.map((a) => {
                    const answer = ANSWER[a.partstat];
                    return (
                      <div key={a.email} className="flex min-w-0 items-center gap-1.5">
                        <Avatar size="sm">
                          <AvatarFallback>{getInitials(a.cn || a.email)}</AvatarFallback>
                        </Avatar>
                        <span className="min-w-0 truncate text-muted-foreground" title={a.email}>
                          {a.cn || a.email}
                        </span>
                        {answer && (
                          <span className={`flex shrink-0 items-center gap-0.5 ${answer.className}`}>
                            <answer.icon className="h-3 w-3" aria-hidden />
                            {answer.label}
                          </span>
                        )}
                      </div>
                    );
                  })}
                </div>
              </div>
            )}

            {event.description && (
              <div
                data-testid="event-description"
                className="whitespace-pre-wrap break-words border-t pt-2 text-xs"
              >
                <LinkedText text={event.description} />
              </div>
            )}

            {event.partstat !== null && (
              <div className="border-t pt-2">
                <RsvpControl event={event} onLayerChange={setRsvpLayer} />
              </div>
            )}

            <div className="flex items-center justify-between border-t pt-2">
              <div className="flex gap-1">
                {!event.read_only && (
                  <Button variant="ghost" size="sm" onClick={() => setEditorOpen(true)}>
                    <Pencil className="mr-1 h-3.5 w-3.5" />
                    Edit
                  </Button>
                )}
                {!event.read_only && (
                  <Button variant="ghost" size="sm" className="text-destructive" onClick={requestDelete}>
                    <Trash2 className="mr-1 h-3.5 w-3.5" />
                    Delete
                  </Button>
                )}
              </div>
              {event.source_message_id && (
                <Button
                  variant="link"
                  size="sm"
                  className="h-auto p-0 text-xs"
                  onClick={() => {
                    requestSelectMail(event.source_message_id);
                    setSelected(null);
                    router.push("/");
                  }}
                >
                  Open invitation email
                </Button>
              )}
            </div>
          </>
        )}
      </div>

      {event && (
        <EventEditor
          open={editorOpen}
          onOpenChange={setEditorOpen}
          mode="edit"
          event={event}
          onDeleted={() => setSelected(null)}
        />
      )}

      <EventChangeDialog
        open={confirmDelete}
        onOpenChange={setConfirmDelete}
        action="delete"
        eventName={event?.summary || undefined}
        occurrenceDay={
          event && isRecurring
            ? format(event.all_day ? allDayInstant(event.dtstart) : new Date(event.dtstart), "EEE d MMM")
            : undefined
        }
        mail={deleteMail}
        from={calendarIdentityEmail}
        isConfirming={deleteEvent.isPending}
        onConfirm={doDelete}
      />
    </>
  );
}
