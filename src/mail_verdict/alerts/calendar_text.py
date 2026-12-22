"""
The words a calendar alert's push carries for a phone that cannot open it:
when an event takes place, written in the person's zone.

Every such text carries the date and never a word like "today" or
"tomorrow", which turns false while the banner is still shown. Times are
24-hour; day and month names are fixed English, so the server's own locale
never decides a banner's words.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import TYPE_CHECKING

from mail_verdict.calendar import reminders
from mail_verdict.database.repository import PushSubscriptionRepository

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _day_text(day: date, today: date) -> str:
    """`Mon 21 Dec`, with the year when it is not this year's."""
    text = f"{_WEEKDAYS[day.weekday()]} {day.day} {_MONTHS[day.month - 1]}"
    return text if day.year == today.year else f"{text} {day.year}"


def span_text(
    start: datetime, end: datetime, all_day: bool, zone: tzinfo, now: datetime,
) -> str:
    """
    When an event takes place: `Mon 21 Dec, 15:00 - 15:45`, `Wed 23 Dec,
    22:00 - Thu 24 Dec, 02:00`, `Thu 24 Dec, all day`, `Thu 24 - Sat 26 Dec`.

    Args:
        start: Its start; for an all-day event midnight UTC of its first day
        end: Its end; for an all-day event midnight UTC after its last day
        all_day: Whether it is all-day
        zone: The person's zone, which a timed event's times are written in
        now: The current time, which decides whether a year is written
    """
    today = now.astimezone(zone).date()
    if all_day:
        first = start.astimezone(UTC).date()
        last = end.astimezone(UTC).date() - timedelta(days=1)
        if last <= first:
            return f"{_day_text(first, today)}, all day"
        if (first.year, first.month) == (last.year, last.month) and first.year == today.year:
            return f"{_WEEKDAYS[first.weekday()]} {first.day} - {_day_text(last, today)}"
        return f"{_day_text(first, today)} - {_day_text(last, today)}"
    local_start = start.astimezone(zone)
    local_end = end.astimezone(zone)
    begins = f"{_day_text(local_start.date(), today)}, {local_start:%H:%M}"
    if local_end <= local_start:
        return begins
    if local_end.date() == local_start.date():
        return f"{begins} - {local_end:%H:%M}"
    return f"{begins} - {_day_text(local_end.date(), today)}, {local_end:%H:%M}"


async def person_zone(db: DatabaseConnection, user_id: uuid.UUID) -> tzinfo:
    """The person's zone, the one the events API places their all-day
    reminders in (calendar/reminders.py's zone_for, stored zone first)."""
    stored = await PushSubscriptionRepository(db).latest_time_zone(user_id)
    return reminders.zone_for(None, stored)
