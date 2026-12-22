"""
The rules of invitation alerts that need no database: which invitation alerts
stay live, the words a phone shows when it cannot open the push, and the
invitation envelope both phone apps open
(tests/fixtures/push_envelope_invitation_v1.json).
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

import mail_verdict.database  # noqa: F401  (imported first: alerts -> database -> alerts)
from mail_verdict.alerts import calendar_invitations as ci
from mail_verdict.api.schemas import EventOrganizerOut, InvitationItemOut
from mail_verdict.calendar.repository import event_item, mail_item
from mail_verdict.database.models import Alert, CalendarIntake
from mail_verdict.push.envelope import alert_payload, seal_bytes

_BERLIN = ZoneInfo("Europe/Berlin")
_NOW = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
_ACCOUNT = uuid.UUID("4a5b6c7d-8e9f-4a0b-9c1d-2e3f4a5b6c7d")
_EVENT = uuid.UUID("7d4e1f2a-9b3c-4d5e-8f6a-1b2c3d4e5f60")
_FIXTURE = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "push_envelope_invitation_v1.json")
    .read_text(encoding="utf-8")
)


def _item(**overrides: Any) -> InvitationItemOut:
    fields: dict[str, Any] = {
        "item": event_item(_EVENT), "kind": "needs_answer", "status": None,
        "message_id": uuid.UUID("2e6f8a1c-4b3d-4e5f-9a7b-8c9d0e1f2a3b"), "method": None,
        "uid": "planning-q1@example.com", "summary": "Quarterly planning Q1",
        "start": datetime(2026, 12, 21, 14, 30, tzinfo=UTC),
        "end": datetime(2026, 12, 21, 15, 30, tzinfo=UTC), "all_day": False,
        "old_start": None, "old_end": None,
        "organizer": EventOrganizerOut(email="mira@example.com", cn="Mira Klein"),
        "from_addr": "mira@example.com", "object_id": _EVENT, "recurrence_id": None,
        "calendar_id": uuid.UUID("6b1f0c2d-3e4a-4b5c-8d6e-7f8091a2b3c4"), "rrule": None,
        "error": None, "overlaps": [], "set_aside": False, "from_spam": False,
    }
    return InvitationItemOut(**{**fields, **overrides})


def _intake(status: str, *, method: str = "REQUEST", object_id: uuid.UUID | None = None,
            msg_key: str = "<invite@example.com>") -> CalendarIntake:
    return CalendarIntake(
        account_id=_ACCOUNT, msg_key=msg_key, status=status, method=method, object_id=object_id,
    )


def _open(intake: CalendarIntake | None, object_id: uuid.UUID | None, minute: int) -> ci.OpenAlert:
    return ci.OpenAlert(
        id=uuid.uuid4(), object_id=object_id,
        created_at=datetime(2026, 12, 21, 9, minute, tzinfo=UTC), intake=intake,
    )


class TestWhichAlertsStay:
    def test_an_invitation_in_a_calendar_stays_while_its_answer_is_owed(self) -> None:
        alert = _open(_intake("imported", object_id=_EVENT), _EVENT, 0)

        assert ci.settled([alert], {event_item(_EVENT)}) == []
        assert ci.settled([alert], set()) == [alert.id]

    def test_a_change_goes_once_it_is_applied_even_while_an_answer_is_owed_again(self) -> None:
        """Confirming a change turns its intake row `updated`; the event may
        ask for an answer again, which is not what the change announced."""
        change = _open(_intake("updated", object_id=_EVENT), _EVENT, 5)

        assert ci.settled([change], {event_item(_EVENT)}) == [change.id]

    def test_an_invitation_in_no_calendar_goes_once_imported_by_hand(self) -> None:
        intake = _intake("imported", object_id=_EVENT, msg_key="<unfiled@example.com>")
        alert = _open(intake, None, 0)

        assert ci.settled(
            [alert], {event_item(_EVENT), mail_item(_ACCOUNT, "<other@example.com>")},
        ) == [alert.id]

    def test_a_newer_invitation_about_the_same_event_replaces_the_older(self) -> None:
        invited = _open(_intake("imported", object_id=_EVENT, msg_key="<a@example.com>"), _EVENT, 0)
        changed = _open(
            _intake("pending_review", object_id=_EVENT, msg_key="<b@example.com>"), _EVENT, 5,
        )
        waiting = {event_item(_EVENT), mail_item(_ACCOUNT, "<b@example.com>")}

        assert ci.settled([changed, invited], waiting) == [invited.id]

    def test_a_guests_reply_never_notifies_as_an_invitation(self) -> None:
        assert ci.notification_for("updated", "REPLY") is None
        assert ci.own_item(None, _intake("updated", method="REPLY")) is None


class TestFallbackWords:
    @pytest.mark.parametrize(
        ("notification", "overrides", "overlap", "title", "body"),
        [
            (
                "change", {"summary": "Quarterly planning Q1",
                           "start": datetime(2026, 12, 22, 9, 0, tzinfo=UTC),
                           "end": datetime(2026, 12, 22, 10, 0, tzinfo=UTC)},
                None, "Mira Klein changed an event",
                "Quarterly planning Q1 · now Tue 22 Dec, 10:00 - 11:00",
            ),
            (
                "cancellation", {"summary": "Team wrap-up",
                                 "organizer": EventOrganizerOut(
                                     email="ada@example.com", cn="Ada Lovelace",
                                 ),
                                 "start": datetime(2026, 12, 23, 15, 0, tzinfo=UTC),
                                 "end": datetime(2026, 12, 23, 16, 0, tzinfo=UTC)},
                "Dentist", "Ada Lovelace cancelled an event",
                "Team wrap-up · Wed 23 Dec, 16:00 - 17:00",
            ),
            (
                "new", {"summary": "Offsite", "object_id": None,
                        "organizer": EventOrganizerOut(email="jonas@example.com", cn="Jonas Weber"),
                        "start": datetime(2027, 1, 7, 8, 0, tzinfo=UTC),
                        "end": datetime(2027, 1, 7, 16, 0, tzinfo=UTC)},
                None, "Jonas Weber invited you",
                "Offsite · Thu 7 Jan 2027, 09:00 - 17:00 · not in a calendar yet",
            ),
        ],
        ids=["change", "cancellation", "in-no-calendar"],
    )
    def test_the_words_name_what_happened_and_always_carry_the_date(
        self, notification: ci.Notification, overrides: dict[str, Any], overlap: str | None,
        title: str, body: str,
    ) -> None:
        assert ci.fallback_text(notification, _item(**overrides), overlap, _BERLIN, _NOW) == (
            title, body,
        )

    def test_an_organizer_without_a_name_is_named_by_address(self) -> None:
        item = _item(organizer=EventOrganizerOut(email="mira@example.com", cn=None))

        title, _ = ci.fallback_text("new", item, None, _BERLIN, _NOW)

        assert title == "mira@example.com invited you"


class TestPush:
    def test_the_invitation_envelope_is_the_shared_fixture(self) -> None:
        """Both phone apps open the fixture's bytes; the server must still
        build exactly that plaintext from the same invitation."""
        item = _item()
        alert = Alert(
            id=uuid.UUID(_FIXTURE["alert_id"]), kind="invitation", account_id=_ACCOUNT,
            message_id=item.message_id, folder_id=uuid.UUID("9f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"),
            url=f"/?message={item.message_id}",
        )
        alert.title, alert.body = ci.fallback_text("new", item, "Dentist", _BERLIN, _NOW)

        payload = alert_payload(
            alert, badge=2, resolved=[uuid.UUID(_FIXTURE["resolved_alert_id"])],
            details=ci.push_fields("new", item, "Dentist"),
        )
        plaintext = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        key = base64.b64decode(_FIXTURE["content_key_base64"])
        installation = uuid.UUID(_FIXTURE["installation_id"])

        assert plaintext == _FIXTURE["plaintext"]
        assert seal_bytes(
            plaintext.encode("utf-8"), key, installation,
            nonce=bytes.fromhex(_FIXTURE["nonce_hex"]),
        ) == _FIXTURE["blob"]

    def test_an_invitation_in_no_calendar_carries_no_event_and_no_overlap_key(self) -> None:
        fields = ci.push_fields("new", _item(object_id=None), None)

        assert "object_id" not in fields
        assert "recurrence_id" not in fields
        assert "overlap" not in fields
