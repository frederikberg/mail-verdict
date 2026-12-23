"""
Reminder ids, firing times and the "reminds" predicate (calendar/reminders.py).

The ids are a contract clients store, so the vectors in
tests/fixtures/reminder_ids.json are checked byte for byte. Firing times are
worked out from events built and expanded by calendar/ical.py, the way the
events API produces the instances it hands to these functions.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from mail_verdict.calendar import ical, reminders
from mail_verdict.calendar.prefs import calendar_notifies
from mail_verdict.database.models import CalendarPrefs, DavCollection

_FIXTURE = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "reminder_ids.json").read_text(
        encoding="utf-8",
    )
)
BERLIN = ZoneInfo("Europe/Berlin")
LOS_ANGELES = ZoneInfo("America/Los_Angeles")
OBJECT = uuid.UUID(_FIXTURE["object_id"])


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _reminder(vector: dict[str, Any]) -> ical.Reminder:
    if "at" in vector:
        return ical.Reminder(at=_utc(vector["at"]))
    return ical.Reminder(offset_minutes=vector["offset_minutes"])


def _occurrences(data: str, since: str, until: str) -> list[ical.ParsedEvent]:
    return ical.expand_instances(data, _utc(since), _utc(until))


def _fires(object_id: uuid.UUID, instance: ical.ParsedEvent, zone: Any) -> list[datetime | None]:
    return [f.fires_at for f in reminders.firings(object_id, instance, zone)]


@pytest.mark.parametrize("vector", _FIXTURE["keys"], ids=lambda v: v["input"])
def test_the_key_vectors_hold_byte_for_byte(vector: dict[str, Any]) -> None:
    key = reminders.reminder_key(OBJECT, vector["recurrence_id"], _reminder(vector))

    assert key == vector["key"]
    expected = "mvr-" + hashlib.sha256(vector["input"].encode("utf-8")).hexdigest()[:32]
    assert key == expected


@pytest.mark.parametrize("vector", _FIXTURE["ids"], ids=lambda v: v["name"])
def test_the_worked_ids_come_out_of_a_stored_event(vector: dict[str, Any]) -> None:
    start, end = datetime.fromisoformat(vector["start"]), datetime.fromisoformat(vector["end"])
    data = ical.build_new_event(
        summary="Dentist", dtstart=start.replace(tzinfo=None), dtend=end.replace(tzinfo=None),
        tz="Europe/Berlin",
        reminders=[ical.Reminder(offset_minutes=vector["offset_minutes"])],
    )
    [instance] = _occurrences(data, "2026-12-01T00:00:00Z", "2027-01-01T00:00:00Z")

    [firing] = reminders.firings(OBJECT, instance, BERLIN)

    assert firing.fires_at == _utc(vector["fires_at"])
    assert firing.id == vector["id"]
    assert len(firing.id) == 53


def test_a_key_never_reads_as_a_uuid() -> None:
    key = reminders.reminder_key(OBJECT, None, ical.Reminder(offset_minutes=-15))

    with pytest.raises(ValueError):
        uuid.UUID(key)


def test_a_weekly_series_keeps_its_wall_clock_across_the_change_to_summer_time() -> None:
    data = ical.build_new_event(
        summary="Standup", dtstart=datetime(2027, 3, 22, 9, 0), dtend=datetime(2027, 3, 22, 9, 15),
        tz="Europe/Berlin", rrule="FREQ=WEEKLY;COUNT=2",
        reminders=[ical.Reminder(offset_minutes=-15)],
    )
    before, after = _occurrences(data, "2027-03-01T00:00:00Z", "2027-04-30T00:00:00Z")

    assert _fires(OBJECT, before, BERLIN) == [_utc("2027-03-22T07:45:00Z")]
    assert _fires(OBJECT, after, BERLIN) == [_utc("2027-03-29T06:45:00Z")]


def test_an_offset_from_a_timed_start_counts_elapsed_time_over_the_skipped_hour() -> None:
    """03:30 on the night Berlin skips 02:00-03:00 is 01:30 UTC; an hour
    before it is 00:30 UTC, although the wall clock then read 01:30, not
    02:30."""
    data = ical.build_new_event(
        summary="Night train", dtstart=datetime(2027, 3, 28, 3, 30),
        dtend=datetime(2027, 3, 28, 4, 0), tz="Europe/Berlin",
        reminders=[ical.Reminder(offset_minutes=-60)],
    )
    [instance] = _occurrences(data, "2027-03-01T00:00:00Z", "2027-04-01T00:00:00Z")

    assert _fires(OBJECT, instance, BERLIN) == [_utc("2027-03-28T00:30:00Z")]


@pytest.mark.parametrize(
    ("zone", "offset", "expected"),
    [
        (BERLIN, 540, "2026-12-24T08:00:00Z"),
        (LOS_ANGELES, 540, "2026-12-24T17:00:00Z"),
        (UTC, 540, "2026-12-24T09:00:00Z"),
        (BERLIN, -900, "2026-12-23T08:00:00Z"),
    ],
)
def test_an_all_day_reminder_fires_on_the_person_s_own_day(
    zone: Any, offset: int, expected: str,
) -> None:
    data = ical.build_new_event(
        summary="Christmas Eve", dtstart=datetime(2026, 12, 24, tzinfo=UTC),
        dtend=datetime(2026, 12, 25, tzinfo=UTC), all_day=True,
        reminders=[ical.Reminder(offset_minutes=offset)],
    )
    [instance] = _occurrences(data, "2026-12-01T00:00:00Z", "2027-01-01T00:00:00Z")

    assert _fires(OBJECT, instance, zone) == [_utc(expected)]


def test_an_all_day_reminder_keeps_its_wall_clock_on_the_day_the_clocks_change() -> None:
    """On 28 March 2027 Berlin skips 02:00-03:00: "on the day at 09:00" is
    09:00 summer time, and 02:30, which never happens, moves later by the
    gap to 03:30 -- the time rules the phones' kits follow."""
    data = ical.build_new_event(
        summary="Clocks change", dtstart=datetime(2027, 3, 28, tzinfo=UTC),
        dtend=datetime(2027, 3, 29, tzinfo=UTC), all_day=True,
        reminders=[ical.Reminder(offset_minutes=540), ical.Reminder(offset_minutes=150)],
    )
    [instance] = _occurrences(data, "2027-03-01T00:00:00Z", "2027-04-01T00:00:00Z")

    assert _fires(OBJECT, instance, BERLIN) == [
        _utc("2027-03-28T07:00:00Z"), _utc("2027-03-28T01:30:00Z"),
    ]


def test_a_moved_occurrence_keeps_its_key_and_changes_its_id() -> None:
    data = ical.build_new_event(
        summary="Standup", dtstart=datetime(2026, 12, 7, 9, 0), dtend=datetime(2026, 12, 7, 9, 15),
        tz="Europe/Berlin", rrule="FREQ=WEEKLY;COUNT=3",
        reminders=[ical.Reminder(offset_minutes=-15)],
    )
    window = ("2026-12-01T00:00:00Z", "2027-01-01T00:00:00Z")
    unmoved = _occurrences(data, *window)[1]
    moved_data = ical.edit_occurrence(
        data, unmoved.recurrence_id or "",
        dtstart=datetime(2026, 12, 14, 11, 0, tzinfo=BERLIN),
        dtend=datetime(2026, 12, 14, 11, 15, tzinfo=BERLIN),
    )
    moved = next(
        i for i in _occurrences(moved_data, *window) if i.recurrence_id == unmoved.recurrence_id
    )

    [before] = reminders.firings(OBJECT, unmoved, BERLIN)
    [after] = reminders.firings(OBJECT, moved, BERLIN)

    assert after.key == before.key
    assert before.fires_at == _utc("2026-12-14T07:45:00Z")
    assert after.fires_at == _utc("2026-12-14T09:45:00Z")
    assert after.id == f"{before.key}@20261214T094500Z"


def test_an_absolute_reminder_on_a_series_fires_once_on_the_first_occurrence_after_it() -> None:
    data = ical.build_new_event(
        summary="Course", dtstart=datetime(2026, 12, 1, 18, 0), dtend=datetime(2026, 12, 1, 19, 0),
        tz="Europe/Berlin", rrule="FREQ=WEEKLY;COUNT=4",
        reminders=[ical.Reminder(at=_utc("2026-12-10T08:00:00Z"))],
    )
    occurrences = _occurrences(data, "2026-11-01T00:00:00Z", "2027-01-01T00:00:00Z")
    owners = reminders.absolute_owners(occurrences, BERLIN)

    fired = [
        [f.fires_at for f in reminders.firings(OBJECT, i, BERLIN, owners)] for i in occurrences
    ]

    assert fired == [[None], [None], [_utc("2026-12-10T08:00:00Z")], [None]]


def test_an_absolute_reminder_without_the_series_owners_has_no_firing_time() -> None:
    data = ical.build_new_event(
        summary="Course", dtstart=datetime(2026, 12, 1, 18, 0), dtend=datetime(2026, 12, 1, 19, 0),
        tz="Europe/Berlin", rrule="FREQ=WEEKLY;COUNT=4",
        reminders=[ical.Reminder(at=_utc("2026-12-10T08:00:00Z"))],
    )
    third = _occurrences(data, "2026-12-15T00:00:00Z", "2026-12-16T00:00:00Z")[0]

    assert _fires(OBJECT, third, BERLIN) == [None]


def test_a_series_read_as_a_whole_has_keys_and_no_firing_times() -> None:
    data = ical.build_new_event(
        summary="Standup", dtstart=datetime(2026, 12, 7, 9, 0), dtend=datetime(2026, 12, 7, 9, 15),
        tz="Europe/Berlin", rrule="FREQ=WEEKLY",
        reminders=[ical.Reminder(offset_minutes=-15)],
    )
    master, _ = ical.parse_master_and_exceptions(data)

    [firing] = reminders.firings(OBJECT, master, BERLIN)

    assert firing.key.startswith("mvr-")
    assert (firing.id, firing.fires_at) == (None, None)


def _instance(**changes: Any) -> ical.ParsedEvent:
    data = ical.build_new_event(
        summary="Review", dtstart=datetime(2026, 12, 21, 10, 0, tzinfo=UTC),
        dtend=datetime(2026, 12, 21, 11, 0, tzinfo=UTC),
        reminders=[ical.Reminder(offset_minutes=-10)],
    )
    master, _ = ical.parse_master_and_exceptions(data)
    for name, value in changes.items():
        setattr(master, name, value)
    return master


_REMINDS: dict[str, Any] = {
    "own_partstat": "accepted", "invitation_from_spam": False,
    "calendar_offered": True, "calendar_notifies": True, "held": None,
}


def test_an_ordinary_occurrence_with_a_reminder_reminds() -> None:
    assert reminders.reminds(_instance(), **_REMINDS) is True


@pytest.mark.parametrize(
    ("instance_changes", "fact_changes"),
    [
        ({"reminders": []}, {}),
        ({"status": "cancelled"}, {}),
        ({}, {"own_partstat": "declined"}),
        ({}, {"own_partstat": "needs-action", "invitation_from_spam": True}),
        ({}, {"calendar_offered": False}),
        ({}, {"calendar_notifies": False}),
        ({}, {"held": "cancellation"}),
    ],
    ids=["no reminder", "cancelled", "declined", "unanswered from spam", "calendar not offered",
         "calendar's reminders off", "cancellation held"],
)
def test_an_occurrence_does_not_remind(
    instance_changes: dict[str, Any], fact_changes: dict[str, Any],
) -> None:
    assert reminders.reminds(_instance(**instance_changes), **{**_REMINDS, **fact_changes}) is False


def test_an_answered_invitation_from_spam_still_reminds() -> None:
    facts = {**_REMINDS, "own_partstat": "accepted", "invitation_from_spam": True}

    assert reminders.reminds(_instance(), **facts) is True


def test_a_held_change_still_reminds() -> None:
    assert reminders.reminds(_instance(), **{**_REMINDS, "held": "change"}) is True


def _held(
    method: str, minute: int, *, recurrence_id: str | None = None, sequence: int | None = 1,
) -> reminders.HeldMail:
    return reminders.HeldMail(
        method=method, recurrence_id=recurrence_id, sequence=sequence,
        received=datetime(2026, 12, 20, 9, minute, tzinfo=UTC),
    )


def test_the_newest_held_mail_naming_an_occurrence_or_its_event_speaks_for_it() -> None:
    """The organizer cancels the whole series, then sends one occurrence
    again; a mail about another occurrence says nothing about this one."""
    occurrence = _instance(recurrence_id="20261221T100000Z", is_recurring=True)

    cancelled = reminders.held_change(occurrence, [_held("CANCEL", 0)])
    sent_again = reminders.held_change(occurrence, [
        _held("REQUEST", 5, recurrence_id="20261221T100000Z"), _held("CANCEL", 0),
    ])
    elsewhere = reminders.held_change(occurrence, [
        _held("CANCEL", 0, recurrence_id="20261228T100000Z"),
    ])

    assert (cancelled, sent_again, elsewhere) == ("cancellation", "change", None)


def test_a_held_mail_older_than_what_is_stored_holds_nothing() -> None:
    """A change with a lower SEQUENCE than the stored event is an old one; a
    cancellation of an event already cancelled has nothing left to do. The
    older mail that still applies speaks instead."""
    stored = _instance(sequence=3)

    older_change = reminders.held_change(stored, [_held("CANCEL", 0), _held("REQUEST", 5)])
    newer_change = reminders.held_change(stored, [_held("REQUEST", 5, sequence=3)])
    done = reminders.held_change(_instance(status="cancelled"), [_held("CANCEL", 0)])

    assert (older_change, newer_change, done) == ("cancellation", "change", None)


@pytest.mark.parametrize(
    ("read_only", "stored", "expected"),
    [(False, None, True), (True, None, False), (True, True, True), (False, False, False)],
)
def test_a_calendar_reminds_by_default_unless_it_is_read_only(
    read_only: bool, stored: bool | None, expected: bool,
) -> None:
    collection = DavCollection(read_only=read_only)
    prefs = CalendarPrefs(collection_id=uuid.uuid4(), notify_reminders=stored)

    assert calendar_notifies(collection, prefs) is expected
    assert calendar_notifies(collection, None) is (not read_only)


def test_an_id_names_its_firing_in_utc_whatever_zone_it_was_given() -> None:
    fires_at = datetime(2026, 12, 21, 14, 45, tzinfo=BERLIN)

    assert reminders.reminder_id("mvr-x", fires_at) == "mvr-x@20261221T134500Z"
