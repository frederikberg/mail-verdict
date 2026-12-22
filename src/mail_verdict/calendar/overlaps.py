"""
What an invitation overlaps, decided once.

An invitation is shown with the events it collides with wherever the person
decides it: the event's own page, the reply confirmation, the list of what
waits for them, the invitation notification. They all read this rule, so the
four never disagree about what counts.

Another event counts when it blocks time -- it is busy (not marked Free),
timed (an all-day event blocks no hour), not cancelled and not declined by
the person -- lies in a calendar the person is shown, and its time overlaps
the invitation's: one starts before the other ends. The invitation's own
event never counts against itself, whichever calendar holds a copy of it.
An all-day invitation overlaps nothing. The first three by start are
reported.

Nothing here touches the database: api/calendar_events.py's find_overlaps()
gathers the shown calendars' occurrences and asks.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

# How many overlapping events are reported for one invitation.
OVERLAP_LIMIT = 3


@dataclass(frozen=True)
class Candidate:
    """One occurrence in a shown calendar, as the rule reads it.

    Attributes:
        object_id: The event's `object_id`
        uid: Its iCalendar UID
        recurrence_id: The occurrence's `recurrence_id`, None for a single event
        summary: Its title
        start: When it starts
        end: When it ends
        calendar_id: The calendar holding it
        all_day: Whether it is an all-day event
        transparency: `opaque` (busy) or `transparent` (Free)
        status: `confirmed`, `tentative` or `cancelled`
        own_partstat: The person's own answer on it, None when not a guest
    """

    object_id: uuid.UUID
    uid: str
    recurrence_id: str | None
    summary: str
    start: datetime
    end: datetime
    calendar_id: uuid.UUID
    all_day: bool
    transparency: str
    status: str
    own_partstat: str | None


@dataclass(frozen=True)
class Overlap:
    """One event an invitation overlaps.

    Attributes:
        object_id: The overlapping event's `object_id`
        recurrence_id: Its occurrence, None for a single event
        summary: Its title
        start: When it starts
        end: When it ends
        calendar_id: The calendar holding it
    """

    object_id: uuid.UUID
    recurrence_id: str | None
    summary: str
    start: datetime
    end: datetime
    calendar_id: uuid.UUID


def answer_is_open(own_partstat: str | None) -> bool:
    """Whether the person is still deciding on an occurrence -- not yet
    answered, or answered tentatively -- which is where its overlaps are
    shown."""
    return own_partstat in ("needs-action", "tentative")


def blocks_time(candidate: Candidate) -> bool:
    """Whether an occurrence takes the person's time: busy, timed, not
    cancelled and not declined."""
    return (
        candidate.transparency != "transparent"
        and not candidate.all_day
        and candidate.status != "cancelled"
        and candidate.own_partstat != "declined"
    )


def overlapping(
    start: datetime, end: datetime, candidates: Iterable[Candidate], *,
    all_day: bool = False,
    object_id: uuid.UUID | None = None, uid: str | None = None,
) -> list[Overlap]:
    """The events an invitation from `start` to `end` overlaps.

    Args:
        start: When the invitation's occurrence starts
        end: When it ends
        candidates: Occurrences of the person's shown calendars around that
            time (find_overlaps() gathers them)
        all_day: Whether the invitation is an all-day event, which overlaps
            nothing
        object_id: The invitation's own event, when it is in a calendar
        uid: The invitation's UID, matching a copy of it in another calendar

    Returns:
        The first OVERLAP_LIMIT overlapping events by start
    """
    if all_day or end <= start:
        return []
    found = sorted(
        (
            c for c in candidates
            if c.start < end and start < c.end
            and c.object_id != object_id and (uid is None or c.uid != uid)
            and blocks_time(c)
        ),
        key=lambda c: (c.start, c.end, str(c.object_id)),
    )
    return [
        Overlap(
            object_id=c.object_id, recurrence_id=c.recurrence_id, summary=c.summary,
            start=c.start, end=c.end, calendar_id=c.calendar_id,
        )
        for c in found[:OVERLAP_LIMIT]
    ]
