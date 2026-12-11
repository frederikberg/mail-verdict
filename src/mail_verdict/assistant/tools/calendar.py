"""
Calendar: read calendars and events, create, change and delete events,
answer invitations, and set a calendar's own preferences.

The calendar functions take the caller's scope themselves; these tools hand
them the chat owner's. An event with guests is `event.scheduling` however
it is changed (guests are mailed); answering an invitation mails the
organiser. A created event with no guests can be taken back while it is
unchanged; an event with guests cannot, since taking it back would mail
cancellations nobody confirmed.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

from mail_verdict.api.assistant_schemas import FieldChange, ItemWarning
from mail_verdict.api.calendar_events import (
    create_event,
    delete_event,
    get_event,
    list_events,
    respond_to_event,
    update_event,
)
from mail_verdict.api.calendars import list_calendars, update_calendar
from mail_verdict.api.schemas import (
    CalendarResponse,
    CalendarUpdateRequest,
    EventAttendeeIn,
    EventCreateRequest,
    EventDeleteRequest,
    EventInstanceOut,
    EventReminder,
    EventUpdateRequest,
    RespondRequest,
)
from mail_verdict.assistant.policy import ActionKind
from mail_verdict.assistant.tools.base import (
    Plan,
    PlannedChange,
    ReceiptDraft,
    ToolContext,
    ToolResult,
    ToolSpec,
)
from mail_verdict.assistant.tools.common import (
    NOT_FOUND,
    Guard,
    ToolRefusal,
    as_json,
    event_chip,
    guarded,
    parse_id,
    quoted,
    refused_change,
    refusing,
    when_text,
    zone,
)
from mail_verdict.assistant.tools.mail_store import own_identities
from mail_verdict.database.models import Identity

Scope = Literal["all", "this"]


def _color(calendar: CalendarResponse) -> str:
    return calendar.color_override or calendar.color


async def _calendars(ctx: ToolContext) -> dict[uuid.UUID, CalendarResponse]:
    with refusing():
        return {c.id: c for c in await list_calendars(ctx.scope)}


def _chip(event: EventInstanceOut, calendars: dict[uuid.UUID, CalendarResponse]) -> Any:
    calendar = calendars.get(event.calendar_id)
    return event_chip(
        event, _color(calendar) if calendar else None, calendar.display_name if calendar else None,
    )


async def _event(
    ctx: ToolContext, event_id: str, recurrence_id: str | None = None,
) -> EventInstanceOut:
    with refusing():
        return await get_event(parse_id(event_id, "event_id"), recurrence_id, ctx.scope)


def _when(event: EventInstanceOut, tz: str | None) -> str:
    return when_text(event.dtstart, event.dtend, event.all_day, event.tz or tz)


def _fingerprint(event: EventInstanceOut) -> str:
    """What an event is, for telling whether it changed since it was shown."""
    parts = (
        event.sequence, event.summary, event.dtstart, event.dtend, event.all_day, event.location,
        event.description, event.rrule, event.calendar_id, event.status, event.transparency,
        [(a.email, a.partstat) for a in event.attendees],
        [(r.offset_minutes, r.at) for r in event.reminders],
    )
    return hashlib.sha256(repr(parts).encode()).hexdigest()


def _guests(event: EventInstanceOut) -> list[str]:
    return [a.email for a in event.attendees]


async def _is_organiser(ctx: ToolContext, event: EventInstanceOut) -> bool:
    if event.organizer is None:
        return False
    own = {i.email.lower() for i in await _own_identities(ctx)}
    return event.organizer.email.lower() in own


async def _own_identities(ctx: ToolContext) -> list[Identity]:
    found: list[Identity] = []
    for account_id in sorted(ctx.scope.account_ids):
        found.extend(await own_identities(ctx, account_id))
    return found


def _aware(value: datetime, tz: str | None) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=zone(tz))  # type: ignore[arg-type]


def month_words(month: str) -> str:
    """A `YYYY-MM` month as a sentence names it ("December 2026"); as given
    when it is not one."""
    try:
        return datetime.strptime(month, "%Y-%m").strftime("%B %Y")
    except ValueError:
        return month


def _list(items: list[str]) -> str:
    return ", ".join(items)


# --- Reading ----------------------------------------------------------------


class NoArgs(BaseModel):
    pass


async def _list_calendars(ctx: ToolContext, args: NoArgs) -> ToolResult:
    calendars = await _calendars(ctx)
    out = [
        {
            "id": str(c.id), "name": c.display_name, "account": c.dav_account_name,
            "color": _color(c), "read_only": c.read_only or not c.holds_events,
            "visible": c.is_visible, "can_invite": c.identity_id is not None,
            "default_reminder_minutes": c.default_reminder_minutes,
        }
        for c in calendars.values() if c.holds_events
    ]
    return ToolResult(content=as_json(out), sentence="Looked at your calendars")


class ListEventsArgs(BaseModel):
    month: str = Field(
        pattern=r"^\d{4}-\d{2}$",
        description="YYYY-MM, in UTC: an event at a month's edge can sit in the next one",
    )
    calendar_ids: list[str] | None = Field(default=None, description="Only these calendars")


def _event_row(event: EventInstanceOut) -> dict[str, Any]:
    return {
        "event_id": str(event.object_id), "recurrence_id": event.recurrence_id,
        "calendar_id": str(event.calendar_id), "summary": event.summary,
        "start": event.dtstart, "end": event.dtend, "all_day": event.all_day, "tz": event.tz,
        "location": event.location, "recurring": event.is_recurring,
        "guests": len(event.attendees), "read_only": event.read_only,
    }


async def _list_events(ctx: ToolContext, args: ListEventsArgs) -> ToolResult:
    calendars = await _calendars(ctx)
    wanted = ",".join(str(parse_id(c, "calendar id")) for c in args.calendar_ids or []) or None
    with refusing():
        result = await list_events(args.month, wanted, scope=ctx.scope)
    out: dict[str, Any] = {"events": [_event_row(e) for e in result.events]}
    if result.truncated:
        out["incomplete"] = "Too many events to list them all; ask for fewer calendars."
    return ToolResult(
        content=as_json(out), sentence=f"Looked at {month_words(args.month)} in your calendar",
        chips=[_chip(e, calendars) for e in result.events[:10]],
    )


class GetEventArgs(BaseModel):
    event_id: str
    recurrence_id: str | None = Field(default=None, description="One occurrence of a series")


async def _get_event(ctx: ToolContext, args: GetEventArgs) -> ToolResult:
    event = await _event(ctx, args.event_id, args.recurrence_id)
    calendars = await _calendars(ctx)
    return ToolResult(
        content=as_json(event.model_dump(mode="json")),
        sentence=f"Looked at the event {quoted(event.summary)}", chips=[_chip(event, calendars)],
    )


# --- Creating ---------------------------------------------------------------


class CreateEventArgs(BaseModel):
    calendar_id: str
    summary: str
    start: str = Field(
        description="ISO 8601. A time with no offset is local time in `timezone`; a bare date "
        "for an all-day event",
    )
    end: str | None = Field(
        default=None, description="Same form; an hour (a day, all-day) after start if omitted. "
        "For an all-day event the end is the day AFTER the last day",
    )
    all_day: bool = False
    timezone: str | None = Field(
        default=None, description="IANA zone for start and end; the person's own zone if omitted",
    )
    location: str | None = None
    description: str | None = None
    rrule: str | None = Field(
        default=None, description='A raw RFC 5545 RRULE value such as "FREQ=WEEKLY;COUNT=6"',
    )
    guests: list[str] = Field(
        default=[], description="Email addresses to invite; they are mailed an invitation",
    )
    reminders: list[EventReminder] | None = Field(
        default=None, description="The whole list; leave out to get the calendar's default",
    )
    transparency: Literal["opaque", "transparent"] | None = Field(
        default=None, description="transparent shows the time as free",
    )


def _create_request(ctx: ToolContext, args: CreateEventArgs) -> EventCreateRequest:
    tz = None if args.all_day else args.timezone or ctx.timezone
    try:
        start = datetime.fromisoformat(args.start)
        end = datetime.fromisoformat(args.end) if args.end else None
    except ValueError:
        raise ToolRefusal("start and end must be ISO 8601, like 2026-11-12T19:00:00.") from None
    if end is None:
        end = start + (timedelta(days=1) if args.all_day else timedelta(hours=1))
    if args.all_day:
        start, end = start.replace(tzinfo=None), end.replace(tzinfo=None)
    else:
        # The route keeps the wall clock it is given and binds it to `tz`, so
        # a time given with an offset is first read in that zone.
        start, end = _aware(start, tz).astimezone(zone(tz)), _aware(end, tz).astimezone(zone(tz))
    with refusing():
        return EventCreateRequest(
            calendar_id=parse_id(args.calendar_id, "calendar_id"), summary=args.summary,
            dtstart=start, dtend=end, all_day=args.all_day, tz=tz, location=args.location,
            description=args.description, rrule=args.rrule,
            attendees=[EventAttendeeIn(email=g.strip()) for g in args.guests if g.strip()] or None,
            reminders=args.reminders, transparency=args.transparency,
        )


async def _plan_create(ctx: ToolContext, args: CreateEventArgs) -> Plan:
    request = _create_request(ctx, args)
    calendar = (await _calendars(ctx)).get(request.calendar_id)
    if calendar is None:
        raise ToolRefusal(NOT_FOUND)
    if calendar.read_only or not calendar.holds_events:
        raise ToolRefusal(f"The calendar {calendar.display_name} cannot be written to.")
    guests = [a.email for a in request.attendees or []]
    if guests and calendar.identity_id is None:
        raise ToolRefusal(
            f"The calendar {calendar.display_name} has no sending address linked, "
            "so it cannot send invitations.",
        )
    kind: ActionKind = "event.scheduling" if guests else "event.create"
    when = when_text(
        _aware(request.dtstart, request.tz), _aware(request.dtend, request.tz),
        request.all_day, request.tz or ctx.timezone,
    )
    repeat = ", repeating" if request.rrule else ""
    warnings = [ItemWarning(
        code="guests_notified", text=f"An invitation is mailed to {_list(guests)}.",
    )] if guests else []
    # What an invitation carries beyond title and time, written by the model.
    fields = [
        FieldChange(label=label, after=value)
        for label, value in (
            ("Location", request.location), ("Description", request.description),
            ("Repeats", request.rrule),
        )
        if value
    ]
    return Plan(
        kind=kind, warnings=warnings,
        changes=[PlannedChange(
            sentence=f"Add {quoted(request.summary)} on {when}{repeat} to {calendar.display_name}",
            changes=fields,
        )],
    )


async def _run_create(ctx: ToolContext, args: CreateEventArgs, guard: Guard) -> ToolResult:
    try:
        request = _create_request(ctx, args)
        calendars = await _calendars(ctx)
        with refusing():
            event = await create_event(request, ctx.scope)
    except ToolRefusal as exc:
        return refused_change(f"Could not add {quoted(args.summary)}", "event", exc)
    calendar = calendars.get(event.calendar_id)
    undo = None if event.attendees else {
        "event_id": str(event.object_id), "fingerprint": _fingerprint(event),
    }
    return ToolResult(
        content=as_json({"event_id": str(event.object_id), **_event_row(event)}),
        receipts=[ReceiptDraft(
            f"Added {quoted(event.summary)} on {_when(event, ctx.timezone)}"
            + (f" to {calendar.display_name}" if calendar else ""),
            "event", [_chip(event, calendars)], undo=undo,
        )],
    )


async def _undo_create(ctx: ToolContext, data: dict[str, Any]) -> bool:
    """Delete an event the assistant made, while nothing has touched it."""
    try:
        event = await _event(ctx, data["event_id"])
        if _fingerprint(event) != data["fingerprint"] or event.attendees:
            return False
        with refusing():
            await delete_event(event.object_id, None, ctx.scope)
    except ToolRefusal:
        return False
    return True


# --- Changing ---------------------------------------------------------------


class UpdateEventArgs(BaseModel):
    event_id: str
    scope: Scope = Field(
        default="all", description="all: the whole series (or the one event); this: only the "
        "occurrence named by recurrence_id",
    )
    recurrence_id: str | None = None
    calendar_id: str | None = Field(default=None, description="Move it to this calendar")
    summary: str | None = None
    start: str | None = Field(default=None, description="ISO 8601; a time with no offset is local")
    end: str | None = None
    all_day: bool | None = None
    timezone: str | None = Field(
        default=None, description="IANA zone a start or end with no offset is in; the event's "
        "own zone if omitted. The event stays in its own zone",
    )
    location: str | None = None
    description: str | None = None
    rrule: str | None = Field(default=None, description='"" removes the repetition')
    reminders: list[EventReminder] | None = Field(
        default=None, description="The whole new list; [] removes them all",
    )
    transparency: Literal["opaque", "transparent"] | None = None


def _update_request(
    ctx: ToolContext, args: UpdateEventArgs, event: EventInstanceOut,
) -> EventUpdateRequest:
    """The route's request. An update carries no zone of its own (the route
    refuses one): a local time is made an instant here, in the zone it was
    given in, and the event keeps the zone it is stored in."""
    all_day = event.all_day if args.all_day is None else args.all_day
    tz = None if all_day else args.timezone or event.tz or ctx.timezone
    try:
        start = _aware(datetime.fromisoformat(args.start), tz) if args.start else None
        end = _aware(datetime.fromisoformat(args.end), tz) if args.end else None
    except ValueError:
        raise ToolRefusal("start and end must be ISO 8601, like 2026-11-12T19:00:00.") from None
    if args.scope == "this" and not args.recurrence_id:
        raise ToolRefusal("scope this needs the occurrence's recurrence_id from list_events.")
    with refusing():
        return EventUpdateRequest(
            # The route takes an occurrence only for scope this; for all, the
            # occurrence named merely led to its series.
            scope=args.scope, recurrence_id=args.recurrence_id if args.scope == "this" else None,
            calendar_id=parse_id(args.calendar_id, "calendar_id") if args.calendar_id else None,
            summary=args.summary, dtstart=start, dtend=end, all_day=args.all_day,
            location=args.location,
            description=args.description, rrule=args.rrule, reminders=args.reminders,
            transparency=args.transparency,
        )


def _reminder_text(reminders: list[EventReminder]) -> str:
    if not reminders:
        return "none"
    return _list([
        f"{abs(r.offset_minutes)} min {'before' if r.offset_minutes < 0 else 'after'}"
        if r.offset_minutes is not None else f"at {r.at:%a %-d %b, %H:%M}"
        for r in reminders
    ])


def _field_changes(
    ctx: ToolContext, event: EventInstanceOut, request: EventUpdateRequest,
    calendars: dict[uuid.UUID, CalendarResponse],
) -> list[FieldChange]:
    changes: list[FieldChange] = []

    def add(label: str, before: Any, after: Any) -> None:
        if after != before:
            changes.append(FieldChange(
                label=label, before=str(before) if before else None,
                after=str(after) if after else None,
            ))

    if request.summary is not None:
        add("Title", event.summary, request.summary)
    if request.dtstart is not None or request.dtend is not None or request.all_day is not None:
        all_day = event.all_day if request.all_day is None else request.all_day
        tz = event.tz or ctx.timezone
        start = request.dtstart or event.dtstart
        end = request.dtend or (
            start + (event.dtend - event.dtstart) if request.dtstart else event.dtend
        )
        add("Time", _when(event, ctx.timezone), when_text(start, end, all_day, tz))
    if request.location is not None:
        add("Location", event.location, request.location)
    if request.description is not None:
        add("Description", event.description, request.description)
    if request.rrule is not None:
        add("Repeats", event.rrule, request.rrule)
    if request.reminders is not None:
        add("Reminders", _reminder_text(event.reminders), _reminder_text(request.reminders))
    if request.transparency is not None:
        add("Shows as", event.transparency, request.transparency)
    if request.calendar_id is not None and request.calendar_id != event.calendar_id:
        old, new = calendars.get(event.calendar_id), calendars.get(request.calendar_id)
        add("Calendar", old.display_name if old else None, new.display_name if new else None)
    return changes


async def _plan_update(ctx: ToolContext, args: UpdateEventArgs) -> Plan:
    event = await _event(ctx, args.event_id, args.recurrence_id)
    if event.read_only:
        raise ToolRefusal("This event is read-only.")
    request = _update_request(ctx, args, event)
    calendars = await _calendars(ctx)
    changes = _field_changes(ctx, event, request, calendars)
    if not changes:
        raise ToolRefusal("Nothing would change.")
    guests = _guests(event)
    warnings = []
    if guests and await _is_organiser(ctx, event):
        warnings.append(ItemWarning(
            code="guests_notified",
            text=f"An updated invitation is mailed to {_list(guests)}.",
        ))
    occurrence = "this occurrence of " if args.scope == "this" else ""
    return Plan(
        kind="event.scheduling" if guests else "event.update", warnings=warnings,
        changes=[PlannedChange(
            sentence=f"Change {occurrence}{quoted(event.summary)} ({_when(event, ctx.timezone)})",
            chips=[_chip(event, calendars)], changes=changes,
        )],
        guard={"fingerprint": _fingerprint(event)},
    )


async def _run_update(ctx: ToolContext, args: UpdateEventArgs, guard: Guard) -> ToolResult:
    try:
        event = await _event(ctx, args.event_id, args.recurrence_id)
        if guard and guard.get("fingerprint") != _fingerprint(event):
            raise ToolRefusal("The event was changed meanwhile, so it was left as it is.")
        request = _update_request(ctx, args, event)
        calendars = await _calendars(ctx)
        changes = _field_changes(ctx, event, request, calendars)
        with refusing():
            updated = await update_event(event.object_id, request, ctx.scope)
    except ToolRefusal as exc:
        return refused_change("Could not change the event", "event", exc)
    what = _list([c.label.lower() for c in changes])
    return ToolResult(
        content=as_json(_event_row(updated)),
        receipts=[ReceiptDraft(
            f"Changed {quoted(updated.summary)}: {what}", "event", [_chip(updated, calendars)],
        )],
    )


class DeleteEventArgs(BaseModel):
    event_id: str
    scope: Scope = Field(
        default="all", description="all: the whole series; this: only the occurrence named by "
        "recurrence_id",
    )
    recurrence_id: str | None = None


def _delete_request(args: DeleteEventArgs) -> EventDeleteRequest:
    if args.scope == "this" and not args.recurrence_id:
        raise ToolRefusal("scope this needs the occurrence's recurrence_id from list_events.")
    return EventDeleteRequest(scope=args.scope, recurrence_id=args.recurrence_id)


async def _plan_delete(ctx: ToolContext, args: DeleteEventArgs) -> Plan:
    _delete_request(args)
    event = await _event(ctx, args.event_id, args.recurrence_id)
    if event.read_only:
        raise ToolRefusal("This event is read-only.")
    guests = _guests(event)
    warnings = []
    if guests and await _is_organiser(ctx, event):
        warnings.append(ItemWarning(
            code="guests_notified", level="danger",
            text=f"A cancellation is mailed to {_list(guests)}.",
        ))
    calendars = await _calendars(ctx)
    occurrence = "this occurrence of " if args.scope == "this" else ""
    return Plan(
        kind="event.scheduling" if guests else "event.delete", warnings=warnings,
        changes=[PlannedChange(
            sentence=f"Delete {occurrence}{quoted(event.summary)} ({_when(event, ctx.timezone)})",
            chips=[_chip(event, calendars)],
        )],
        guard={"fingerprint": _fingerprint(event)},
    )


async def _run_delete(ctx: ToolContext, args: DeleteEventArgs, guard: Guard) -> ToolResult:
    try:
        event = await _event(ctx, args.event_id, args.recurrence_id)
        if guard and guard.get("fingerprint") != _fingerprint(event):
            raise ToolRefusal("The event was changed meanwhile, so it was left as it is.")
        with refusing():
            await delete_event(event.object_id, _delete_request(args), ctx.scope)
    except ToolRefusal as exc:
        return refused_change("Could not delete the event", "delete", exc)
    return ToolResult(
        content=as_json({"deleted": True}),
        receipts=[ReceiptDraft(
            f"Deleted {quoted(event.summary)} ({_when(event, ctx.timezone)})", "delete",
        )],
    )


# --- Answering an invitation ------------------------------------------------

_PARTSTAT = {"accepted": "Accept", "declined": "Decline", "tentative": "Tentatively accept"}
_PARTSTAT_DONE = {
    "accepted": "Accepted", "declined": "Declined", "tentative": "Tentatively accepted",
}


class RespondArgs(BaseModel):
    event_id: str
    partstat: Literal["accepted", "declined", "tentative"]
    comment: str | None = Field(default=None, description="Sent to the organiser with the answer")
    recurrence_id: str | None = Field(default=None, description="Answer for one occurrence only")
    identity_id: str | None = Field(
        default=None,
        description="The address the person was invited at; found from the guest list if omitted",
    )


async def _answering_identity(
    ctx: ToolContext, event: EventInstanceOut, identity_id: str | None,
) -> Identity:
    identities = await _own_identities(ctx)
    if identity_id:
        chosen = next((i for i in identities if str(i.id) == identity_id), None)
        if chosen is None:
            raise ToolRefusal(NOT_FOUND)
        return chosen
    invited = {a.email.lower() for a in event.attendees}
    matches = [i for i in identities if i.email.lower() in invited]
    if not matches:
        raise ToolRefusal("None of the person's addresses is on this event's guest list.")
    return matches[0]


async def _plan_respond(ctx: ToolContext, args: RespondArgs) -> Plan:
    event = await _event(ctx, args.event_id, args.recurrence_id)
    identity = await _answering_identity(ctx, event, args.identity_id)
    organiser = event.organizer.email if event.organizer else "the organiser"
    calendars = await _calendars(ctx)
    return Plan(
        kind="event.respond",
        warnings=[
            ItemWarning(code="guests_notified", text=f"The answer is mailed to {organiser}."),
        ],
        changes=[PlannedChange(
            sentence=f"{_PARTSTAT[args.partstat]} {quoted(event.summary)} "
            f"({_when(event, ctx.timezone)}) as {identity.email}",
            chips=[_chip(event, calendars)],
        )],
        guard={"fingerprint": _fingerprint(event), "identity_id": str(identity.id)},
    )


async def _run_respond(ctx: ToolContext, args: RespondArgs, guard: Guard) -> ToolResult:
    try:
        event = await _event(ctx, args.event_id, args.recurrence_id)
        if guard and guard.get("fingerprint") != _fingerprint(event):
            raise ToolRefusal("The event was changed meanwhile, so no answer was sent.")
        identity = await _answering_identity(ctx, event, args.identity_id)
        calendars = await _calendars(ctx)
        with refusing():
            answered = await respond_to_event(
                event.object_id,
                RespondRequest(
                    identity_id=identity.id, partstat=args.partstat, comment=args.comment,
                    recurrence_id=args.recurrence_id,
                ),
                ctx.scope,
            )
    except ToolRefusal as exc:
        return refused_change("Could not answer the invitation", "event", exc)
    return ToolResult(
        content=as_json(_event_row(answered)),
        receipts=[ReceiptDraft(
            f"{_PARTSTAT_DONE[args.partstat]} {quoted(answered.summary)} as {identity.email}",
            "event", [_chip(answered, calendars)],
        )],
    )


# --- A calendar's own settings ----------------------------------------------


class CalendarSettingsArgs(BaseModel):
    calendar_id: str
    name: str | None = Field(default=None, description="New display name")
    color: str | None = Field(default=None, description='A colour like "#3b82f6"')
    default_reminder_minutes: int | None = Field(
        default=None, ge=0, description="Minutes before the start; for new events here",
    )
    reminders_enabled: bool | None = None
    visible: bool | None = None


def _settings_request(args: CalendarSettingsArgs) -> CalendarUpdateRequest:
    values: dict[str, Any] = {}
    for field, key in (
        ("name", "display_name"), ("color", "color_override"),
        ("default_reminder_minutes", "default_reminder_minutes"),
        ("reminders_enabled", "reminders_enabled"), ("visible", "is_visible"),
    ):
        if getattr(args, field) is not None:
            values[key] = getattr(args, field)
    if not values:
        raise ToolRefusal("Give at least one setting to change.")
    return CalendarUpdateRequest(**values)


async def _plan_settings(ctx: ToolContext, args: CalendarSettingsArgs) -> Plan:
    request = _settings_request(args)
    calendar = (await _calendars(ctx)).get(parse_id(args.calendar_id, "calendar_id"))
    if calendar is None:
        raise ToolRefusal(NOT_FOUND)
    now: dict[str, Any] = {
        "display_name": calendar.display_name, "color_override": _color(calendar),
        "default_reminder_minutes": calendar.default_reminder_minutes,
        "reminders_enabled": calendar.reminders_enabled, "is_visible": calendar.is_visible,
    }
    labels = {
        "display_name": "Name", "color_override": "Colour",
        "default_reminder_minutes": "Default reminder (minutes before)",
        "reminders_enabled": "Reminders", "is_visible": "Shown",
    }
    changes = [
        FieldChange(
            label=labels[key], before=None if now[key] is None else str(now[key]),
            after=str(value),
        )
        for key, value in request.model_dump(exclude_unset=True).items()
        if now[key] != value
    ]
    if not changes:
        raise ToolRefusal("Nothing would change.")
    return Plan(
        kind="calendar.prefs",
        changes=[PlannedChange(
            sentence=f"Change the settings of the calendar {calendar.display_name}",
            changes=changes,
        )],
    )


async def _run_settings(ctx: ToolContext, args: CalendarSettingsArgs, guard: Guard) -> ToolResult:
    try:
        request = _settings_request(args)
        with refusing():
            calendar = await update_calendar(
                parse_id(args.calendar_id, "calendar_id"), request, ctx.scope,
            )
    except ToolRefusal as exc:
        return refused_change("Could not change the calendar", "setting", exc)
    return ToolResult(
        content=as_json({"calendar": calendar.display_name, "color": _color(calendar)}),
        receipts=[ReceiptDraft(
            f"Changed the settings of the calendar {calendar.display_name}", "setting",
        )],
    )


TOOLS: list[ToolSpec] = [
    ToolSpec(
        "list_calendars", "The person's calendars with their ids, and which can be written to.",
        NoArgs, guarded(_list_calendars), starting=lambda a: "Looking at your calendars",
        own_data=True,
    ),
    ToolSpec(
        "list_events",
        "Every event of one month, repeating series expanded. There is no search: list the "
        "months in question. Times come back in the event's own zone.",
        ListEventsArgs, guarded(_list_events),
        starting=lambda a: f"Checking {month_words(a.month)} in your calendar",
    ),
    ToolSpec(
        "get_event", "One event with guests, reminders and description.", GetEventArgs,
        guarded(_get_event), starting=lambda a: "Looking at an event",
    ),
    ToolSpec(
        "create_event",
        "Add an event. Guests are mailed an invitation, so only invite when asked to.",
        CreateEventArgs, _run_create, plan=_plan_create, undo=_undo_create,
    ),
    ToolSpec(
        "update_event",
        "Change an event: title, time, place, repeat, reminders, or move it to another "
        "calendar. Leave out what stays. Guests cannot be changed.",
        UpdateEventArgs, _run_update, plan=_plan_update,
    ),
    ToolSpec(
        "delete_event", "Delete an event, or one occurrence of a series.", DeleteEventArgs,
        _run_delete, plan=_plan_delete,
    ),
    ToolSpec(
        "respond_to_event",
        "Accept, decline or tentatively accept an invitation; the answer is mailed to the "
        "organiser.", RespondArgs, _run_respond, plan=_plan_respond,
    ),
    ToolSpec(
        "change_calendar_settings",
        "Rename a calendar, set its colour or default reminder, or show or hide it.",
        CalendarSettingsArgs, _run_settings, plan=_plan_settings,
    ),
]
