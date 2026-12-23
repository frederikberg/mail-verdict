"""
Calendar reminders as alerts against a real database and a real PostIMAP:
the rows follow what the events API says each occurrence's reminders are, a
due row is delivered once at its time, and a row is withdrawn when its event
moves, is declined or ends. Every clock is fixed and passed in.

Every test acts for a person of its own: the database is shared across the
run. The delivery pass claims every due reminder row in the table, so each
test reads only the deliveries of its own person's rows.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, text

from mail_verdict.alerts import calendar_reminders as cr
from mail_verdict.api.calendar_events import list_events
from mail_verdict.api.invitations import import_invitation
from mail_verdict.api.schemas import EventInstanceOut, ImportInvitationRequest
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Alert, DavObject, Identity
from mail_verdict.database.repository import PushSubscriptionRepository
from mail_verdict.postimap.actions import delete_object, replace_object_data
from mail_verdict.push.send import PushContent
from tests.helpers.pipeline_pg import insert_user, own_account

_LEAD_DAYS = 14


@dataclass
class _Person:
    user_id: uuid.UUID
    dav_account_id: uuid.UUID
    calendar_id: uuid.UUID


@pytest.fixture()
def delivered() -> Iterator[AsyncMock]:
    """What the delivery pass hands to the existing delivery, recorded
    instead of sent."""
    with patch.object(cr, "deliver_alert", AsyncMock()) as deliver:
        yield deliver


async def _person(
    db: DatabaseConnection, *, zone: str | None = None, reminder_device: bool = True,
) -> _Person:
    """A person owning one calendar, with a device that takes reminders."""
    user_id = await insert_user(db)
    dav_account_id, calendar_id = uuid.uuid4(), uuid.uuid4()
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO dav_accounts (id, name, url, username, password) "
                "VALUES (:id, :name, 'https://dav.example.com/', 'user@example.com', "
                "'\\x00' || convert_to('pw', 'UTF8'))"
            ),
            {"id": dav_account_id, "name": f"dav-{dav_account_id}"},
        )
        await session.execute(
            text("INSERT INTO dav_account_owners (dav_account_id, user_id) VALUES (:d, :u)"),
            {"d": dav_account_id, "u": user_id},
        )
        await session.execute(
            text(
                "INSERT INTO dav_collections (id, account_id, kind, slug, display_name) "
                "VALUES (:id, :account_id, 'calendar', 'home', 'Home')"
            ),
            {"id": calendar_id, "account_id": dav_account_id},
        )
    repo = PushSubscriptionRepository(db)
    device = await repo.upsert(
        user_id, endpoint=f"https://push.example/{uuid.uuid4()}", p256dh="p", auth="a",
        label=None, time_zone=zone,
    )
    if reminder_device:
        await repo.update_prefs(device.id, reminders_enabled=True)
    return _Person(user_id, dav_account_id, calendar_id)


def _ics(
    *, uid: str, start: str, end: str, trigger: str = "-PT15M", extra: str = "",
) -> str:
    """An event as a DAV server hands it over. `start`/`end` are iCalendar
    property tails (`:20261221T140000Z`, `;TZID=Europe/Berlin:...`,
    `;VALUE=DATE:20261224`)."""
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        f"UID:{uid}\r\nDTSTAMP:20261201T000000Z\r\nDTSTART{start}\r\nDTEND{end}\r\n"
        f"SUMMARY:Dentist\r\nLOCATION:Praxis Dr. Weber\r\n{extra}"
        "BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:Reminder\r\n"
        f"TRIGGER:{trigger}\r\nEND:VALARM\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )


async def _store(
    db: DatabaseConnection, person: _Person, data: str, object_id: uuid.UUID | None = None,
) -> uuid.UUID:
    async with db.session() as session:
        obj = DavObject(
            id=object_id or uuid.uuid4(), account_id=person.dav_account_id,
            collection_id=person.calendar_id, data=data,
        )
        session.add(obj)
        await session.flush()
        return obj.id


async def _replace(db: DatabaseConnection, object_id: uuid.UUID, data: str) -> None:
    async with db.session() as session:
        assert await replace_object_data(session, object_id, data) == 1


async def _rows(db: DatabaseConnection, person: _Person) -> list[Alert]:
    async with db.session() as session:
        stmt = (
            select(Alert)
            .where(Alert.kind == "reminder", Alert.user_id == person.user_id)
            .order_by(Alert.deliver_at)
        )
        return list((await session.execute(stmt)).scalars().all())


async def _sync(db: DatabaseConnection, person: _Person, now: datetime) -> cr.SyncResult:
    result = await cr.sync_user(db, person.user_id, now, lead_days=_LEAD_DAYS)
    assert result is not None, "the events could not be read"
    return result


async def _deliver(
    db: DatabaseConnection, person: _Person, now: datetime, delivered: AsyncMock,
) -> list[tuple[Alert, PushContent]]:
    """Run one delivery pass; the person's own deliveries of it."""
    delivered.reset_mock()
    await cr.deliver_due_once(db, None, None, now)
    calls = [(c.args[3], c.args[4]) for c in delivered.await_args_list]
    return [(alert, content) for alert, content in calls if alert.user_id == person.user_id]


def _utc(text_value: str) -> datetime:
    return datetime.fromisoformat(text_value).astimezone(UTC)


pytestmark = pytest.mark.asyncio


class TestRowsFollowTheCalendar:
    async def test_a_row_is_named_by_the_reminder_id_every_client_reads(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """The dentist of tests/fixtures/reminder_ids.json, at its object id."""
        person = await _person(migrated_db)
        await _store(
            migrated_db, person,
            _ics(uid="dentist-fixture", start=":20261221T140000Z", end=":20261221T144500Z"),
            object_id=uuid.UUID("3f2b8c1e-5d4a-4e6f-9a7b-0c1d2e3f4a5b"),
        )

        await _sync(migrated_db, person, _utc("2026-12-21T12:00:00+00:00"))

        [row] = await _rows(migrated_db, person)
        assert row.dedupe_key == "reminder:mvr-dc1940549fe3a6590e14f85ab6b62b35@20261221T134500Z"
        assert row.deliver_at == _utc("2026-12-21T13:45:00+00:00")
        assert row.delivered_at is None

    async def test_a_series_over_the_change_to_summer_time_reminds_at_each_local_time(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        person = await _person(migrated_db)
        await _store(
            migrated_db, person,
            _ics(
                uid=f"standup-{uuid.uuid4()}", start=";TZID=Europe/Berlin:20270322T090000",
                end=";TZID=Europe/Berlin:20270322T093000", extra="RRULE:FREQ=WEEKLY;COUNT=3\r\n",
            ),
        )

        await _sync(migrated_db, person, _utc("2027-03-21T09:00:00+00:00"))
        winter = [r.deliver_at for r in await _rows(migrated_db, person)]
        await _sync(migrated_db, person, _utc("2027-03-28T09:00:00+00:00"))
        summer = [r.deliver_at for r in await _rows(migrated_db, person)]

        # 08:45 Berlin time on both Mondays, an hour apart in UTC.
        assert winter == [_utc("2027-03-22T07:45:00+00:00")]
        assert summer == [_utc("2027-03-29T06:45:00+00:00")]

    async def test_an_all_day_reminder_fires_on_the_day_in_the_zone_the_phone_reported(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        person = await _person(migrated_db, zone="Europe/Berlin")
        await _store(
            migrated_db, person,
            _ics(
                uid=f"eve-{uuid.uuid4()}", start=";VALUE=DATE:20261224",
                end=";VALUE=DATE:20261225", trigger="PT9H",
            ),
        )

        await _sync(migrated_db, person, _utc("2026-12-23T10:00:00+00:00"))

        [row] = await _rows(migrated_db, person)
        assert row.deliver_at == _utc("2026-12-24T08:00:00+00:00")
        assert row.body == "Thu 24 Dec, all day · Praxis Dr. Weber"

    async def test_a_moved_event_reminds_again_after_its_old_reminder_fired(
        self, migrated_db: DatabaseConnection, delivered: AsyncMock,
    ) -> None:
        """Dentist 15:00 Berlin reminded at 14:45; at 14:50 it moves to 17:00."""
        person = await _person(migrated_db)
        uid = f"dentist-{uuid.uuid4()}"
        object_id = await _store(
            migrated_db, person, _ics(uid=uid, start=":20261221T140000Z", end=":20261221T144500Z"),
        )
        await _sync(migrated_db, person, _utc("2026-12-21T13:30:00+00:00"))
        [(fired, _content)] = await _deliver(
            migrated_db, person, _utc("2026-12-21T13:45:05+00:00"), delivered,
        )

        await _replace(
            migrated_db, object_id,
            _ics(uid=uid, start=":20261221T160000Z", end=":20261221T164500Z"),
        )
        result = await _sync(migrated_db, person, _utc("2026-12-21T13:50:00+00:00"))

        old, new = await _rows(migrated_db, person)
        assert result.dismissed == [fired.id]
        assert (old.id, old.dismissed_at is not None) == (fired.id, True)
        assert new.deliver_at == _utc("2026-12-21T15:45:00+00:00")
        assert new.dedupe_key.endswith("@20261221T154500Z")
        assert new.dismissed_at is None
        assert result.touched_changed is False  # no change was named by a caller

    async def test_declined_the_reminder_goes_and_accepted_it_comes_back(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        person = await _person(migrated_db)
        await _link_identity(migrated_db, person, "sam@example.com")
        uid = f"kickoff-{uuid.uuid4()}"

        def invitation(partstat: str) -> str:
            return _ics(
                uid=uid, start=":20261221T140000Z", end=":20261221T150000Z",
                extra=(
                    "ORGANIZER:mailto:anna@example.com\r\n"
                    f"ATTENDEE;PARTSTAT={partstat}:mailto:sam@example.com\r\n"
                ),
            )

        object_id = await _store(migrated_db, person, invitation("ACCEPTED"))
        now = _utc("2026-12-21T10:00:00+00:00")
        await _sync(migrated_db, person, now)
        [before] = await _rows(migrated_db, person)

        await _replace(migrated_db, object_id, invitation("DECLINED"))
        await _sync(migrated_db, person, now)
        declined = await _rows(migrated_db, person)

        await _replace(migrated_db, object_id, invitation("ACCEPTED"))
        await _sync(migrated_db, person, now)
        [after] = await _rows(migrated_db, person)

        assert declined == []
        assert after.dedupe_key == before.dedupe_key

    @pytest.mark.parametrize(
        ("added", "has_row"),
        [("13:44:30", True), ("13:45:30", True), ("13:46:30", False)],
        ids=["half-a-minute-before", "half-a-minute-after", "a-minute-and-a-half-after"],
    )
    async def test_a_reminder_added_late_is_sent_only_within_a_minute_of_its_time(
        self, migrated_db: DatabaseConnection, added: str, has_row: bool,
    ) -> None:
        person = await _person(migrated_db)
        await _store(
            migrated_db, person,
            _ics(uid=f"late-{uuid.uuid4()}", start=":20261221T140000Z", end=":20261221T144500Z"),
        )

        await _sync(migrated_db, person, _utc(f"2026-12-21T{added}+00:00"))

        assert bool(await _rows(migrated_db, person)) is has_row

    async def test_a_deleted_event_takes_its_pending_reminder_with_it(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        person = await _person(migrated_db)
        object_id = await _store(
            migrated_db, person,
            _ics(uid=f"gone-{uuid.uuid4()}", start=":20261221T140000Z", end=":20261221T144500Z"),
        )
        now = _utc("2026-12-21T10:00:00+00:00")
        await _sync(migrated_db, person, now)
        [pending] = await _rows(migrated_db, person)
        async with migrated_db.session() as session:
            await delete_object(session, object_id)

        result = await cr.sync_user(
            migrated_db, person.user_id, now, lead_days=_LEAD_DAYS,
            changed_objects=frozenset({object_id}),
        )

        assert result is not None
        assert result.deleted == [pending.id]
        assert result.touched_changed is True
        assert await _rows(migrated_db, person) == []

    async def test_a_person_without_a_device_for_reminders_gets_no_rows(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        person = await _person(migrated_db, reminder_device=False)
        await _store(
            migrated_db, person,
            _ics(uid=f"quiet-{uuid.uuid4()}", start=":20261221T140000Z", end=":20261221T144500Z"),
        )

        await _sync(migrated_db, person, _utc("2026-12-21T10:00:00+00:00"))

        assert await _rows(migrated_db, person) == []


class TestDelivery:
    async def test_a_due_reminder_leaves_once_with_the_events_keys_under_two_workers(
        self, migrated_db: DatabaseConnection, delivered: AsyncMock,
    ) -> None:
        person = await _person(migrated_db, zone="Europe/Berlin")
        await _store(
            migrated_db, person,
            _ics(uid=f"once-{uuid.uuid4()}", start=":20261221T140000Z", end=":20261221T144500Z"),
        )
        await _sync(migrated_db, person, _utc("2026-12-21T13:00:00+00:00"))
        now = _utc("2026-12-21T13:45:04+00:00")

        await asyncio.gather(
            cr.deliver_due_once(migrated_db, None, None, now),
            cr.deliver_due_once(migrated_db, None, None, now),
        )

        mine = [c for c in delivered.await_args_list if c.args[3].user_id == person.user_id]
        assert len(mine) == 1
        alert, content = mine[0].args[3], mine[0].args[4]
        assert alert.delivered_at == now
        assert alert.body == "Mon 21 Dec, 15:00 - 15:45 · Praxis Dr. Weber"
        assert content.ttl_seconds == 1196
        assert content.fields["reminder_id"] == alert.dedupe_key.removeprefix("reminder:")
        assert content.fields["fires_at"] == "2026-12-21T13:45:00Z"
        assert content.fields["place"] == "Praxis Dr. Weber"
        assert await _deliver(migrated_db, person, now + timedelta(seconds=10), delivered) == []

    async def test_after_a_restart_an_overdue_reminder_leaves_while_its_push_would_live(
        self, migrated_db: DatabaseConnection, delivered: AsyncMock,
    ) -> None:
        """Due 15 minutes before the start, a push lives until 5 minutes after
        it. The server was down over the reminder's time and comes back 3
        minutes after one event's start and 6 minutes after the other's."""
        early, late = await _person(migrated_db), await _person(migrated_db)
        for person, hour in ((early, "14"), (late, "16")):
            await _store(
                migrated_db, person,
                _ics(
                    uid=f"down-{uuid.uuid4()}", start=f":20261221T{hour}0000Z",
                    end=f":20261221T{hour}4500Z",
                ),
            )
            await _sync(migrated_db, person, _utc("2026-12-21T13:00:00+00:00"))

        sent_early = await _deliver(
            migrated_db, early, _utc("2026-12-21T14:03:00+00:00"), delivered,
        )
        sent_late = await _deliver(
            migrated_db, late, _utc("2026-12-21T16:06:00+00:00"), delivered,
        )

        assert [content.ttl_seconds for _alert, content in sent_early] == [300]
        assert sent_late == []
        assert await _rows(migrated_db, late) == []

    async def test_a_reminder_switched_off_since_its_row_was_written_is_not_sent(
        self, migrated_db: DatabaseConnection, delivered: AsyncMock,
    ) -> None:
        person = await _person(migrated_db)
        await _store(
            migrated_db, person,
            _ics(uid=f"off-{uuid.uuid4()}", start=":20261221T140000Z", end=":20261221T144500Z"),
        )
        await _sync(migrated_db, person, _utc("2026-12-21T13:00:00+00:00"))
        async with migrated_db.session() as session:
            await session.execute(
                text(
                    "INSERT INTO calendar_prefs (collection_id, notify_reminders) "
                    "VALUES (:c, false)"
                ),
                {"c": person.calendar_id},
            )

        sent = await _deliver(migrated_db, person, _utc("2026-12-21T13:45:02+00:00"), delivered)

        assert sent == []
        assert await _rows(migrated_db, person) == []

    async def test_a_delivered_reminder_is_withdrawn_when_its_event_ends(
        self, migrated_db: DatabaseConnection, delivered: AsyncMock,
    ) -> None:
        person = await _person(migrated_db)
        await _store(
            migrated_db, person,
            _ics(uid=f"ends-{uuid.uuid4()}", start=":20261221T140000Z", end=":20261221T144500Z"),
        )
        await _sync(migrated_db, person, _utc("2026-12-21T13:00:00+00:00"))
        [(alert, _content)] = await _deliver(
            migrated_db, person, _utc("2026-12-21T13:45:01+00:00"), delivered,
        )

        before_end = await _sync(migrated_db, person, _utc("2026-12-21T14:44:00+00:00"))
        at_end = await _sync(migrated_db, person, _utc("2026-12-21T14:45:30+00:00"))

        assert before_end.dismissed == []
        assert at_end.dismissed == [alert.id]
        [row] = await _rows(migrated_db, person)
        assert row.dismissed_at is not None


async def _link_identity(db: DatabaseConnection, person: _Person, email: str) -> None:
    """Give the person a mail identity and link their calendar to it, so
    the events API knows their own answer."""
    account_id, identity_id = uuid.uuid4(), uuid.uuid4()
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO accounts (id, name, imap_host, imap_port, imap_user, imap_password, "
                "is_active) VALUES (:id, :name, 'imap.example.com', 993, :email, "
                "'\\x00' || convert_to('pw', 'UTF8'), false)"
            ),
            {"id": account_id, "name": f"acct-{account_id}", "email": email},
        )
        session.add(Identity(id=identity_id, account_id=account_id, email=email))
        await session.flush()
        await session.execute(
            text("INSERT INTO calendar_prefs (collection_id, identity_id) VALUES (:c, :i)"),
            {"c": person.calendar_id, "i": identity_id},
        )
    await own_account(db, account_id, person.user_id)


class TestProducer:
    async def test_a_pass_brings_the_reminders_of_a_noted_person_up_to_date(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """The one test on the real clock: the producer's pass reads it."""
        person = await _person(migrated_db)
        start = (datetime.now(UTC) + timedelta(hours=3)).replace(microsecond=0)
        end = start + timedelta(minutes=30)
        await _store(
            migrated_db, person,
            _ics(
                uid=f"noted-{uuid.uuid4()}", start=f":{start:%Y%m%dT%H%M%SZ}",
                end=f":{end:%Y%m%dT%H%M%SZ}",
            ),
        )
        producer = cr.ReminderProducer(
            migrated_db, None, sweep_interval_seconds=60, lead_days=_LEAD_DAYS,
        )

        producer.note_user(person.user_id)
        assert await producer.run_once() is True

        assert [r.deliver_at for r in await _rows(migrated_db, person)] == [
            start - timedelta(minutes=15),
        ]


@dataclass
class _Mailbox:
    account_id: uuid.UUID
    inbox_id: uuid.UUID
    junk_id: uuid.UUID


async def _mailbox(db: DatabaseConnection, person: _Person) -> _Mailbox:
    """A mail account of the person's (sam@example.com, an inbox and a junk
    folder) their calendar is linked to, so the events API knows their own
    answer and their invitation mails are theirs."""
    box = _Mailbox(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO accounts (id, name, imap_host, imap_port, imap_user, imap_password, "
                "is_active) VALUES (:id, :name, 'imap.example.com', 993, 'sam@example.com', "
                "'\\x00' || convert_to('pw', 'UTF8'), false)"
            ),
            {"id": box.account_id, "name": f"acct-{box.account_id}"},
        )
        for folder_id, name, role in ((box.inbox_id, "INBOX", None), (box.junk_id, "Junk", "junk")):
            await session.execute(
                text(
                    "INSERT INTO folders (id, account_id, imap_name, special_use) "
                    "VALUES (:id, :account_id, :name, :role)"
                ),
                {"id": folder_id, "account_id": box.account_id, "name": name, "role": role},
            )
        identity_id = uuid.uuid4()
        session.add(Identity(id=identity_id, account_id=box.account_id, email="sam@example.com"))
        await session.flush()
        await session.execute(
            text("INSERT INTO calendar_prefs (collection_id, identity_id) VALUES (:c, :i)"),
            {"c": person.calendar_id, "i": identity_id},
        )
    await own_account(db, box.account_id, person.user_id)
    return box


async def _store_meeting(db: DatabaseConnection, person: _Person, uid: str) -> uuid.UUID:
    """The meeting stored with its parsed UID, which a DAV server's sync
    would fill in and confirming a mail looks the event up by."""
    object_id = await _store(db, person, _meeting(uid))
    async with db.session() as session:
        await session.execute(
            text("UPDATE dav_objects SET uid = :uid WHERE id = :id"), {"uid": uid, "id": object_id},
        )
    return object_id


def _meeting(uid: str, *, sequence: int = 0, status: str | None = None) -> str:
    """Anna's meeting the person accepted: 14:00-15:00 UTC on 21 December,
    with their reminder 15 minutes before."""
    return _ics(
        uid=uid, start=":20261221T140000Z", end=":20261221T150000Z",
        extra=(
            "ORGANIZER;CN=Anna Weber:mailto:anna@example.com\r\n"
            "ATTENDEE;PARTSTAT=ACCEPTED:mailto:sam@example.com\r\n"
            f"SEQUENCE:{sequence}\r\n" + (f"STATUS:{status}\r\n" if status else "")
        ),
    )


async def _organizer_mail(
    db: DatabaseConnection, person: _Person, box: _Mailbox, object_id: uuid.UUID, uid: str,
    *, method: str, folder: str = "inbox",
) -> uuid.UUID:
    """Anna's mail changing (REQUEST, to 16:00) or cancelling the meeting,
    taken in and held for the person to confirm, as calendar/intake.py
    leaves it: the message id."""
    vevent = (
        f"BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:20261220T090000Z\r\nSEQUENCE:1\r\n"
        + (
            "DTSTART:20261221T140000Z\r\nDTEND:20261221T150000Z\r\nSTATUS:CANCELLED\r\n"
            if method == "CANCEL"
            else "DTSTART:20261221T160000Z\r\nDTEND:20261221T170000Z\r\nSUMMARY:Dentist\r\n"
        )
        + "ORGANIZER;CN=Anna Weber:mailto:anna@example.com\r\n"
        "ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:sam@example.com\r\nEND:VEVENT\r\n"
    )
    data = f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nMETHOD:{method}\r\n{vevent}END:VCALENDAR\r\n"
    message_id = uuid.uuid4()
    header = f"<{message_id}@example.com>"
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO messages (id, account_id, folder_id, imap_uid, thread_id, "
                "message_id, subject, from_addr, received_at, size_bytes) VALUES "
                "(:id, :account_id, :folder_id, :imap_uid, :id, :header, 'Dentist', "
                "'anna@example.com', now(), 1024)"
            ),
            {
                "id": message_id, "account_id": box.account_id, "header": header,
                "imap_uid": message_id.int % 2_000_000_000,
                "folder_id": box.junk_id if folder == "junk" else box.inbox_id,
            },
        )
        await session.execute(
            text(
                "INSERT INTO attachments (id, message_id, filename, content_type, data) "
                "VALUES (:id, :message_id, 'invite.ics', 'text/calendar', :data)"
            ),
            {"id": uuid.uuid4(), "message_id": message_id, "data": data.encode()},
        )
        await session.execute(
            text(
                "INSERT INTO calendar_intake (id, account_id, msg_key, ical_uid, method, "
                "sequence, dav_account_id, collection_id, object_id, status) VALUES "
                "(:id, :a, :k, :u, :m, 1, :d, :c, :o, 'pending_review')"
            ),
            {
                "id": uuid.uuid4(), "a": box.account_id, "k": header, "u": uid, "m": method,
                "d": person.dav_account_id, "c": person.calendar_id, "o": object_id,
            },
        )
    return message_id


async def _listed(
    db: DatabaseConnection, person: _Person, object_id: uuid.UUID,
) -> EventInstanceOut:
    """The occurrence as GET /calendar/events lists it to the person."""
    scope = await Scope.for_user(db, person.user_id)
    listed = await list_events(
        None, None, None, scope, start=date(2026, 12, 21), end=date(2026, 12, 22),
    )
    [instance] = [e for e in listed.events if e.object_id == object_id]
    return instance


class TestHeldByMail:
    """An organizer's change or cancellation that came by mail is held until
    the person confirms it."""

    async def test_a_held_cancellation_stops_the_reminder_and_confirming_it_keeps_it_stopped(
        self, migrated_db: DatabaseConnection, delivered: AsyncMock,
    ) -> None:
        person = await _person(migrated_db)
        box = await _mailbox(migrated_db, person)
        uid = f"wrap-up-{uuid.uuid4()}"
        object_id = await _store_meeting(migrated_db, person, uid)
        now = _utc("2026-12-21T09:00:00+00:00")
        await _sync(migrated_db, person, now)
        [_written] = await _rows(migrated_db, person)

        message_id = await _organizer_mail(
            migrated_db, person, box, object_id, uid, method="CANCEL",
        )
        held = await _listed(migrated_db, person, object_id)
        # Due before the producer's next pass: the delivery's own reading of
        # the occurrence refuses it.
        sent = await _deliver(migrated_db, person, _utc("2026-12-21T13:45:02+00:00"), delivered)

        assert (held.reminds, held.held_change) == (False, "cancellation")
        assert sent == []
        assert await _rows(migrated_db, person) == []

        scope = await Scope.for_user(migrated_db, person.user_id)
        await import_invitation(message_id, ImportInvitationRequest(), scope=scope)
        await _sync(migrated_db, person, now)
        confirmed = await _listed(migrated_db, person, object_id)

        assert (confirmed.status, confirmed.reminds, confirmed.held_change) == (
            "cancelled", False, None,
        )
        assert await _rows(migrated_db, person) == []

    @pytest.mark.parametrize("then", ["set aside", "mail gone", "mail is spam"])
    async def test_a_held_cancellation_reminds_again_only_once_it_holds_nothing(
        self, migrated_db: DatabaseConnection, then: str,
    ) -> None:
        """Set aside ("Not now"), the cancellation still very probably holds;
        its mail deleted, or one that came in as spam, holds nothing."""
        person = await _person(migrated_db)
        box = await _mailbox(migrated_db, person)
        uid = f"wrap-up-{uuid.uuid4()}"
        object_id = await _store_meeting(migrated_db, person, uid)
        now = _utc("2026-12-21T09:00:00+00:00")
        await _sync(migrated_db, person, now)
        [before] = await _rows(migrated_db, person)
        message_id = await _organizer_mail(
            migrated_db, person, box, object_id, uid, method="CANCEL",
            folder="junk" if then == "mail is spam" else "inbox",
        )
        await _sync(migrated_db, person, now)
        while_held = await _rows(migrated_db, person)

        async with migrated_db.session() as session:
            if then == "set aside":
                await session.execute(
                    text(
                        "INSERT INTO invitation_set_aside (user_id, item) "
                        "SELECT :u, 'mail:' || account_id || ':' || message_id "
                        "FROM messages WHERE id = :m"
                    ),
                    {"u": person.user_id, "m": message_id},
                )
            elif then == "mail gone":
                await session.execute(
                    text("UPDATE messages SET expunged_at = now() WHERE id = :m"),
                    {"m": message_id},
                )
        await _sync(migrated_db, person, now)
        after = await _rows(migrated_db, person)
        listed = await _listed(migrated_db, person, object_id)

        if then == "set aside":
            assert while_held == after == []
            assert listed.reminds is False
        elif then == "mail gone":
            assert while_held == []
            assert [r.dedupe_key for r in after] == [before.dedupe_key]
            assert (listed.reminds, listed.held_change) == (True, None)
        else:
            assert [r.id for r in while_held] == [r.id for r in after] == [before.id]
            assert (listed.reminds, listed.held_change) == (True, None)

    async def test_a_held_change_reminds_at_the_stored_time_and_says_the_organizer_changed_it(
        self, migrated_db: DatabaseConnection, delivered: AsyncMock,
    ) -> None:
        person = await _person(migrated_db, zone="Europe/Berlin")
        box = await _mailbox(migrated_db, person)
        uid = f"wrap-up-{uuid.uuid4()}"
        object_id = await _store_meeting(migrated_db, person, uid)
        await _organizer_mail(migrated_db, person, box, object_id, uid, method="REQUEST")
        await _sync(migrated_db, person, _utc("2026-12-21T09:00:00+00:00"))

        [(alert, content)] = await _deliver(
            migrated_db, person, _utc("2026-12-21T13:45:02+00:00"), delivered,
        )

        assert alert.deliver_at == _utc("2026-12-21T13:45:00+00:00")
        assert alert.body is not None
        assert alert.body.startswith("Mon 21 Dec, 15:00 - 16:00")
        assert "organizer" in alert.body
        assert content.fields["held_change"] == "change"
        assert content.fields["start"] == "2026-12-21T14:00:00Z"
