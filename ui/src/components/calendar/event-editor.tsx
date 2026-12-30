"use client";

/**
 * The full event form, in a Sheet (right on desktop, bottom/full on mobile
 * -- the Sheet primitive already switches side by breakpoint the way the
 * rest of the app uses it).
 */

import { useEffect, useRef, useState } from "react";
import { useAtom } from "jotai";
import { Loader2, Trash2, X } from "lucide-react";
import { useKeptForm } from "@/components/common/kept-form";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Sheet,
  SheetContent,
  SheetFooter,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { DateTimeField } from "@/components/ui/date-time-field";
import { EventChangeDialog } from "@/components/calendar/event-change-dialog";
import { RecurrenceField } from "@/components/calendar/recurrence-field";
import { allDayInstant, isEventOrganizedBySelf } from "@/components/calendar/layout";
import { useCalendars } from "@/hooks/use-calendars";
import { useDefaultCalendarId, useDefaultEventDurationMinutes } from "@/hooks/use-calendar-settings";
import { useCreateEvent, useDeleteEvent, useUpdateEvent } from "@/hooks/use-events";
import { useIdentities } from "@/hooks/use-identities";
import { useToast } from "@/hooks/use-toast";
import { parseAddressList } from "@/lib/format";
import {
  allDayOffset,
  allDayParts,
  clockTime,
  nextReminderOffset,
  offsetLabel,
  presetOffsets,
  reminderLabel,
} from "@/lib/event-reminders";
import { addDaysIso, format, toLocalDateValue, toLocalWallClock, wholeDayIso } from "@/lib/dates";
import { calendarLabel } from "@/lib/calendar-names";
import { attendeesField, deleteToast, mailedPhrase, planSaveMail } from "@/lib/event-mail";
import { lastCreatedCalendarIdAtom } from "@/lib/atoms";
import type { EventInstance, EventReminder, EventTransparency, RecurrenceScope } from "@/types/api";

/** One reminder of the form: a preset, or Custom -- minutes before or
 * after the start of a timed event, days before and a time of day for an
 * all-day one, whose offsets count from midnight of its first day. An
 * absolute reminder from another client is shown as its instant and kept
 * as it is until removed. */
function ReminderRow({
  reminder, allDay, disabled, onChange, onRemove,
}: {
  reminder: EventReminder;
  allDay: boolean;
  disabled: boolean;
  onChange: (offset: number) => void;
  onRemove: () => void;
}) {
  const [customChosen, setCustomChosen] = useState(false);
  const remove = (
    <Button type="button" variant="ghost" size="icon-xs" aria-label="Remove reminder" disabled={disabled} onClick={onRemove}>
      <X className="h-3.5 w-3.5" />
    </Button>
  );
  if (reminder.offset_minutes === null) {
    return (
      <div className="flex items-center gap-1.5">
        <div className="flex-1 rounded-md border px-3 py-2 text-sm text-muted-foreground">
          {reminderLabel(reminder, allDay)}
        </div>
        {remove}
      </div>
    );
  }
  const offset = reminder.offset_minutes;
  const presets = presetOffsets(allDay);
  const custom = customChosen || !presets.includes(offset);
  const parts = allDayParts(offset);
  return (
    <div className="flex flex-col gap-1">
      <div className="flex items-center gap-1.5">
        <Select
          value={custom ? "custom" : String(offset)}
          disabled={disabled}
          onValueChange={(v) => {
            if (!v) return;
            if (v === "custom") {
              setCustomChosen(true);
              return;
            }
            setCustomChosen(false);
            onChange(Number(v));
          }}
        >
          <SelectTrigger className="flex-1">
            <SelectValue>
              {(v: string) => (v === "custom" ? `Custom: ${offsetLabel(offset, allDay)}` : offsetLabel(Number(v), allDay))}
            </SelectValue>
          </SelectTrigger>
          <SelectContent>
            {presets.map((o) => (
              <SelectItem key={o} value={String(o)}>
                {offsetLabel(o, allDay)}
              </SelectItem>
            ))}
            <SelectItem value="custom">Custom</SelectItem>
          </SelectContent>
        </Select>
        {remove}
      </div>
      {custom &&
        (allDay ? (
          <div className="flex items-center gap-1.5 text-sm">
            <Input
              type="number"
              min={0}
              className="w-20"
              aria-label="Days before"
              value={Math.max(0, parts.daysBefore)}
              disabled={disabled}
              onChange={(e) => onChange(allDayOffset(Math.max(0, Number(e.target.value)), parts.minuteOfDay))}
            />
            <span className="text-muted-foreground">days before, at</span>
            <Input
              type="time"
              className="w-28"
              aria-label="Time of day"
              value={clockTime(parts.minuteOfDay)}
              disabled={disabled}
              onChange={(e) => {
                const [h, m] = e.target.value.split(":").map(Number);
                if (Number.isFinite(h) && Number.isFinite(m)) onChange(allDayOffset(Math.max(0, parts.daysBefore), h * 60 + m));
              }}
            />
          </div>
        ) : (
          <div className="flex items-center gap-1.5 text-sm">
            <Input
              type="number"
              min={0}
              className="w-20"
              aria-label="Minutes"
              value={Math.abs(offset)}
              disabled={disabled}
              onChange={(e) => {
                const minutes = Math.max(0, Number(e.target.value));
                onChange(offset > 0 ? minutes : -minutes);
              }}
            />
            <span className="text-muted-foreground">minutes</span>
            <select
              aria-label="Before or after the start"
              className="h-8 rounded-lg border border-input bg-transparent px-2 text-sm"
              value={offset > 0 ? "after" : "before"}
              disabled={disabled}
              onChange={(e) => onChange(e.target.value === "after" ? Math.abs(offset) : -Math.abs(offset))}
            >
              <option value="before">before</option>
              <option value="after">after the start</option>
            </select>
          </div>
        ))}
    </div>
  );
}

/** A range dragged out on the grid, in preference to the rounded default
 * below -- a deliberate act with an obvious intent, silently discarding it
 * teaches the user the gesture does not work. */
interface DraggedRange {
  start: Date;
  end: Date;
}

function defaultRange(
  durationMinutes: number, defaultDate?: Date, dragRange?: DraggedRange,
): { start: string; end: string } {
  if (dragRange) {
    return { start: dragRange.start.toISOString(), end: dragRange.end.toISOString() };
  }
  const now = new Date();
  const base = defaultDate ? new Date(defaultDate) : now;
  // The next full hour from *now*, on the anchor day -- not hour 0 of
  // that day, which is what defaultDate carries when it's a day picked
  // with no specific time (the month/week toolbar's "New event") and
  // used to produce 01:00 for any anchor day starting at local midnight.
  base.setHours(now.getHours() + 1, 0, 0, 0);
  const end = new Date(base.getTime() + durationMinutes * 60_000);
  return { start: base.toISOString(), end: end.toISOString() };
}

/** The range as the form displays it -- for an all-day event this is the
 * *inclusive* last day (what someone picking an end date on a calendar
 * expects), one day short of the exclusive dtend RFC 5545 and the API
 * both store. buildCommonPayload() below does the inverse conversion. */
function toDisplayRange(
  event: EventInstance | undefined, durationMinutes: number, defaultDate?: Date, dragRange?: DraggedRange,
) {
  if (!event) return defaultRange(durationMinutes, defaultDate, dragRange);
  return { start: event.dtstart, end: event.all_day ? addDaysIso(event.dtend, -1) : event.dtend };
}

interface EventEditorProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  mode: "create" | "edit";
  event?: EventInstance;
  defaultDate?: Date;
  /** The exact range a create-by-drag dragged out, preferred over
   * defaultDate's rounded default when present. Absent for the toolbar's
   * "New event", which has no dragged range to honour. */
  dragRange?: DraggedRange;
  onDeleted?: () => void;
  /** Opens this form for an event that was left unsaved; given to the one
   * place on a page that says so. */
  onContinue?: () => void;
}

export function EventEditor({
  open,
  onOpenChange,
  mode,
  event,
  defaultDate,
  dragRange,
  onDeleted,
  onContinue,
}: EventEditorProps) {
  const { data: calendars } = useCalendars();
  const { data: identities } = useIdentities();
  const createEvent = useCreateEvent();
  const updateEvent = useUpdateEvent();
  const deleteEvent = useDeleteEvent();
  const { push: pushToast } = useToast();
  const durationMinutes = useDefaultEventDurationMinutes();
  const defaultCalendarSetting = useDefaultCalendarId();
  const [lastCreatedCalendarId, setLastCreatedCalendarId] = useAtom(lastCreatedCalendarIdAtom);

  // Offering a disabled calendar here would let an event land somewhere
  // that just vanished from the sidebar the manage dialog hid it from.
  // An event already saved to one (disabled after the fact) is exempted
  // below, so editing it doesn't silently move it to another calendar.
  // An event stays with the calendar account it is on: the server refuses a
  // move to another one's calendar.
  const eventAccountId = calendars?.find((c) => c.id === event?.calendar_id)?.dav_account_id;
  const writableCalendars = (calendars ?? []).filter(
    (c) => !c.read_only && (c.is_enabled || c.id === event?.calendar_id)
      && (eventAccountId === undefined || c.dav_account_id === eventAccountId),
  );

  // Only honoured while it still names a calendar this editor actually
  // offers -- one picked and later disabled or made read-only falls
  // through to the ordinary first-writable fallback rather than handing
  // the Select a value with no matching item. Applies to both defaults
  // below for the same reason.
  const validDefaultCalendarSetting = writableCalendars.some(
    (c) => c.id === defaultCalendarSetting,
  )
    ? defaultCalendarSetting
    : undefined;
  const validLastCreatedCalendarId = writableCalendars.some(
    (c) => c.id === lastCreatedCalendarId,
  )
    ? lastCreatedCalendarId
    : undefined;

  const [summary, setSummary] = useState(event?.summary ?? "");
  const [allDay, setAllDay] = useState(event?.all_day ?? false);
  const [range, setRange] = useState(() => toDisplayRange(event, durationMinutes, defaultDate, dragRange));
  const [calendarId, setCalendarId] = useState(
    event?.calendar_id ?? validLastCreatedCalendarId ??
      validDefaultCalendarSetting ?? writableCalendars[0]?.id ?? "",
  );
  const [location, setLocation] = useState(event?.location ?? "");
  const [description, setDescription] = useState(event?.description ?? "");
  const [rrule, setRrule] = useState(event?.rrule ?? "");
  const [attendees, setAttendees] = useState(
    (event?.attendees ?? []).map((a) => a.email).join(", "),
  );
  const [transparency, setTransparency] = useState<EventTransparency>(
    event?.transparency ?? "opaque",
  );
  const [reminders, setReminders] = useState<EventReminder[]>(event?.reminders ?? []);
  // Only a *create* form pre-fills from the calendar's own resolved
  // default, and only until the person has touched the list themselves --
  // an edit always starts "touched" so opening one never overwrites
  // whatever it already has with today's default. Not state: touching it
  // must never itself trigger the effect it is guarding.
  const remindersTouched = useRef(mode === "edit");
  const [changeDialog, setChangeDialog] = useState<"save" | "delete" | null>(null);
  const [confirmDiscard, setConfirmDiscard] = useState(false);
  // Whether each date field currently holds text DateTimeField could parse
  // -- distinct from rangeInvalid below, which is about a *parsed* range
  // being backwards. Invalid text must disable Save rather than silently
  // falling back to whatever range.start/end last held, which is exactly
  // the silent-revert the field itself refuses to do.
  const [startValid, setStartValid] = useState(true);
  const [endValid, setEndValid] = useState(true);

  // What counts as "unsaved work" for the close-confirmation below --
  // deliberately not calendarId, the same way the composer's own isDirty
  // skips which account a message sends from: a selection the system can
  // fill in on its own (the race-catchup effect two below this one) is
  // not a thing the person typed.
  const initialSnapshot = useRef({
    summary: event?.summary ?? "",
    allDay: event?.all_day ?? false,
    range: toDisplayRange(event, durationMinutes, defaultDate, dragRange),
    location: event?.location ?? "",
    description: event?.description ?? "",
    rrule: event?.rrule ?? "",
    attendees: (event?.attendees ?? []).map((a) => a.email).join(", "),
    transparency: event?.transparency ?? "opaque",
    reminders: JSON.stringify(event?.reminders ?? []),
  });

  useEffect(() => {
    if (!open) return;
    const nextSummary = event?.summary ?? "";
    const nextAllDay = event?.all_day ?? false;
    const nextRange = toDisplayRange(event, durationMinutes, defaultDate, dragRange);
    const nextLocation = event?.location ?? "";
    const nextDescription = event?.description ?? "";
    const nextRrule = event?.rrule ?? "";
    const nextAttendees = (event?.attendees ?? []).map((a) => a.email).join(", ");
    const nextTransparency = event?.transparency ?? "opaque";
    const nextReminders = event?.reminders ?? [];

    setSummary(nextSummary);
    setAllDay(nextAllDay);
    setRange(nextRange);
    setCalendarId(
      event?.calendar_id ?? validLastCreatedCalendarId ??
        validDefaultCalendarSetting ?? writableCalendars[0]?.id ?? "",
    );
    setLocation(nextLocation);
    setDescription(nextDescription);
    setRrule(nextRrule);
    setAttendees(nextAttendees);
    setStartValid(true);
    setEndValid(true);
    setTransparency(nextTransparency);
    setReminders(nextReminders);
    remindersTouched.current = mode === "edit";

    initialSnapshot.current = {
      summary: nextSummary, allDay: nextAllDay, range: nextRange,
      location: nextLocation, description: nextDescription, rrule: nextRrule,
      attendees: nextAttendees, transparency: nextTransparency,
      reminders: JSON.stringify(nextReminders),
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, event?.object_id, event?.recurrence_id]);

  const isDirty =
    summary !== initialSnapshot.current.summary ||
    allDay !== initialSnapshot.current.allDay ||
    range.start !== initialSnapshot.current.range.start ||
    range.end !== initialSnapshot.current.range.end ||
    location !== initialSnapshot.current.location ||
    description !== initialSnapshot.current.description ||
    rrule !== initialSnapshot.current.rrule ||
    attendees !== initialSnapshot.current.attendees ||
    transparency !== initialSnapshot.current.transparency ||
    JSON.stringify(reminders) !== initialSnapshot.current.reminders;

  const kept = useKeptForm({
    form: `event:${event ? `${event.object_id}:${event.recurrence_id ?? ""}` : "new"}`,
    noun: "event",
    open,
    isDirty,
    title: summary,
    values: { summary, allDay, range, calendarId, location, description, rrule, attendees, transparency, reminders },
    onTake: (was) => {
      setSummary(was.summary);
      setAllDay(was.allDay);
      setRange(was.range);
      if (writableCalendars.some((c) => c.id === was.calendarId)) setCalendarId(was.calendarId);
      setLocation(was.location);
      setDescription(was.description);
      setRrule(was.rrule);
      setAttendees(was.attendees);
      setTransparency(was.transparency);
      setReminders(was.reminders);
      remindersTouched.current = true;
    },
    onOpen: onContinue,
  });

  // Computed fresh from the current range on every render, not inside
  // either date field's own onChange -- a value derived one field's
  // updater at a time is exactly the race that let an inverted range
  // through the one time it slipped past this: the *other* field's edit
  // from the same render is not visible there yet. DTEND is exclusive
  // (RFC 5545), so same-day is a valid single-day all-day event but an
  // equal timed range is a zero-length one, forbidden the same as an
  // inverted one -- the server's own check (ical.py's build_new_event)
  // draws the line in the same place.
  const rangeInvalid = allDay
    ? new Date(range.end).getTime() < new Date(range.start).getTime()
    : new Date(range.end).getTime() <= new Date(range.start).getTime();

  // The calendar list, and the default-calendar setting, each come from
  // their own query that can resolve after this opens (and independently
  // of each other), and neither the initialiser above nor the reset keyed
  // on `open` runs again when either does -- so an editor opened first
  // kept an empty calendar, a permanently disabled Save, and nothing said
  // about why.
  useEffect(() => {
    if (!open) return;
    setCalendarId(
      (current) =>
        current || event?.calendar_id ||
        validLastCreatedCalendarId || validDefaultCalendarSetting || writableCalendars[0]?.id || "",
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, calendars, defaultCalendarSetting, lastCreatedCalendarId]);

  const calendar = calendars?.find((c) => c.id === calendarId);
  const readOnly = calendar?.read_only ?? false;
  const isRecurring = mode === "edit" && (event?.is_recurring ?? false);

  // Pre-fills a *create* form's reminders from the chosen calendar's own
  // resolved default -- seeded from the calendars query the same as
  // calendarId's own catch-up effect above, and re-resolved whenever the
  // calendar or All day changes, but only while the person has not touched
  // the list themselves. The default counts minutes before the start, which
  // for an all-day event rings the evening before, so an all-day event
  // starts with none. Never applied server-side at save time: that would
  // put alarms on events the MCP tools or invitation intake create too.
  useEffect(() => {
    if (!open || mode !== "create" || remindersTouched.current) return;
    const minutes = calendar?.resolved_default_reminder_minutes;
    const prefilled =
      !allDay && typeof minutes === "number" ? [{ offset_minutes: -minutes, at: null }] : [];
    setReminders(prefilled);
    // Filled in by the calendar, not by the person: closing a form that
    // holds nothing else is not leaving work behind.
    initialSnapshot.current.reminders = JSON.stringify(prefilled);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, mode, calendarId, calendars, allDay]);

  const guestList = parseAddressList(attendees);
  const initialGuests = parseAddressList(initialSnapshot.current.attendees);
  // Organising an event is the ORGANIZER address matching the identity the
  // event's own calendar is linked to -- not the calendar currently picked
  // in the form, which the user may have just changed. An event without an
  // organizer is the person's own; guests added to it make the calendar's
  // identity the organizer, so they need one.
  const eventCalendar = calendars?.find((c) => c.id === event?.calendar_id);
  const eventIdentityEmail = identities?.find((i) => i.id === eventCalendar?.identity_id)?.address;
  const calendarIdentityAddress = identities?.find((i) => i.id === calendar?.identity_id)?.address;
  const organizes =
    mode === "create" || (event !== undefined && isEventOrganizedBySelf(event.organizer, eventIdentityEmail));
  // Who invitations would go out from: the event's own calendar's address
  // on an edit, the chosen calendar's on a create.
  const senderAddress = mode === "create" ? calendarIdentityAddress : eventIdentityEmail;
  const guestsEditable = organizes && senderAddress !== undefined;
  const guestsNote = !organizes
    ? `Only the organizer${event?.organizer ? `, ${event.organizer.cn || event.organizer.email},` : ""} can change the guest list.`
    : senderAddress === undefined
      ? "This calendar has no address to send invitations from."
      : `Invitations go out from ${senderAddress}.`;

  // What guests see of the event -- a change of anything else (reminders,
  // Busy/Free, which calendar holds it) is the person's own side and mails
  // nobody, so it asks nothing about mail. The server makes the same
  // judgement and its answer's `mailed` is what the toast reports.
  const snap = initialSnapshot.current;
  const changedForGuests =
    summary !== snap.summary || allDay !== snap.allDay ||
    range.start !== snap.range.start || range.end !== snap.range.end ||
    location !== snap.location || description !== snap.description || rrule !== snap.rrule;
  const saveMail =
    planSaveMail({
      organizes,
      before: mode === "create" ? [] : initialGuests,
      after: guestList,
      changedForGuests: mode === "create" || changedForGuests,
    }) ?? undefined;
  const guestListChanged = attendeesField(initialGuests, guestList) !== undefined;
  // The whole series without a choice: a new repeat rule, or a changed
  // guest list, which is one list for every occurrence.
  const wholeSeriesNote = !isRecurring
    ? undefined
    : guestListChanged
      ? "A change of guests applies to every event of the series."
      : rrule !== snap.rrule
        ? "A new repeat rule applies to the whole series."
        : undefined;
  const occurrenceDay =
    isRecurring && !wholeSeriesNote && event
      ? format(event.all_day ? allDayInstant(event.dtstart) : new Date(event.dtstart), "EEE d MMM")
      : undefined;
  // A delete cancels for every guest of an event the person organizes.
  const storedGuests = (event?.attendees ?? []).map((a) => a.email);
  const deleteMail =
    mode === "edit" && organizes && storedGuests.length > 0
      ? { invite: [], cancel: [], update: storedGuests }
      : undefined;
  const deleteOccurrenceDay =
    isRecurring && event
      ? format(event.all_day ? allDayInstant(event.dtstart) : new Date(event.dtstart), "EEE d MMM")
      : undefined;

  const handleAllDayChange = (checked: boolean) => {
    setAllDay(checked);
    setRange((r) => {
      if (!checked) return defaultRange(durationMinutes, new Date(r.start));
      // A fresh one-day event: both fields start on the same day the
      // timed range was showing, in the browser's own local time -- not
      // the UTC day the same instant could carry near midnight.
      const day = wholeDayIso(toLocalDateValue(r.start));
      return { start: day, end: day };
    });
  };

  // dtend is exclusive (RFC 5545) -- range.end above is the *inclusive*
  // last day the all-day fields display, so it is converted back here,
  // the one place this request is actually built. rrule is always sent
  // as its full current value (never omitted): "" is what removes an
  // existing RRULE, distinct from the field being left out entirely,
  // which ical.py's _apply_field_overrides reads as "unchanged".
  //
  // `tz` changes what dtstart/dtend mean: with a zone alongside them they
  // are the wall clock that zone resolves, not an instant (see
  // toLocalWallClock). Without one they stay the instant they already are.
  const buildCommonPayload = (tz?: string) => {
    const end = allDay ? addDaysIso(range.end, 1) : range.end;
    return {
      calendar_id: calendarId,
      summary,
      dtstart: tz ? toLocalWallClock(range.start) : range.start,
      dtend: tz ? toLocalWallClock(end) : end,
      all_day: allDay,
      location: location || undefined,
      description: description || undefined,
      rrule,
      reminders,
      transparency,
    };
  };

  // `notify` is true only when the person chose to mail: a save that asked
  // nothing sends false, so a change judged here as mailing nobody cannot
  // mail anyone after all.
  const doSave = (scope: RecurrenceScope | undefined, notify: boolean) => {
    setChangeDialog(null);
    if (mode === "create") {
      // The API refuses tz on an all-day event (it has no time of day to
      // bind) and on any edit (dtstart/dtend already carry the instant
      // there) -- only a timed create ever sends it.
      const tz = allDay ? undefined : Intl.DateTimeFormat().resolvedOptions().timeZone;
      createEvent.mutate(
        {
          ...buildCommonPayload(tz),
          tz,
          attendees: guestList.map((email) => ({ email })),
          notify,
        },
        {
          onSuccess: (created) => {
            const mailed = mailedPhrase(created.mailed);
            pushToast(mailed ? `Event created. ${mailed}.` : "Event created", "success");
            setLastCreatedCalendarId(calendarId);
            kept.done();
            onOpenChange(false);
          },
          onError: (err) => pushToast(`Could not create event: ${err.message}`, "error", 0),
        },
      );
      return;
    }
    if (!event) return;
    updateEvent.mutate(
      {
        objectId: event.object_id,
        recurrenceId: event.recurrence_id,
        // recurrence_id is only meaningful (and only accepted by the API)
        // alongside scope="this" -- every occurrence, recurring or not,
        // carries a recurrence_id once expanded for display, so gating
        // this on scope rather than on event.recurrence_id being set is
        // what keeps a non-recurring event's edit from being misread as
        // one occurrence of a series with no scope given.
        data: {
          ...buildCommonPayload(),
          scope,
          recurrence_id: scope === "this" ? (event.recurrence_id ?? undefined) : undefined,
          attendees: attendeesField(initialGuests, guestList),
          notify,
        },
      },
      {
        onSuccess: (updated) => {
          const mailed = mailedPhrase(updated.mailed);
          pushToast(mailed ? `Event updated. ${mailed}.` : "Event updated", "success");
          kept.done();
          onOpenChange(false);
        },
        onError: (err) => pushToast(`Could not update event: ${err.message}`, "error", 0),
      },
    );
  };

  const handleSave = () => {
    if (occurrenceDay !== undefined || wholeSeriesNote !== undefined || saveMail !== undefined) {
      setChangeDialog("save");
      return;
    }
    doSave(isRecurring ? "all" : undefined, false);
  };

  const doDelete = (scope: RecurrenceScope | undefined, notify: boolean) => {
    setChangeDialog(null);
    if (!event) return;
    deleteEvent.mutate(
      {
        objectId: event.object_id,
        data: { scope, recurrence_id: event.recurrence_id ?? undefined, notify },
      },
      {
        onSuccess: (answer) => {
          pushToast(deleteToast(answer, !!deleteMail && !notify), "success");
          kept.done();
          onOpenChange(false);
          onDeleted?.();
        },
        onError: (err) => pushToast(`Could not delete event: ${err.message}`, "error", 0),
      },
    );
  };

  // Every path that closes the editor without saving -- Escape, an
  // outside click, the Sheet's own close button, and the explicit Cancel
  // button below, which otherwise called onOpenChange(false) directly
  // and so bypassed this entirely -- routes through here, the same gap
  // the compose dialog closed: any one of them silently discarded a
  // typed-in event with no warning at all.
  const requestClose = () => {
    if (isDirty) {
      setConfirmDiscard(true);
      return;
    }
    onOpenChange(false);
  };

  const canSave =
    !readOnly && !!summary && !!calendarId && !rangeInvalid && startValid && endValid &&
    !createEvent.isPending && !updateEvent.isPending;
  const saveRef = useRef(() => {});
  saveRef.current = () => {
    if (canSave) handleSave();
  };

  return (
    <>
      <Sheet
        open={open}
        onOpenChange={(next, eventDetails) => {
          if (!next) {
            eventDetails.cancel();
            requestClose();
            return;
          }
          onOpenChange(next);
        }}
      >
        <SheetContent
          side="right"
          className="w-full sm:max-w-md"
          onKeyDown={(e) => {
            if (e.key !== "Enter" || !(e.ctrlKey || e.metaKey)) return;
            e.preventDefault();
            // A date still being typed counts once its field is left.
            (document.activeElement as HTMLElement | null)?.blur();
            setTimeout(() => saveRef.current());
          }}
        >
          <SheetHeader>
            <SheetTitle>{mode === "create" ? "New event" : "Edit event"}</SheetTitle>
          </SheetHeader>

          <div className="flex flex-col gap-3 overflow-y-auto px-4 pb-4">
            {kept.offer}
            {readOnly && (
              <p className="rounded-md border bg-muted/30 p-2 text-xs text-muted-foreground">
                This calendar is read-only. Changes cannot be saved.
              </p>
            )}
            <div className="grid gap-1.5">
              <Label htmlFor="event-title">Title</Label>
              <Input
                id="event-title"
                value={summary}
                onChange={(e) => setSummary(e.target.value)}
                disabled={readOnly}
                autoFocus
              />
            </div>

            <div className="flex items-center justify-between">
              <Label htmlFor="event-allday">All day</Label>
              <Switch id="event-allday" checked={allDay} onCheckedChange={handleAllDayChange} disabled={readOnly} />
            </div>

            <div className="grid gap-2 sm:grid-cols-2">
              <div className="grid gap-1.5">
                <Label htmlFor="event-start">Starts</Label>
                <DateTimeField
                  id="event-start"
                  mode={allDay ? "date" : "datetime"}
                  value={range.start}
                  tz={event?.tz ?? null}
                  disabled={readOnly}
                  onValidityChange={(valid) => setStartValid(valid)}
                  onChange={(start) => setRange((r) => ({ ...r, start }))}
                />
              </div>
              <div className="grid gap-1.5">
                <Label htmlFor="event-end">Ends</Label>
                <DateTimeField
                  id="event-end"
                  mode={allDay ? "date" : "datetime"}
                  value={range.end}
                  tz={event?.tz ?? null}
                  disabled={readOnly}
                  onValidityChange={(valid) => setEndValid(valid)}
                  onChange={(end) => setRange((r) => ({ ...r, end }))}
                />
              </div>
            </div>
            {rangeInvalid && (
              <p className="text-xs text-destructive">
                {allDay ? "Ends must not be before Starts." : "Ends must be after Starts."}
              </p>
            )}

            <div className="grid gap-1.5">
              <Label>Calendar</Label>
              <Select value={calendarId} onValueChange={(v) => v && setCalendarId(v)}>
                <SelectTrigger>
                  {/* The underlying control only resolves a label itself when
                      given an item list, which nothing here passes -- without
                      this it renders the calendar's raw id. */}
                  <SelectValue placeholder="Choose a calendar">
                    {(v: string) => {
                      const chosen = calendars?.find((c) => c.id === v);
                      return chosen ? calendarLabel(chosen, calendars ?? []) : "Choose a calendar";
                    }}
                  </SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {writableCalendars.map((c) => (
                    <SelectItem key={c.id} value={c.id}>
                      {calendarLabel(c, writableCalendars)}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>

            <div className="grid gap-1.5">
              <Label htmlFor="event-location">Location</Label>
              <Input
                id="event-location"
                value={location}
                onChange={(e) => setLocation(e.target.value)}
                disabled={readOnly}
              />
            </div>

            <div className="grid gap-1.5">
              <Label htmlFor="event-description">Description</Label>
              <Textarea
                id="event-description"
                value={description}
                onChange={(e) => setDescription(e.target.value)}
                rows={4}
                disabled={readOnly}
              />
            </div>

            <RecurrenceField
              value={rrule}
              onChange={setRrule}
              start={allDay ? allDayInstant(range.start) : new Date(range.start)}
              allDay={allDay}
              disabled={readOnly}
            />

            <div className="flex items-center justify-between">
              <Label htmlFor="event-busy">Show as busy</Label>
              <Switch
                id="event-busy"
                checked={transparency === "opaque"}
                onCheckedChange={(checked) => setTransparency(checked ? "opaque" : "transparent")}
                disabled={readOnly}
              />
            </div>

            <div className="grid gap-1.5">
              <Label>Reminders</Label>
              {reminders.map((reminder, index) => (
                <ReminderRow
                  key={index}
                  reminder={reminder}
                  allDay={allDay}
                  disabled={readOnly}
                  onChange={(offset) => {
                    remindersTouched.current = true;
                    setReminders((rs) =>
                      rs.map((r, i) => (i === index ? { offset_minutes: offset, at: null } : r)),
                    );
                  }}
                  onRemove={() => {
                    remindersTouched.current = true;
                    setReminders((rs) => rs.filter((_, i) => i !== index));
                  }}
                />
              ))}
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="w-fit"
                disabled={readOnly}
                onClick={() => {
                  remindersTouched.current = true;
                  setReminders((rs) => [
                    ...rs,
                    { offset_minutes: nextReminderOffset(rs, allDay), at: null },
                  ]);
                }}
              >
                Add reminder
              </Button>
            </div>

            <div className="grid gap-1.5">
              <Label htmlFor="event-attendees">Guests</Label>
              <Input
                id="event-attendees"
                value={attendees}
                onChange={(e) => setAttendees(e.target.value)}
                placeholder="name@example.com, another@example.com"
                disabled={readOnly || !guestsEditable}
              />
              <p className="text-xs text-muted-foreground">{guestsNote}</p>
            </div>
          </div>

          <SheetFooter className="flex-row items-center justify-between">
            {mode === "edit" ? (
              <Button
                variant="ghost"
                className="text-destructive"
                disabled={readOnly || deleteEvent.isPending}
                onClick={() => setChangeDialog("delete")}
              >
                <Trash2 className="mr-1 h-4 w-4" />
                Delete
              </Button>
            ) : (
              <span />
            )}
            <div className="flex gap-2">
              <Button variant="outline" onClick={requestClose}>
                Cancel
              </Button>
              <Button disabled={!canSave} title="Save (Ctrl+Enter)" onClick={handleSave}>
                {(createEvent.isPending || updateEvent.isPending) && (
                  <Loader2 className="mr-1 h-4 w-4 animate-spin" />
                )}
                Save
              </Button>
            </div>
          </SheetFooter>
        </SheetContent>
      </Sheet>

      <EventChangeDialog
        open={changeDialog === "save"}
        onOpenChange={(o) => !o && setChangeDialog(null)}
        action="save"
        occurrenceDay={occurrenceDay}
        wholeSeriesNote={wholeSeriesNote}
        mail={saveMail}
        from={senderAddress}
        isConfirming={createEvent.isPending || updateEvent.isPending}
        onConfirm={doSave}
      />

      <EventChangeDialog
        open={changeDialog === "delete"}
        onOpenChange={(o) => !o && setChangeDialog(null)}
        action="delete"
        occurrenceDay={deleteOccurrenceDay}
        mail={deleteMail}
        from={eventIdentityEmail}
        isConfirming={deleteEvent.isPending}
        onConfirm={doDelete}
      />

      <ConfirmDialog
        open={confirmDiscard}
        onOpenChange={setConfirmDiscard}
        title="Discard this event?"
        description="You have unsaved changes. They will be lost."
        confirmLabel="Discard"
        onConfirm={() => {
          setConfirmDiscard(false);
          kept.done();
          onOpenChange(false);
        }}
      />
    </>
  );
}
