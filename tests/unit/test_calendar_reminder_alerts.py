"""
The rules of the calendar reminder producer that need no database: which
rows a person's calendar asks for, how long a reminder's push lives, the
words a phone shows when it cannot open the push, and the reminder envelope
both phone apps open (tests/fixtures/push_envelope_reminder_v1.json).
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest

from mail_verdict.alerts import calendar_reminders as cr
from mail_verdict.api.schemas import EventInstanceOut, EventReminder
from mail_verdict.database.models import Alert, PushSubscription
from mail_verdict.push import send
from mail_verdict.push.envelope import alert_payload, open_payload, seal_bytes, seal_payload

_BERLIN = ZoneInfo("Europe/Berlin")
_FIXTURE = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "push_envelope_reminder_v1.json")
    .read_text(encoding="utf-8")
)


def _instance(**overrides: Any) -> EventInstanceOut:
    fields: dict[str, Any] = {
        "object_id": uuid.UUID("3f2b8c1e-5d4a-4e6f-9a7b-0c1d2e3f4a5b"), "recurrence_id": None,
        "calendar_id": uuid.UUID("6b1f0c2d-3e4a-4b5c-8d6e-7f8091a2b3c4"),
        "uid": "dentist-2026-12-21@example.com", "summary": "Dentist",
        "dtstart": datetime(2026, 12, 21, 14, 0, tzinfo=UTC),
        "dtend": datetime(2026, 12, 21, 14, 45, tzinfo=UTC), "tz": "Europe/Berlin",
        "all_day": False, "location": "Praxis Dr. Weber, Theaterstr. 12",
        "description": "Join: https://meet.google.com/abc-defg-hij.", "status": "confirmed",
        "sequence": 0, "rrule": None, "organizer": None, "attendees": [], "partstat": None,
        "is_recurring": False, "is_exception": False, "pending": False, "sync_error": None,
        "own_reply": None, "source_message_id": None, "read_only": False,
        "reminders": [EventReminder(
            offset_minutes=-15, id="mvr-dc1940549fe3a6590e14f85ab6b62b35@20261221T134500Z",
            fires_at=datetime(2026, 12, 21, 13, 45, tzinfo=UTC),
        )],
        "transparency": "opaque", "url": None, "reminds": True,
    }
    return EventInstanceOut(**{**fields, **overrides})


def _at(hhmm: str, day: int = 21) -> datetime:
    hours, minutes = hhmm.split(":")
    return datetime(2026, 12, day, int(hours), int(minutes), tzinfo=UTC)


def _reminder(fires_at: datetime, key: str = "mvr-k") -> EventReminder:
    return EventReminder(
        offset_minutes=-15, id=f"{key}@{fires_at:%Y%m%dT%H%M%SZ}", fires_at=fires_at,
    )


def _event(start: datetime, *, reminds: bool = True, minutes: int = 45) -> EventInstanceOut:
    return _instance(
        dtstart=start, dtend=start + timedelta(minutes=minutes), reminds=reminds,
        reminders=[_reminder(start - timedelta(minutes=15))],
    )


class TestRowsFollowTheCalendar:
    def test_a_moved_event_withdraws_the_reminder_that_fired_and_reminds_again(self) -> None:
        """Dentist 15:00 Berlin reminded at 14:45; at 14:50 it moves to 17:00."""
        fired = cr.OpenRow(
            id=uuid.uuid4(), reminder_id="mvr-k@20261221T134500Z", delivered=True,
        )
        moved = cr.wanted_firings([_event(_at("16:00"))], _BERLIN)

        plan = cr.plan_rows(moved, [fired], _at("13:50"), complete=True, may_insert=True)

        assert plan.dismiss == [fired.id]
        assert [w.reminder_id for w in plan.insert] == ["mvr-k@20261221T154500Z"]
        assert plan.delete == []

    def test_a_declined_event_loses_its_pending_reminder_and_gets_it_back_on_accepting(
        self,
    ) -> None:
        pending = cr.OpenRow(
            id=uuid.uuid4(), reminder_id="mvr-k@20261221T134500Z", delivered=False,
        )
        now = _at("10:00")

        declined = cr.plan_rows(
            cr.wanted_firings([_event(_at("14:00"), reminds=False)], _BERLIN), [pending], now,
            complete=True, may_insert=True,
        )
        accepted = cr.plan_rows(
            cr.wanted_firings([_event(_at("14:00"))], _BERLIN), [], now,
            complete=True, may_insert=True,
        )

        assert (declined.delete, declined.insert) == ([pending.id], [])
        assert [w.reminder_id for w in accepted.insert] == [pending.reminder_id]

    @pytest.mark.parametrize(
        ("now", "inserted"),
        [
            (_at("13:44") + timedelta(seconds=30), True),
            (_at("13:45") + timedelta(seconds=30), True),
            (_at("13:45") + timedelta(seconds=90), False),
        ],
        ids=["added-a-moment-before", "added-30s-after", "added-90s-after"],
    )
    def test_a_reminder_added_late_is_sent_only_within_a_minute_of_its_time(
        self, now: datetime, inserted: bool,
    ) -> None:
        wanted = cr.wanted_firings([_event(_at("14:00"))], _BERLIN)

        plan = cr.plan_rows(wanted, [], now, complete=True, may_insert=True)

        assert bool(plan.insert) is inserted

    def test_only_the_next_48_hours_get_rows(self) -> None:
        wanted = cr.wanted_firings(
            [_event(_at("14:00", day=23)), _event(_at("14:00", day=24))], _BERLIN,
        )

        plan = cr.plan_rows(wanted, [], _at("14:00"), complete=True, may_insert=True)

        assert [w.fires_at for w in plan.insert] == [_at("13:45", day=23)]

    def test_a_listing_cut_short_removes_nothing(self) -> None:
        rows = [
            cr.OpenRow(id=uuid.uuid4(), reminder_id="mvr-a@20261221T134500Z", delivered=False),
            cr.OpenRow(id=uuid.uuid4(), reminder_id="mvr-b@20261221T134500Z", delivered=True),
        ]

        cut = cr.plan_rows({}, rows, _at("10:00"), complete=False, may_insert=True)
        whole = cr.plan_rows({}, rows, _at("10:00"), complete=True, may_insert=True)

        assert (cut.delete, cut.dismiss) == ([], [])
        assert (whole.delete, whole.dismiss) == ([rows[0].id], [rows[1].id])

    def test_a_delivered_reminder_resolves_at_the_event_end_and_not_before_five_minutes(
        self,
    ) -> None:
        long_event = cr.wanted_firings([_event(_at("14:00"))], _BERLIN)
        at_start = _reminder(_at("14:00"))
        point_event = cr.wanted_firings(
            [_instance(dtstart=_at("14:00"), dtend=_at("14:00"), reminders=[at_start])], _BERLIN,
        )
        fired_before = cr.OpenRow(
            id=uuid.uuid4(), reminder_id="mvr-k@20261221T134500Z", delivered=True,
        )
        fired_at_start = cr.OpenRow(id=uuid.uuid4(), reminder_id=str(at_start.id), delivered=True)

        def dismissed(wanted: dict[str, cr.Wanted], row: cr.OpenRow, now: datetime) -> bool:
            return bool(cr.plan_rows(wanted, [row], now, complete=True, may_insert=False).dismiss)

        assert dismissed(long_event, fired_before, _at("14:44")) is False
        assert dismissed(long_event, fired_before, _at("14:45")) is True
        # Without a length the event is over as it starts; the banner of a
        # reminder at that moment still gets its five minutes.
        assert dismissed(point_event, fired_at_start, _at("14:04")) is False
        assert dismissed(point_event, fired_at_start, _at("14:05")) is True

    def test_an_all_day_event_is_over_at_midnight_in_the_persons_zone(self) -> None:
        christmas_eve = _instance(
            all_day=True, dtstart=datetime(2026, 12, 24, tzinfo=UTC),
            dtend=datetime(2026, 12, 25, tzinfo=UTC),
        )

        assert cr.event_ends_at(christmas_eve, _BERLIN) == datetime(2026, 12, 24, 23, 0, tzinfo=UTC)


class TestPushLife:
    @pytest.mark.parametrize(
        ("now", "seconds"),
        [
            # An hour before a day-before reminder's event: capped at an hour.
            (_at("12:00"), 3600),
            # Fifteen minutes before the start: until five minutes after it.
            (_at("13:45"), 1200),
            # After the start: never less than five minutes.
            (_at("14:10"), 300),
        ],
        ids=["capped", "until-five-after-start", "floor"],
    )
    def test_a_timed_reminder_lives_until_five_minutes_after_the_start_within_bounds(
        self, now: datetime, seconds: int,
    ) -> None:
        assert cr.push_ttl_seconds(start=_at("14:00"), all_day=False, now=now) == seconds

    def test_an_all_day_reminder_lives_an_hour(self) -> None:
        assert cr.push_ttl_seconds(start=_at("00:00"), all_day=True, now=_at("23:59")) == 3600

    def test_an_overdue_reminder_is_sent_only_while_its_push_would_still_be_alive(self) -> None:
        """Fired 13:45 for a 14:00 start: its push lives until 14:05."""

        def alive(now: datetime) -> bool:
            return cr.push_still_alive(
                fires_at=_at("13:45"), start=_at("14:00"), all_day=False, now=now,
            )

        assert alive(_at("14:04")) is True
        assert alive(_at("14:05")) is False


class TestFallbackWords:
    def test_a_timed_event_names_its_day_and_place_in_the_persons_zone(self) -> None:
        title, body = cr.fallback_text(_instance(), _BERLIN, _at("13:45"))

        assert title == "Dentist"
        assert body == "Mon 21 Dec, 15:00 - 15:45 · Praxis Dr. Weber, Theaterstr. 12"

    def test_a_change_waiting_for_confirmation_says_so_in_the_words_and_the_keys(self) -> None:
        """The time shown is the old one, so the words and a key the phones
        can draw from say the organizer changed it."""
        held = _instance(held_change="change")

        _title, body = cr.fallback_text(held, _BERLIN, _at("13:45"))
        fields = cr.push_fields(held, held.reminders[0])

        plain = cr.fallback_text(_instance(), _BERLIN, _at("13:45"))[1]
        assert body.startswith(plain) and "organizer" in body[len(plain):]
        assert fields["held_change"] == "change"
        assert "held_change" not in cr.push_fields(_instance(), _instance().reminders[0])

    @pytest.mark.parametrize(
        ("start", "end", "all_day", "text"),
        [
            (
                datetime(2026, 12, 23, 21, 0, tzinfo=UTC), datetime(2026, 12, 24, 1, 0, tzinfo=UTC),
                False, "Wed 23 Dec, 22:00 - Thu 24 Dec, 02:00",
            ),
            (
                datetime(2026, 12, 24, tzinfo=UTC), datetime(2026, 12, 25, tzinfo=UTC),
                True, "Thu 24 Dec, all day",
            ),
            (
                datetime(2026, 12, 24, tzinfo=UTC), datetime(2026, 12, 27, tzinfo=UTC),
                True, "Thu 24 - Sat 26 Dec",
            ),
            (
                datetime(2027, 1, 7, 8, 0, tzinfo=UTC), datetime(2027, 1, 7, 16, 0, tzinfo=UTC),
                False, "Thu 7 Jan 2027, 09:00 - 17:00",
            ),
        ],
        ids=["over-midnight", "all-day", "all-day-span", "next-year"],
    )
    def test_the_words_always_carry_the_date(
        self, start: datetime, end: datetime, all_day: bool, text: str,
    ) -> None:
        instance = _instance(dtstart=start, dtend=end, all_day=all_day, location=None)

        assert cr.when_text(instance, _BERLIN, _at("10:00")) == text


class TestPush:
    def test_the_reminder_envelope_is_the_shared_fixture(self) -> None:
        """Both phone apps open the fixture's bytes; the server must still
        build exactly that plaintext from the same event."""
        instance = _instance()
        reminder = instance.reminders[0]
        alert = Alert(
            id=uuid.UUID(_FIXTURE["alert_id"]), kind="reminder",
            url=cr.reminder_url(instance, _BERLIN),
        )
        alert.title, alert.body = cr.fallback_text(instance, _BERLIN, _at("13:45"))

        payload = alert_payload(
            alert, badge=0, resolved=[uuid.UUID(_FIXTURE["resolved_alert_id"])],
            resolved_reminders=[_FIXTURE["resolved_reminder_id"]],
            details=cr.push_fields(instance, reminder),
        )
        plaintext = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        key = base64.b64decode(_FIXTURE["content_key_base64"])
        installation = uuid.UUID(_FIXTURE["installation_id"])

        assert plaintext == _FIXTURE["plaintext"]
        assert seal_bytes(
            plaintext.encode("utf-8"), key, installation,
            nonce=bytes.fromhex(_FIXTURE["nonce_hex"]),
        ) == _FIXTURE["blob"]

    def test_reminder_ids_follow_the_alert_ids_and_are_trimmed_first(self) -> None:
        alert = Alert(id=uuid.uuid4(), kind="reminder", title="t" * 160, body="b" * 120)
        alert_ids = [uuid.uuid4() for _ in range(20)]
        reminder_ids = [f"mvr-{n:032x}@20261221T134500Z" for n in range(10)]
        key = bytes(32)
        installation = uuid.uuid4()

        payload = alert_payload(
            alert, badge=0, resolved=alert_ids, resolved_reminders=reminder_ids,
            details={"place": "x" * 1200},
        )
        opened = open_payload(seal_payload(payload, key, installation), key, installation)

        assert payload["resolved"] == [str(a) for a in alert_ids] + reminder_ids
        assert opened["resolved"] == payload["resolved"][: len(opened["resolved"])]
        assert len(opened["resolved"]) < len(payload["resolved"])

    @pytest.mark.asyncio
    async def test_a_web_push_message_carries_the_kind_the_keys_and_the_life(self) -> None:
        instance = _instance()
        content = send.PushContent(
            fields=cr.push_fields(instance, instance.reminders[0]), ttl_seconds=1200,
        )
        alert = Alert(id=uuid.uuid4(), kind="reminder", title="Dentist", body="b", url="/calendar")
        post = AsyncMock(return_value=send.RelayOutcome.DELIVERED)

        with patch.object(send, "_post_webpush", post):
            await send._send_webpush(
                object(),  # type: ignore[arg-type]
                alert, PushSubscription(id=uuid.uuid4(), transport="webpush"), content,
            )

        message = post.await_args.args[2]
        assert message["kind"] == "reminder"
        assert message["tag"] == str(alert.id)
        assert {k: message[k] for k in content.fields} == dict(content.fields)
        assert post.await_args.kwargs["ttl_seconds"] == 1200

    def test_the_push_names_the_meeting_link_and_never_an_ordinary_one(self) -> None:
        with_meeting = cr.push_fields(_instance(), _instance().reminders[0])
        ordinary = _instance(description="Tickets: https://example.com/tickets", url=None)

        assert with_meeting["link"] == "https://meet.google.com/abc-defg-hij"
        assert cr.push_fields(ordinary, ordinary.reminders[0])["link"] is None
