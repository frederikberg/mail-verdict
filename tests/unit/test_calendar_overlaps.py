"""What an invitation overlaps: calendar/overlaps.py's rule."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from mail_verdict.calendar.overlaps import Candidate, overlapping

_NOON = datetime(2027, 3, 10, 12, 0, tzinfo=UTC)
_CALENDAR = uuid.uuid4()


def _event(
    summary: str, start_minutes: int, length_minutes: int = 60, **fields: object,
) -> Candidate:
    """An occurrence `start_minutes` after noon; busy, timed, confirmed and
    accepted unless `fields` say otherwise."""
    values: dict[str, object] = {
        "object_id": uuid.uuid4(), "uid": f"{summary}@example.com", "recurrence_id": None,
        "summary": summary, "start": _NOON + timedelta(minutes=start_minutes),
        "end": _NOON + timedelta(minutes=start_minutes + length_minutes),
        "calendar_id": _CALENDAR, "all_day": False, "transparency": "opaque",
        "status": "confirmed", "own_partstat": "accepted",
    }
    values.update(fields)
    return Candidate(**values)  # type: ignore[arg-type]


def test_only_events_that_take_the_time_count_and_the_first_three_by_start() -> None:
    candidates = [
        _event("Lunch", 30),
        _event("Free block", 0, transparency="transparent"),
        _event("Holiday", -720, 1440, all_day=True),
        _event("Declined review", 10, own_partstat="declined"),
        _event("Cancelled sync", 10, status="cancelled"),
        _event("Unanswered", 45, own_partstat="needs-action"),
        _event("Not my meeting", 50, own_partstat=None),
        _event("Standup", -30),
        _event("Before", -60),
        _event("After", 60),
    ]

    found = overlapping(_NOON, _NOON + timedelta(hours=1), candidates)

    assert [o.summary for o in found] == ["Standup", "Lunch", "Unanswered"]


def test_the_invitation_never_overlaps_itself_or_a_copy_of_it() -> None:
    own = _event("Kickoff", 0)
    copy = _event("Kickoff", 0, object_id=uuid.uuid4(), uid=own.uid)

    found = overlapping(
        _NOON, _NOON + timedelta(hours=1), [own, copy, _event("Dentist", 15)],
        object_id=own.object_id, uid=own.uid,
    )

    assert [o.summary for o in found] == ["Dentist"]


def test_an_all_day_invitation_overlaps_nothing() -> None:
    found = overlapping(
        _NOON - timedelta(hours=12), _NOON + timedelta(hours=12), [_event("Dentist", 0)],
        all_day=True,
    )

    assert found == []
