"""
When an event's reminders fire, what each firing is called, and whether an
occurrence reminds the person at all.

The events API reports this on every instance and the reminder producer
pushes from it, so a phone's own copy of a reminder and the push for it
name the same instant by the same id. Nothing here touches the database:
callers gather the facts (the expanded occurrences, the calendar's
preferences, whether the invitation came in as spam, the organizer's
changes held for the person to confirm) and ask.

Identity, byte for byte -- clients store these ids, so the recipe is part
of the API contract (`tests/fixtures/reminder_ids.json` holds its vectors):

- reminder key = `mvr-` + the first 32 lower-case hex characters of
  SHA-256 over the UTF-8 bytes of `<object id>|<occurrence>|<trigger>`;
  object id is the lower-case hyphenated UUID, occurrence the instance's
  `recurrence_id` as the API returns it (`-` for an event that does not
  repeat), trigger `o<offset_minutes>` (`o-15`, `o0`, `o540`) or `a` + the
  absolute time in UTC as `YYYYMMDDTHHMMSSZ`.
- reminder id = key + `@` + the firing time in UTC as `YYYYMMDDTHHMMSSZ`.
  The key stays when the event moves; the id changes with the time.

Firing times:

- a timed occurrence with an offset: its start plus the offset, counted in
  elapsed time, so an hour before 03:30 on the night the clocks go forward
  is an hour of real time earlier;
- an all-day occurrence with an offset: midnight of its first day in the
  person's zone plus the offset, read as a wall-clock time there -- "on the
  day at 09:00" is 09:00 on the day the clocks change too. A wall-clock
  time the clocks skip is moved later by the gap, one they show twice is
  the first of the two;
- an absolute reminder: that instant. On a series it belongs to the first
  occurrence starting at or after it and fires once; every other
  occurrence carries it with no id and no firing time.

A series' master, read as a whole rather than as one occurrence, has no
firing times either.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Literal

from mail_verdict.calendar import ical

_STAMP = "%Y%m%dT%H%M%SZ"
_KEY_PREFIX = "mvr-"
_KEY_HEX_LENGTH = 32


@dataclass(frozen=True)
class Firing:
    """One stored reminder of one occurrence, with when it fires.

    Attributes:
        reminder: The reminder as stored on the event
        key: Its reminder key, the same for every firing of this reminder
            on this occurrence
        id: The reminder id naming this firing, or None when it does not
            fire on this occurrence
        fires_at: When it fires, in UTC, or None with `id`
    """

    reminder: ical.Reminder
    key: str
    id: str | None
    fires_at: datetime | None


def _stamp(value: datetime) -> str:
    """A UTC instant as `YYYYMMDDTHHMMSSZ`, the form ids and keys carry."""
    return value.astimezone(timezone.utc).strftime(_STAMP)


def trigger_text(reminder: ical.Reminder) -> str:
    """A reminder's trigger as the reminder key spells it.

    Raises:
        ValueError: the reminder carries neither an offset nor a time
    """
    if reminder.offset_minutes is not None:
        return f"o{reminder.offset_minutes}"
    if reminder.at is not None:
        return f"a{_stamp(reminder.at)}"
    raise ValueError("Reminder needs offset_minutes or at")


def reminder_key(
    object_id: uuid.UUID, recurrence_id: str | None, reminder: ical.Reminder,
) -> str:
    """The reminder key of one reminder on one occurrence (module docstring)."""
    source = f"{object_id}|{recurrence_id or '-'}|{trigger_text(reminder)}"
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    return _KEY_PREFIX + digest[:_KEY_HEX_LENGTH]


def reminder_id(key: str, fires_at: datetime) -> str:
    """The id naming one firing of a reminder key."""
    return f"{key}@{_stamp(fires_at)}"


def occurrence_start(instance: ical.ParsedEvent, zone: tzinfo) -> datetime:
    """When an occurrence begins for the person, in UTC: a timed one at its
    start, an all-day one at midnight of its first day in `zone`."""
    if not instance.all_day:
        return instance.dtstart.astimezone(timezone.utc)
    day = instance.dtstart.astimezone(timezone.utc).date()
    return datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(timezone.utc)


def offset_fires_at(instance: ical.ParsedEvent, offset_minutes: int, zone: tzinfo) -> datetime:
    """When a reminder `offset_minutes` from an occurrence's start fires, in
    UTC (module docstring: elapsed time for a timed occurrence, wall-clock
    time in `zone` for an all-day one)."""
    if not instance.all_day:
        return instance.dtstart.astimezone(timezone.utc) + timedelta(minutes=offset_minutes)
    day = instance.dtstart.astimezone(timezone.utc).date()
    wall = datetime(day.year, day.month, day.day) + timedelta(minutes=offset_minutes)
    return wall.replace(tzinfo=zone).astimezone(timezone.utc)


def absolute_owners(
    occurrences: Iterable[ical.ParsedEvent], zone: tzinfo,
) -> dict[datetime, str | None]:
    """For each absolute reminder of a series, the occurrence it fires on.

    Args:
        occurrences: The series' occurrences from at least a day before its
            earliest absolute reminder up to as far as the caller needs an
            answer -- an expansion that starts later misses the owner
        zone: The person's zone, which decides when an all-day occurrence
            starts

    Returns:
        Each absolute reminder time (UTC) -> the `recurrence_id` of the first
        occurrence carrying that reminder and starting at or after it. A
        time with no such occurrence among `occurrences` is absent.
    """
    owners: dict[datetime, tuple[datetime, str | None]] = {}
    for instance in occurrences:
        start = occurrence_start(instance, zone)
        for reminder in instance.reminders:
            if reminder.at is None:
                continue
            at = reminder.at.astimezone(timezone.utc)
            if start < at:
                continue
            current = owners.get(at)
            if current is None or start < current[0]:
                owners[at] = (start, instance.recurrence_id)
    return {at: owner for at, (_start, owner) in owners.items()}


def firings(
    object_id: uuid.UUID, instance: ical.ParsedEvent, zone: tzinfo,
    absolute_owner: Mapping[datetime, str | None] | None = None,
) -> list[Firing]:
    """Every stored reminder of one instance, in the order stored, with its
    key and -- where it fires on this instance -- its id and firing time.

    Args:
        object_id: The event's `object_id`
        instance: One occurrence as the events API lists it; a series'
            master (no `recurrence_id`, `is_recurring` set) gets keys only
        zone: The person's zone, for all-day occurrences
        absolute_owner: absolute_owners()' answer for this series; without
            it an absolute reminder on a series has no firing time

    Returns:
        One Firing per stored reminder; two with the same trigger share key
        and id, and are one reminder
    """
    series_master = instance.is_recurring and instance.recurrence_id is None
    result: list[Firing] = []
    for reminder in instance.reminders:
        key = reminder_key(object_id, instance.recurrence_id, reminder)
        fires_at: datetime | None = None
        if series_master:
            fires_at = None
        elif reminder.offset_minutes is not None:
            fires_at = offset_fires_at(instance, reminder.offset_minutes, zone)
        elif reminder.at is not None:
            at = reminder.at.astimezone(timezone.utc)
            owned = not instance.is_recurring or (
                absolute_owner is not None
                and at in absolute_owner
                and absolute_owner[at] == instance.recurrence_id
            )
            fires_at = at if owned else None
        result.append(
            Firing(
                reminder=reminder, key=key,
                id=reminder_id(key, fires_at) if fires_at is not None else None,
                fires_at=fires_at,
            )
        )
    return result


HeldChange = Literal["change", "cancellation"]


@dataclass(frozen=True)
class HeldMail:
    """A change or cancellation of an event the organizer sent by mail,
    held until the person confirms it (calendar/intake.py): a
    `pending_review` intake row whose mail is still live and did not come
    in as spam.

    Attributes:
        method: "REQUEST" (a change) or "CANCEL"
        recurrence_id: The occurrence the mail names, None for the whole
            event
        sequence: The mail's SEQUENCE, None when it carried none
        received: When the mail was taken in; the newest one speaks for
            its occurrence
    """

    method: str
    recurrence_id: str | None
    sequence: int | None
    received: datetime


def held_mail_applies(method: str, sequence: int | None, held: ical.ParsedEvent) -> bool:
    """Whether a held mail still says something about the event as it is
    stored: a cancellation of something not cancelled yet, a change at
    least as new as what is stored (a lower SEQUENCE is an older one)."""
    if method == "CANCEL":
        return held.status != "cancelled"
    return sequence is None or held.sequence <= sequence


def held_change(instance: ical.ParsedEvent, held: Iterable[HeldMail]) -> HeldChange | None:
    """What the organizer's held mail does to this occurrence, if anything:
    the newest held mail naming it or its whole event that still applies
    (held_mail_applies()) is a change or a cancellation."""
    applying = [
        mail for mail in held
        if mail.recurrence_id in (None, instance.recurrence_id)
        and held_mail_applies(mail.method, mail.sequence, instance)
    ]
    if not applying:
        return None
    newest = max(applying, key=lambda mail: mail.received)
    return "cancellation" if newest.method == "CANCEL" else "change"


def reminds(
    instance: ical.ParsedEvent, *, own_partstat: str | None, invitation_from_spam: bool,
    calendar_offered: bool, calendar_notifies: bool, held: HeldChange | None,
) -> bool:
    """Whether this occurrence reminds the person at all.

    It does when it carries reminders of its own (the server never adds a
    calendar's default), is not cancelled, the person has not declined it,
    the organizer's cancellation of it is not held for the person to
    confirm, it is not an invitation they have not answered whose mail came
    in as spam, and its calendar is offered and has "Reminders from this
    calendar" on. Whether the calendar is shown or hidden plays no part.

    A held cancellation stops the reminder while it is held, set aside
    ("Not now") included: the meeting very probably does not take place. A
    cancellation mail that came in as spam, or whose mail is gone, holds
    nothing (HeldMail), so the reminder stays. A held change reminds as
    stored; its words say so (alerts/calendar_reminders.py).

    Args:
        instance: The occurrence
        own_partstat: The person's own answer on it (the calendar
            identity's PARTSTAT), None when they are not a guest
        invitation_from_spam: Whether the invitation mail this event came
            from is in the junk folder or carries a spam verdict
        calendar_offered: prefs.calendar_is_enabled() for its calendar
        calendar_notifies: prefs.calendar_notifies() for its calendar
        held: held_change() for the occurrence
    """
    if not instance.reminders:
        return False
    if instance.status == "cancelled" or own_partstat == "declined":
        return False
    if held == "cancellation":
        return False
    if own_partstat == "needs-action" and invitation_from_spam:
        return False
    return calendar_offered and calendar_notifies


def zone_for(requested: str | None, stored: str | None = None) -> tzinfo:
    """The person's zone for all-day firing times: the zone their devices
    reported (`stored`, PushSubscriptionRepository.latest_time_zone), else
    the zone the request names, else UTC -- so the events API and the
    reminder producer, which has no request, name the same instant.

    Raises:
        ValueError: `requested` is not a recognised IANA zone name, whether
            or not a stored zone takes precedence
    """
    requested_zone = ical.resolve_zone(requested) if requested else None
    if stored:
        try:
            return ical.resolve_zone(stored)
        except ValueError:
            # Accepted when reported, unknown to this server's zone data
            # now: the request's zone still describes the person.
            pass
    return requested_zone or timezone.utc
