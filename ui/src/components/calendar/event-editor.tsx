"use client";

/**
 * The full event form, in a Sheet (right on desktop, bottom/full on mobile
 * -- the Sheet primitive already switches side by breakpoint the way the
 * rest of the app uses it).
 */

import { useEffect, useRef, useState } from "react";
import { useAtom } from "jotai";
import { Loader2, Trash2, X } from "lucide-react";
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
import { RecurrenceScopeDialog } from "@/components/calendar/recurrence-scope-dialog";
import { RecurrenceField } from "@/components/calendar/recurrence-field";
import { allDayInstant, eventDeletionNotice, isEventOrganizedBySelf } from "@/components/calendar/layout";
import { useCalendars } from "@/hooks/use-calendars";
import { useDefaultCalendarId, useDefaultEventDurationMinutes } from "@/hooks/use-calendar-settings";
import { useCreateEvent, useDeleteEvent, useUpdateEvent } from "@/hooks/use-events";
import { useIdentities } from "@/hooks/use-identities";
import { useToast } from "@/hooks/use-toast";
import { formatFullDate, parseAddressList } from "@/lib/format";
import { addDaysIso, toLocalDateValue, toLocalWallClock, wholeDayIso } from "@/lib/dates";
import { lastCreatedCalendarIdAtom } from "@/lib/atoms";
import type { EventInstance, EventReminder, EventTransparency, RecurrenceScope } from "@/types/api";

const REMINDER_PRESETS_MINUTES = [0, 5, 10, 15, 30, 60, 120, 1440, 2880, 10080];

function reminderPresetLabel(minutes: number): string {
  if (minutes === 0) return "At time of event";
  if (minutes < 60) return `${minutes} minutes before`;
  if (minutes < 1440) return `${minutes / 60} hour${minutes === 60 ? "" : "s"} before`;
  if (minutes < 10080) return `${minutes / 1440} day${minutes === 1440 ? "" : "s"} before`;
  return `${minutes / 10080} week${minutes === 10080 ? "" : "s"} before`;
}

/** The Select's own item value for a reminder's minutes-before -- "custom"
 * for anything not one of the fixed presets, the same one-more-item-than-
 * the-map pattern the recurrence Select above already uses. */
function reminderSelectValue(minutesBefore: number): string {
  return REMINDER_PRESETS_MINUTES.includes(minutesBefore) ? String(minutesBefore) : "custom";
}

/** The minutes-before a freshly added reminder starts at: 15 (the
 * longstanding default for the first one), or the first preset not
 * already used by a relative reminder on this event once 15 itself is
 * taken -- so "Add reminder", pressed right after the calendar's own
 * default pre-filled one, doesn't add a second, identical one. Falls
 * back to the longest preset once every preset is already in use. */
function nextReminderPresetMinutes(existing: EventReminder[]): number {
  const used = new Set(
    existing.filter((r) => r.offset_minutes !== null).map((r) => -r.offset_minutes!),
  );
  if (!used.has(15)) return 15;
  return (
    REMINDER_PRESETS_MINUTES.find((m) => !used.has(m)) ??
    REMINDER_PRESETS_MINUTES[REMINDER_PRESETS_MINUTES.length - 1]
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
}

export function EventEditor({
  open,
  onOpenChange,
  mode,
  event,
  defaultDate,
  dragRange,
  onDeleted,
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
  const writableCalendars = (calendars ?? []).filter(
    (c) => !c.read_only && (c.is_enabled || c.id === event?.calendar_id),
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
  const [scopeDialog, setScopeDialog] = useState<"save" | "delete" | null>(null);
  const [confirmSimpleDelete, setConfirmSimpleDelete] = useState(false);
  const [confirmUpdateNotice, setConfirmUpdateNotice] = useState(false);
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
  // calendar changes, but only while the person has not touched the list
  // themselves. Never applied server-side at save time: that would put
  // alarms on events the MCP tools or invitation intake create too.
  useEffect(() => {
    if (!open || mode !== "create" || remindersTouched.current) return;
    const minutes = calendar?.resolved_default_reminder_minutes;
    const prefilled = typeof minutes === "number" ? [{ offset_minutes: -minutes, at: null }] : [];
    setReminders(prefilled);
    // Filled in by the calendar, not by the person: closing a form that
    // holds nothing else is not leaving work behind.
    initialSnapshot.current.reminders = JSON.stringify(prefilled);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, mode, calendarId, calendars]);

  const attendeeCount = parseAddressList(attendees).length;
  // Organising an event is the ORGANIZER address matching the identity the
  // event's own calendar is linked to -- not the calendar currently picked
  // in the form, which the user may have just changed. Saving or deleting
  // one mails every guest, so anything that does either says so first.
  const eventCalendar = calendars?.find((c) => c.id === event?.calendar_id);
  const eventIdentityEmail = identities?.find((i) => i.id === eventCalendar?.identity_id)?.address;
  const calendarIdentityAddress = identities?.find((i) => i.id === calendar?.identity_id)?.address;
  const isOrganizerWithGuests =
    mode === "edit" &&
    event !== undefined &&
    isEventOrganizedBySelf(event.organizer, eventIdentityEmail) &&
    attendeeCount > 0;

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

  const doSave = (scope?: RecurrenceScope) => {
    if (mode === "create") {
      // The API refuses tz on an all-day event (it has no time of day to
      // bind) and on any edit (dtstart/dtend already carry the instant
      // there) -- only a timed create ever sends it.
      const tz = allDay ? undefined : Intl.DateTimeFormat().resolvedOptions().timeZone;
      createEvent.mutate(
        {
          ...buildCommonPayload(tz),
          tz,
          attendees: parseAddressList(attendees).map((email) => ({ email })),
        },
        {
          onSuccess: () => {
            pushToast("Event created", "success");
            setLastCreatedCalendarId(calendarId);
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
        },
      },
      {
        onSuccess: () => {
          pushToast("Event updated", "success");
          onOpenChange(false);
        },
        onError: (err) => pushToast(`Could not update event: ${err.message}`, "error", 0),
      },
    );
  };

  const handleSave = () => {
    if (isRecurring) {
      setScopeDialog("save");
      return;
    }
    if (isOrganizerWithGuests || (mode === "create" && attendeeCount > 0)) {
      setConfirmUpdateNotice(true);
      return;
    }
    doSave();
  };

  const doDelete = (scope?: RecurrenceScope) => {
    if (!event) return;
    deleteEvent.mutate(
      {
        objectId: event.object_id,
        data: { scope, recurrence_id: event.recurrence_id ?? undefined },
      },
      {
        onSuccess: () => {
          pushToast("Event deleted", "success");
          onOpenChange(false);
          onDeleted?.();
        },
        onError: (err) => pushToast(`Could not delete event: ${err.message}`, "error", 0),
      },
    );
  };

  const handleDelete = () => {
    if (isRecurring) {
      setScopeDialog("delete");
      return;
    }
    setConfirmSimpleDelete(true);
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
        <SheetContent side="right" className="w-full sm:max-w-md">
          <SheetHeader>
            <SheetTitle>{mode === "create" ? "New event" : "Edit event"}</SheetTitle>
          </SheetHeader>

          <div className="flex flex-col gap-3 overflow-y-auto px-4 pb-4">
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

            <div className="grid grid-cols-2 gap-2">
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
                    {(v: string) =>
                      calendars?.find((c) => c.id === v)?.display_name ?? "Choose a calendar"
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
              {reminders.map((reminder, index) => {
                // An absolute trigger (VALUE=DATE-TIME, written by
                // another client) has no "minutes before" reading at
                // all -- treating a null offset_minutes as 0 would show
                // "At time of event" regardless of when it actually
                // fires, and the Select below has no way to represent
                // it without collapsing it to a relative one the moment
                // it is touched. Read-only, showing its real instant,
                // is what carries it through a save unchanged.
                if (reminder.offset_minutes === null) {
                  return (
                    <div key={index} className="flex items-center gap-1.5">
                      <div className="flex-1 rounded-md border px-3 py-2 text-sm text-muted-foreground">
                        At {formatFullDate(reminder.at)}
                      </div>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-xs"
                        aria-label="Remove reminder"
                        disabled={readOnly}
                        onClick={() => {
                          remindersTouched.current = true;
                          setReminders((rs) => rs.filter((_, i) => i !== index));
                        }}
                      >
                        <X className="h-3.5 w-3.5" />
                      </Button>
                    </div>
                  );
                }
                const minutesBefore = -reminder.offset_minutes;
                const selectValue = reminderSelectValue(minutesBefore);
                return (
                  <div key={index} className="flex items-center gap-1.5">
                    <Select
                      value={selectValue}
                      disabled={readOnly}
                      onValueChange={(v) => {
                        if (v === "custom") return;
                        remindersTouched.current = true;
                        const minutes = Number(v);
                        setReminders((rs) =>
                          rs.map((r, i) => (i === index ? { offset_minutes: -minutes, at: null } : r)),
                        );
                      }}
                    >
                      <SelectTrigger className="flex-1">
                        <SelectValue>
                          {(v: string) =>
                            v === "custom"
                              ? `${minutesBefore} minutes before`
                              : reminderPresetLabel(Number(v))
                          }
                        </SelectValue>
                      </SelectTrigger>
                      <SelectContent>
                        {REMINDER_PRESETS_MINUTES.map((minutes) => (
                          <SelectItem key={minutes} value={String(minutes)}>
                            {reminderPresetLabel(minutes)}
                          </SelectItem>
                        ))}
                        <SelectItem value="custom">Custom</SelectItem>
                      </SelectContent>
                    </Select>
                    {selectValue === "custom" && (
                      <Input
                        type="number"
                        min={0}
                        className="w-20"
                        value={minutesBefore}
                        disabled={readOnly}
                        onChange={(e) => {
                          remindersTouched.current = true;
                          const minutes = Number(e.target.value);
                          setReminders((rs) =>
                            rs.map((r, i) => (i === index ? { offset_minutes: -minutes, at: null } : r)),
                          );
                        }}
                      />
                    )}
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon-xs"
                      aria-label="Remove reminder"
                      disabled={readOnly}
                      onClick={() => {
                        remindersTouched.current = true;
                        setReminders((rs) => rs.filter((_, i) => i !== index));
                      }}
                    >
                      <X className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                );
              })}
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
                    { offset_minutes: -nextReminderPresetMinutes(rs), at: null },
                  ]);
                }}
              >
                Add reminder
              </Button>
            </div>

            <div className="grid gap-1.5">
              <Label htmlFor="event-attendees">Attendees</Label>
              <Input
                id="event-attendees"
                value={attendees}
                onChange={(e) => setAttendees(e.target.value)}
                placeholder="name@example.com, another@example.com"
                disabled={readOnly || mode === "edit"}
              />
              {mode === "edit" && (
                <p className="text-xs text-muted-foreground">
                  Attendees cannot be changed after an event is created.
                </p>
              )}
            </div>
          </div>

          <SheetFooter className="flex-row items-center justify-between">
            {mode === "edit" ? (
              <Button
                variant="ghost"
                className="text-destructive"
                disabled={readOnly || deleteEvent.isPending}
                onClick={handleDelete}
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
              <Button
                disabled={
                  readOnly || !summary || !calendarId || rangeInvalid ||
                  !startValid || !endValid ||
                  createEvent.isPending || updateEvent.isPending
                }
                onClick={handleSave}
              >
                {(createEvent.isPending || updateEvent.isPending) && (
                  <Loader2 className="mr-1 h-4 w-4 animate-spin" />
                )}
                Save
              </Button>
            </div>
          </SheetFooter>
        </SheetContent>
      </Sheet>

      <RecurrenceScopeDialog
        open={scopeDialog !== null}
        onOpenChange={(o) => !o && setScopeDialog(null)}
        guestNotice={
          isOrganizerWithGuests
            ? {
                action: scopeDialog === "delete" ? "cancellation" : "update",
                count: attendeeCount,
              }
            : undefined
        }
        onConfirm={(scope) => {
          setScopeDialog(null);
          if (scopeDialog === "save") doSave(scope);
          else if (scopeDialog === "delete") doDelete(scope);
        }}
      />

      <ConfirmDialog
        open={confirmSimpleDelete}
        onOpenChange={setConfirmSimpleDelete}
        title="Delete this event?"
        description={eventDeletionNotice(isOrganizerWithGuests ? attendeeCount : undefined)}
        isConfirming={deleteEvent.isPending}
        onConfirm={() => doDelete()}
      />

      <ConfirmDialog
        open={confirmUpdateNotice}
        onOpenChange={setConfirmUpdateNotice}
        title={mode === "create" ? "Send invitations?" : "Save this change?"}
        description={
          mode === "create"
            ? `Saving mails an invitation to ${parseAddressList(attendees).join(", ")}` +
              (calendarIdentityAddress ? ` from ${calendarIdentityAddress}.` : ".")
            : `An update will be mailed to ${parseAddressList(attendees).join(", ")}.`
        }
        confirmLabel={mode === "create" ? "Save and send" : "Save and notify"}
        confirmVariant="default"
        isConfirming={createEvent.isPending || updateEvent.isPending}
        onConfirm={() => {
          setConfirmUpdateNotice(false);
          doSave();
        }}
      />

      <ConfirmDialog
        open={confirmDiscard}
        onOpenChange={setConfirmDiscard}
        title="Discard this event?"
        description="You have unsaved changes. They will be lost."
        confirmLabel="Discard"
        onConfirm={() => {
          setConfirmDiscard(false);
          onOpenChange(false);
        }}
      />
    </>
  );
}
