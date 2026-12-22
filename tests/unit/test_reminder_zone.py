"""
calendar/reminders.py's zone_for: which zone places a person's all-day
reminder times when the zone their devices reported, the request's and UTC
disagree.
"""

from __future__ import annotations

from datetime import timezone
from zoneinfo import ZoneInfo

import pytest

from mail_verdict.calendar.reminders import zone_for


def test_the_reported_zone_comes_first_then_the_requests_then_utc() -> None:
    assert zone_for("America/New_York", "Europe/Berlin") == ZoneInfo("Europe/Berlin")
    assert zone_for("America/New_York", None) == ZoneInfo("America/New_York")
    assert zone_for(None, None) == timezone.utc


def test_a_reported_zone_this_server_no_longer_knows_gives_way_to_the_requests() -> None:
    assert zone_for("America/New_York", "Mars/Olympus") == ZoneInfo("America/New_York")
    assert zone_for(None, "Mars/Olympus") == timezone.utc


def test_an_unknown_requested_zone_is_refused_even_when_a_reported_one_wins() -> None:
    with pytest.raises(ValueError, match="Mars/Olympus"):
        zone_for("Mars/Olympus", "Europe/Berlin")
