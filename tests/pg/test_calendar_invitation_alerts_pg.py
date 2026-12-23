"""
Invitation mails as invitation alerts against a real database and a real
PostIMAP: which device gets the invitation and which the mail alert, which
mails raise none, and when an invitation alert is withdrawn.

A mail arrives through create_mail_alert_for_arrival on its immediate path (the
folder has no pipeline watermark), so the alert is delivered at once and its
push runs; what each device is sent is recorded in place of sending it. Every
test acts for a person of its own: the database is shared across the run.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import select, text

from mail_verdict.alerts import calendar_invitations as ci
from mail_verdict.alerts import dispatch
from mail_verdict.alerts.calendar_reminders import ReminderProducer
from mail_verdict.alerts.dispatch import create_mail_alert_for_arrival
from mail_verdict.alerts.resolve import resolve_for_messages
from mail_verdict.auth.scope import Scope
from mail_verdict.calendar import ical
from mail_verdict.calendar.repository import InvitationSetAsideRepository, event_item
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Alert, PushSubscription
from mail_verdict.database.repository import AlertRepository, PushSubscriptionRepository
from mail_verdict.postimap.actions import create_object, replace_object_data
from mail_verdict.push import send
from mail_verdict.push.relay import RelayOutcome
from mail_verdict.push.vapid import VapidKeyRepository
from mail_verdict.settings.service import SettingsService
from tests.helpers.pipeline_pg import insert_user, own_account

pytestmark = pytest.mark.asyncio

_ADDRESS = "sam@example.com"
_STAMP = "%Y%m%dT%H%M%SZ"


@dataclass
class _Person:
    user_id: uuid.UUID
    account_id: uuid.UUID
    inbox_id: uuid.UUID
    junk_id: uuid.UUID
    calendar_id: uuid.UUID
    dav_account_id: uuid.UUID
    with_invitations: uuid.UUID = field(default_factory=uuid.uuid4)
    without: uuid.UUID = field(default_factory=uuid.uuid4)


@dataclass(frozen=True)
class _Sent:
    device: uuid.UUID
    alert: Alert
    content: send.PushContent | None


@pytest.fixture()
def sent() -> Iterator[list[_Sent]]:
    """Every push a device is sent, recorded instead of sent."""
    pushes: list[_Sent] = []

    async def record(
        db: Any, vapid_repo: Any, relay: Any, alert: Alert, sub: PushSubscription,
        content: send.PushContent | None = None,
    ) -> RelayOutcome:
        pushes.append(_Sent(sub.id, alert, content))
        return RelayOutcome.DELIVERED

    with patch.object(send, "send_to_subscription", record):
        yield pushes


async def _execute(db: DatabaseConnection, sql: str, params: dict[str, Any]) -> None:
    async with db.session() as session:
        await session.execute(text(sql), params)


async def _person(db: DatabaseConnection, *, devices: bool = True) -> _Person:
    """A person with a mail account (inbox, junk, the address _ADDRESS), a
    calendar linked to that address, and two devices: one that takes
    invitations, one that does not."""
    user_id = await insert_user(db)
    person = _Person(
        user_id=user_id, account_id=uuid.uuid4(), inbox_id=uuid.uuid4(), junk_id=uuid.uuid4(),
        calendar_id=uuid.uuid4(), dav_account_id=uuid.uuid4(),
    )
    identity_id = uuid.uuid4()
    await _execute(
        db,
        "INSERT INTO accounts (id, name, imap_host, imap_port, imap_user, imap_password, "
        "is_active) VALUES (:id, :name, 'imap.example.com', 993, 'sam@example.com', "
        "'\\x00' || convert_to('pw', 'UTF8'), false)",
        {"id": person.account_id, "name": f"acct-{person.account_id}"},
    )
    await own_account(db, person.account_id, user_id)
    for folder_id, name, role in (
        (person.inbox_id, "INBOX", None), (person.junk_id, "Junk", "junk"),
    ):
        await _execute(
            db,
            "INSERT INTO folders (id, account_id, imap_name, special_use) "
            "VALUES (:id, :account_id, :name, :role)",
            {"id": folder_id, "account_id": person.account_id, "name": name, "role": role},
        )
    await _execute(
        db, "INSERT INTO identities (id, account_id, email) VALUES (:id, :account_id, :email)",
        {"id": identity_id, "account_id": person.account_id, "email": _ADDRESS},
    )
    await _execute(
        db,
        "INSERT INTO dav_accounts (id, name, url, username, password, is_active) "
        "VALUES (:id, :name, 'https://dav.example.com/', 'sam@example.com', "
        "'\\x00' || convert_to('pw', 'UTF8'), false)",
        {"id": person.dav_account_id, "name": f"dav-{person.dav_account_id}"},
    )
    await _execute(
        db, "INSERT INTO dav_account_owners (dav_account_id, user_id) VALUES (:d, :u)",
        {"d": person.dav_account_id, "u": user_id},
    )
    await _execute(
        db,
        "INSERT INTO dav_collections (id, account_id, kind, slug, display_name) "
        "VALUES (:id, :account_id, 'calendar', 'work', 'Work')",
        {"id": person.calendar_id, "account_id": person.dav_account_id},
    )
    await _execute(
        db, "INSERT INTO calendar_prefs (collection_id, identity_id) VALUES (:c, :i)",
        {"c": person.calendar_id, "i": identity_id},
    )
    if devices:
        repo = PushSubscriptionRepository(db)
        for attribute, takes_invitations in (("with_invitations", True), ("without", False)):
            device = await repo.upsert(
                user_id, endpoint=f"https://push.example/{uuid.uuid4()}", p256dh="p",
                auth="a", label=None,
            )
            if takes_invitations:
                await repo.update_prefs(device.id, invitations_enabled=True)
            setattr(person, attribute, device.id)
    return person


def _at(days: float, hour: int = 10) -> datetime:
    """`hour`:00 UTC on the day `days` from today."""
    day = (datetime.now(UTC) + timedelta(days=days)).date()
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)


def _ics(
    uid: str, *, method: str | None = None, days: float = 3, hour: int = 10,
    summary: str = "Kickoff", partstat: str = "NEEDS-ACTION", sequence: int = 0,
) -> str:
    start = _at(days, hour)
    head = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Test//EN"]
    if method is not None:
        head.append(f"METHOD:{method}")
    return "\r\n".join([
        *head, "BEGIN:VEVENT", f"UID:{uid}", "DTSTAMP:20261201T000000Z",
        f"DTSTART:{start.strftime(_STAMP)}",
        f"DTEND:{(start + timedelta(hours=1)).strftime(_STAMP)}",
        f"SUMMARY:{summary}", f"SEQUENCE:{sequence}",
        "ORGANIZER;CN=Anna Weber:mailto:anna@example.com",
        f"ATTENDEE;PARTSTAT={partstat}:mailto:{_ADDRESS}",
        "END:VEVENT", "END:VCALENDAR", "",
    ])


async def _store(db: DatabaseConnection, person: _Person, data: str) -> uuid.UUID:
    async with db.session() as session:
        obj = await create_object(
            session, dav_account_id=person.dav_account_id, collection_id=person.calendar_id,
            data=data,
        )
    return obj.id


async def _invitation_mail(
    db: DatabaseConnection, person: _Person, data: str, *, status: str,
    object_id: uuid.UUID | None = None, folder: str = "inbox", spam_verdict: bool = False,
) -> tuple[uuid.UUID, str]:
    """An invitation mail from anna@ with its calendar_intake row, as intake
    left it before the mail alert is raised: (message id, msg_key)."""
    message_id = uuid.uuid4()
    msg_key = f"<{message_id}@example.com>"
    method = next(
        (m for m in ("CANCEL", "REPLY") if f"METHOD:{m}" in data), "REQUEST",
    )
    uid = next(line[4:] for line in data.splitlines() if line.startswith("UID:"))
    await _execute(
        db,
        "INSERT INTO messages (id, account_id, folder_id, imap_uid, thread_id, message_id, "
        "subject, from_addr, received_at, size_bytes) VALUES (:id, :account_id, :folder_id, "
        ":uid, :id, :header, 'Kickoff', 'anna@example.com', now(), 1024)",
        {
            "id": message_id, "account_id": person.account_id, "header": msg_key,
            "uid": message_id.int % 2_000_000_000,
            "folder_id": person.junk_id if folder == "junk" else person.inbox_id,
        },
    )
    await _execute(
        db,
        "INSERT INTO attachments (id, message_id, filename, content_type, data) "
        "VALUES (:id, :message_id, 'invite.ics', 'text/calendar', :data)",
        {"id": uuid.uuid4(), "message_id": message_id, "data": data.encode()},
    )
    await _execute(
        db,
        "INSERT INTO calendar_intake (id, account_id, msg_key, ical_uid, method, sequence, "
        "object_id, status) VALUES (:id, :a, :k, :u, :m, 0, :o, :s)",
        {
            "id": uuid.uuid4(), "a": person.account_id, "k": msg_key, "u": uid, "m": method,
            "o": object_id, "s": status,
        },
    )
    if spam_verdict:
        await _execute(
            db,
            "INSERT INTO verdicts (mail_id, account_id, msg_key, is_spam, source) "
            "VALUES (:mail_id, :account_id, :msg_key, true, 'ai')",
            {"mail_id": message_id, "account_id": person.account_id, "msg_key": msg_key},
        )
    return message_id, msg_key


async def _arrive(
    db: DatabaseConnection, person: _Person, message_id: uuid.UUID, *, folder: str = "inbox",
) -> None:
    """The mail alert of a live arrival, delivered at once, with every push
    it causes finished."""
    settings = SettingsService(db)
    await settings.load()
    await create_mail_alert_for_arrival(
        db, None, VapidKeyRepository(db, "00" * 32), account_id=person.account_id,
        message_id=message_id, settings_service=settings,
        folder_id=person.junk_id if folder == "junk" else person.inbox_id,
    )
    while dispatch._background_push_tasks:
        await asyncio.gather(*list(dispatch._background_push_tasks))


def _to(sent: list[_Sent], device: uuid.UUID) -> list[str]:
    return [s.alert.kind for s in sent if s.device == device]


async def _invitation_rows(db: DatabaseConnection, person: _Person) -> list[Alert]:
    async with db.session() as session:
        return list((
            await session.execute(
                select(Alert)
                .where(Alert.kind == "invitation", Alert.user_id == person.user_id)
                .order_by(Alert.created_at)
            )
        ).scalars().all())


class TestWhoGetsWhat:
    async def test_the_device_that_takes_invitations_gets_one_instead_of_the_mail_alert(
        self, migrated_db: DatabaseConnection, sent: list[_Sent],
    ) -> None:
        person = await _person(migrated_db)
        uid = f"invite-{uuid.uuid4()}@example.com"
        object_id = await _store(migrated_db, person, _ics(uid, summary="Quarterly planning"))
        message_id, _ = await _invitation_mail(
            migrated_db, person, _ics(uid, method="REQUEST", summary="Quarterly planning"),
            status="imported", object_id=object_id,
        )

        await _arrive(migrated_db, person, message_id)

        assert _to(sent, person.with_invitations) == ["invitation"]
        assert _to(sent, person.without) == ["mail"]
        [push] = [s for s in sent if s.alert.kind == "invitation"]
        assert push.content is not None
        fields = dict(push.content.fields)
        assert fields["invitation"] == "new"
        assert fields["organizer"] == "Anna Weber"
        assert fields["summary"] == "Quarterly planning"
        assert fields["object_id"] == str(object_id)
        assert "overlap" not in fields
        assert push.alert.message_id == message_id
        assert push.alert.title == "Anna Weber invited you"

    async def test_a_change_and_a_cancellation_notify_as_what_they_are_with_the_overlap(
        self, migrated_db: DatabaseConnection, sent: list[_Sent],
    ) -> None:
        person = await _person(migrated_db)
        await _store(migrated_db, person, _ics(
            f"dentist-{uuid.uuid4()}", days=4, hour=9, summary="Dentist", partstat="ACCEPTED",
        ))
        uid = f"invite-{uuid.uuid4()}@example.com"
        held = await _store(migrated_db, person, _ics(uid, partstat="ACCEPTED"))
        moved, _ = await _invitation_mail(
            migrated_db, person, _ics(uid, method="REQUEST", days=4, hour=9, sequence=1),
            status="pending_review", object_id=held,
        )
        await _arrive(migrated_db, person, moved)
        cancelled, _ = await _invitation_mail(
            migrated_db, person, _ics(uid, method="CANCEL", sequence=2),
            status="pending_review", object_id=held,
        )
        await _arrive(migrated_db, person, cancelled)

        words = {
            s.alert.message_id: dict(s.content.fields) for s in sent
            if s.alert.kind == "invitation" and s.content is not None
        }
        assert words[moved]["invitation"] == "change"
        assert words[moved]["overlap"] == "Dentist"
        assert words[cancelled]["invitation"] == "cancellation"
        assert "overlap" not in words[cancelled]
        assert _to(sent, person.without) == ["mail", "mail"]

    async def test_an_invitation_in_no_calendar_carries_no_event(
        self, migrated_db: DatabaseConnection, sent: list[_Sent],
    ) -> None:
        person = await _person(migrated_db)
        message_id, _ = await _invitation_mail(
            migrated_db, person, _ics(f"invite-{uuid.uuid4()}", method="REQUEST"),
            status="unlinked",
        )

        await _arrive(migrated_db, person, message_id)

        [push] = [s for s in sent if s.device == person.with_invitations]
        assert push.alert.kind == "invitation"
        assert push.content is not None
        assert push.content.fields["invitation"] == "new"
        assert "object_id" not in push.content.fields
        assert push.alert.body is not None and push.alert.body.endswith("not in a calendar yet")

    async def test_a_guests_reply_raises_only_the_mail_alert(
        self, migrated_db: DatabaseConnection, sent: list[_Sent],
    ) -> None:
        person = await _person(migrated_db)
        uid = f"invite-{uuid.uuid4()}@example.com"
        object_id = await _store(migrated_db, person, _ics(uid, partstat="ACCEPTED"))
        message_id, _ = await _invitation_mail(
            migrated_db, person, _ics(uid, method="REPLY"), status="updated",
            object_id=object_id,
        )

        await _arrive(migrated_db, person, message_id)

        assert _to(sent, person.with_invitations) == ["mail"]
        assert _to(sent, person.without) == ["mail"]
        assert await _invitation_rows(migrated_db, person) == []

    async def test_an_ordinary_mail_reaches_every_device_as_it_always_did(
        self, migrated_db: DatabaseConnection, sent: list[_Sent],
    ) -> None:
        person = await _person(migrated_db)
        message_id = uuid.uuid4()
        await _execute(
            migrated_db,
            "INSERT INTO messages (id, account_id, folder_id, imap_uid, thread_id, message_id, "
            "subject, from_addr, received_at) VALUES (:id, :a, :f, :uid, :id, :h, 'Hello', "
            "'anna@example.com', now())",
            {
                "id": message_id, "a": person.account_id, "f": person.inbox_id,
                "uid": message_id.int % 2_000_000_000, "h": f"<{message_id}@example.com>",
            },
        )

        await _arrive(migrated_db, person, message_id)

        assert _to(sent, person.with_invitations) == ["mail"]
        assert _to(sent, person.without) == ["mail"]

    async def test_a_person_without_a_device_that_takes_invitations_gets_no_row(
        self, migrated_db: DatabaseConnection, sent: list[_Sent],
    ) -> None:
        """Every device in use before phones could turn invitations on."""
        person = await _person(migrated_db)
        await PushSubscriptionRepository(migrated_db).update_prefs(
            person.with_invitations, invitations_enabled=False,
        )
        uid = f"invite-{uuid.uuid4()}@example.com"
        object_id = await _store(migrated_db, person, _ics(uid))
        message_id, _ = await _invitation_mail(
            migrated_db, person, _ics(uid, method="REQUEST"), status="imported",
            object_id=object_id,
        )

        await _arrive(migrated_db, person, message_id)

        assert _to(sent, person.with_invitations) == ["mail"]
        assert _to(sent, person.without) == ["mail"]
        assert await _invitation_rows(migrated_db, person) == []

    @pytest.mark.parametrize("where", ["junk", "spam_verdict"])
    async def test_an_invitation_from_spam_raises_none_although_its_event_was_imported(
        self, migrated_db: DatabaseConnection, sent: list[_Sent], where: str,
    ) -> None:
        person = await _person(migrated_db)
        uid = f"invite-{uuid.uuid4()}@example.com"
        object_id = await _store(migrated_db, person, _ics(uid))
        folder = "junk" if where == "junk" else "inbox"
        message_id, _ = await _invitation_mail(
            migrated_db, person, _ics(uid, method="REQUEST"), status="imported",
            object_id=object_id, folder=folder, spam_verdict=where == "spam_verdict",
        )

        await _arrive(migrated_db, person, message_id, folder=folder)

        assert await _invitation_rows(migrated_db, person) == []
        # The mail alert as before: nobody for Junk (outside every device's
        # default folders), every device for a mail left in the inbox.
        expected = [] if where == "junk" else ["mail"]
        assert _to(sent, person.with_invitations) == expected
        assert _to(sent, person.without) == expected

    async def test_many_invitation_mails_send_each_device_one_push_per_mail(
        self, migrated_db: DatabaseConnection, sent: list[_Sent],
    ) -> None:
        """The relay allows a device 60 alerts an hour: an invitation never
        adds a push to the mail alert's."""
        person = await _person(migrated_db)
        for _ in range(4):
            uid = f"invite-{uuid.uuid4()}@example.com"
            object_id = await _store(migrated_db, person, _ics(uid))
            message_id, _ = await _invitation_mail(
                migrated_db, person, _ics(uid, method="REQUEST"), status="imported",
                object_id=object_id,
            )
            await _arrive(migrated_db, person, message_id)

        assert _to(sent, person.with_invitations) == ["invitation"] * 4
        assert _to(sent, person.without) == ["mail"] * 4


class TestOutOfTheBell:
    async def test_the_bell_and_badge_never_count_it_while_the_lookup_answers_for_it(
        self, migrated_db: DatabaseConnection, sent: list[_Sent],
    ) -> None:
        person = await _person(migrated_db)
        uid = f"invite-{uuid.uuid4()}@example.com"
        object_id = await _store(migrated_db, person, _ics(uid))
        message_id, _ = await _invitation_mail(
            migrated_db, person, _ics(uid, method="REQUEST"), status="imported",
            object_id=object_id,
        )
        scope = await Scope.for_user(migrated_db, person.user_id)
        alerts = AlertRepository(migrated_db)
        counts_before = await alerts.unseen_counts_by_kind(scope)

        await _arrive(migrated_db, person, message_id)

        [row] = await _invitation_rows(migrated_db, person)
        assert [a.kind for a in await alerts.list_recent(scope)] == ["mail"]
        counts = await alerts.unseen_counts_by_kind(scope)
        assert counts.get("invitation", 0) == counts_before.get("invitation", 0) == 0
        assert [a.id for a in await alerts.lookup(scope, [row.id])] == [row.id]


class TestWithdrawn:
    async def _raised(
        self, db: DatabaseConnection, person: _Person,
    ) -> tuple[Alert, uuid.UUID, uuid.UUID, str]:
        uid = f"invite-{uuid.uuid4()}@example.com"
        object_id = await _store(db, person, _ics(uid))
        message_id, msg_key = await _invitation_mail(
            db, person, _ics(uid, method="REQUEST"), status="imported", object_id=object_id,
        )
        await _arrive(db, person, message_id)
        [row] = await _invitation_rows(db, person)
        assert row.dismissed_at is None
        return row, object_id, message_id, msg_key

    async def _withdrawn(self, db: DatabaseConnection, person: _Person, row: Alert) -> None:
        """Dismissed, and in what the person's next push asks every device
        to withdraw."""
        async with db.session() as session:
            assert (await session.get(Alert, row.id)).dismissed_at is not None  # type: ignore[union-attr]
        scope = await Scope.for_user(db, person.user_id)
        resolved = await AlertRepository(db).recently_resolved(
            scope, kinds=("invitation",), limit=20, within=timedelta(hours=1),
        )
        assert row.id in resolved

    async def test_it_stays_while_nothing_changed(
        self, migrated_db: DatabaseConnection, sent: list[_Sent],
    ) -> None:
        person = await _person(migrated_db)
        row, *_ = await self._raised(migrated_db, person)

        assert await ci.settle_user(migrated_db, person.user_id) == []

    async def test_answering_on_any_device_withdraws_it(
        self, migrated_db: DatabaseConnection, sent: list[_Sent],
    ) -> None:
        person = await _person(migrated_db)
        row, object_id, *_ = await self._raised(migrated_db, person)
        async with migrated_db.session() as session:
            data = (
                await session.execute(text("SELECT data FROM dav_objects WHERE id = :id"),
                                      {"id": object_id})
            ).scalar_one()
            await replace_object_data(
                session, object_id, ical.set_partstat(data, _ADDRESS, "ACCEPTED"),
            )

        assert await ci.settle_user(migrated_db, person.user_id) == [row.id]
        await self._withdrawn(migrated_db, person, row)

    async def test_setting_it_aside_withdraws_it(
        self, migrated_db: DatabaseConnection, sent: list[_Sent],
    ) -> None:
        person = await _person(migrated_db)
        row, object_id, *_ = await self._raised(migrated_db, person)
        await InvitationSetAsideRepository(migrated_db).set(
            person.user_id, [event_item(object_id)], set_aside=True,
        )

        assert await ci.settle_user(migrated_db, person.user_id) == [row.id]
        await self._withdrawn(migrated_db, person, row)

    async def test_reading_its_mail_withdraws_it(
        self, migrated_db: DatabaseConnection, sent: list[_Sent],
    ) -> None:
        person = await _person(migrated_db)
        row, _, message_id, _ = await self._raised(migrated_db, person)
        async with migrated_db.session() as session:
            await session.execute(
                text("UPDATE messages SET is_seen = true WHERE id = :id"), {"id": message_id},
            )
            resolved = await resolve_for_messages(session, [message_id])

        assert row.id in resolved
        await self._withdrawn(migrated_db, person, row)

    async def test_applying_a_change_withdraws_it(
        self, migrated_db: DatabaseConnection, sent: list[_Sent],
    ) -> None:
        person = await _person(migrated_db)
        uid = f"invite-{uuid.uuid4()}@example.com"
        held = await _store(migrated_db, person, _ics(uid, partstat="ACCEPTED"))
        message_id, msg_key = await _invitation_mail(
            migrated_db, person, _ics(uid, method="REQUEST", days=5, sequence=1),
            status="pending_review", object_id=held,
        )
        await _arrive(migrated_db, person, message_id)
        [row] = await _invitation_rows(migrated_db, person)
        # What confirming it does (api/invitations.py's import): the event
        # takes the change, the intake row says so.
        async with migrated_db.session() as session:
            await replace_object_data(
                session, held, _ics(uid, days=5, sequence=1, partstat="NEEDS-ACTION"),
            )
            await session.execute(
                text("UPDATE calendar_intake SET status = 'updated' "
                     "WHERE account_id = :a AND msg_key = :k"),
                {"a": person.account_id, "k": msg_key},
            )

        assert await ci.settle_user(migrated_db, person.user_id) == [row.id]
        await self._withdrawn(migrated_db, person, row)

    async def test_a_change_arriving_while_the_invitation_is_shown_replaces_it(
        self, migrated_db: DatabaseConnection, sent: list[_Sent],
    ) -> None:
        person = await _person(migrated_db)
        invited, object_id, *_ = await self._raised(migrated_db, person)
        uid = next(
            line[4:] for line in (await _object_data(migrated_db, object_id)).splitlines()
            if line.startswith("UID:")
        )
        changed, _ = await _invitation_mail(
            migrated_db, person, _ics(uid, method="REQUEST", days=6, sequence=1),
            status="pending_review", object_id=object_id,
        )

        await _arrive(migrated_db, person, changed)

        rows = await _invitation_rows(migrated_db, person)
        assert [r.message_id for r in rows if r.dismissed_at is None] == [changed]
        await self._withdrawn(migrated_db, person, invited)
        assert await ci.settle_user(migrated_db, person.user_id) == []
        assert _to(sent, person.with_invitations) == ["invitation", "invitation"]

    async def test_a_calendar_change_settles_it_through_the_reminder_producer(
        self, migrated_db: DatabaseConnection, sent: list[_Sent],
    ) -> None:
        """What server.py does for a DAV object event: the owner is noted and
        the producer's next pass settles their invitation alerts."""
        person = await _person(migrated_db)
        row, object_id, *_ = await self._raised(migrated_db, person)
        await InvitationSetAsideRepository(migrated_db).set(
            person.user_id, [event_item(object_id)], set_aside=True,
        )
        producer = ReminderProducer(migrated_db, None, sweep_interval_seconds=60, lead_days=14)
        # Only the noted person: a sweep would reach every person in the
        # shared database.
        producer._sweep_due = False

        await producer.note_dav_account(person.dav_account_id, object_id)
        assert await producer.run_once()

        await self._withdrawn(migrated_db, person, row)
        assert person.user_id not in await ci.people_with_open_alerts(migrated_db)


async def _object_data(db: DatabaseConnection, object_id: uuid.UUID) -> str:
    async with db.session() as session:
        return str((
            await session.execute(
                text("SELECT data FROM dav_objects WHERE id = :id"), {"id": object_id},
            )
        ).scalar_one())
