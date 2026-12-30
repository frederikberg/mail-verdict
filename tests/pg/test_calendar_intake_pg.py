"""
calendar/intake.py against a real database and a real PostIMAP -- turning
an emailed .ics attachment into a calendar entry, and the invariants the
design settles: never-twice, stale SEQUENCE ignored, a known UID updated
wherever it lives rather than duplicated, a cancellation staying visible.

No live DAV server backs these tests: PostIMAP's outbound sync, which
parses a row and fills in its `uid_hash`, never runs here. A row made by
create_object() therefore stays as it is in the moment after it was written,
which is the state TestMailsInARow is about; an event that has been on the
server for a while is seeded with its `uid` set.
"""

from __future__ import annotations

import itertools
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.background.people import opened
from mail_verdict.calendar import ical
from mail_verdict.calendar.intake import CalendarIntakeHandler
from mail_verdict.calendar.repository import (
    CalendarIntakeRepository,
    CalendarPrefsRepository,
    CollectionRepository,
    DavAccountRepository,
    DavObjectRepository,
)
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    Attachment,
    CalendarIntake,
    CalendarPrefs,
    DavAccount,
    DavAccountOwner,
    DavCollection,
    DavObject,
    Folder,
    Identity,
    Message,
)
from mail_verdict.database.repository import MessageRepository
from mail_verdict.postimap.actions import create_object
from mail_verdict.postimap.listener import PostimapEvent
from tests.helpers.dav_rows import dav_bodies, dav_body
from tests.helpers.mail_rows import insert_row, read_row, set_owner

_imap_uid_counter = itertools.count(1)


def _new_uid() -> str:
    """A fresh iCalendar UID -- pg tests share one database for the whole
    session, so a fixed UID across test functions would let a later test
    find an earlier test's dav_objects row through find_by_uid_reachable()."""
    return f"invite-{uuid.uuid4().hex}@example.com"


def _request_ics(uid: str, *, sequence: int = 0, attendee: str = "freddy@work.example") -> str:
    return (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//Test//EN\r\n"
        "METHOD:REQUEST\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        "DTSTAMP:20260901T120000Z\r\n"
        "DTSTART:20260910T090000Z\r\n"
        "DTEND:20260910T100000Z\r\n"
        "SUMMARY:Kickoff\r\n"
        f"SEQUENCE:{sequence}\r\n"
        "ORGANIZER;CN=Anna Mueller:mailto:anna@example.com\r\n"
        f"ATTENDEE;CN=Freddy;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;"
        f"RSVP=TRUE:mailto:{attendee}\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )


def _stored_event_data(uid: str, *, sequence: int = 0) -> str:
    """What create_object() would have written for a REQUEST already
    imported -- METHOD stripped, as calendar/intake.py's own import path
    stores it."""
    return ical.strip_method(_request_ics(uid, sequence=sequence))


def _cancel_ics(uid: str, *, sequence: int = 1) -> str:
    return (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//Test//EN\r\n"
        "METHOD:CANCEL\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        "DTSTAMP:20260902T120000Z\r\n"
        "DTSTART:20260910T090000Z\r\n"
        "DTEND:20260910T100000Z\r\n"
        "SUMMARY:Kickoff\r\n"
        f"SEQUENCE:{sequence}\r\n"
        "ORGANIZER;CN=Anna Mueller:mailto:anna@example.com\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )


def _reply_ics(
    uid: str, *, attendee: str = "freddy@work.example", partstat: str = "ACCEPTED",
) -> str:
    """No DTSTART -- RFC 5546 does not require it on a REPLY, and
    parse_itip_message() is what tolerates that."""
    return (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//Test//EN\r\n"
        "METHOD:REPLY\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        "DTSTAMP:20260903T120000Z\r\n"
        "SEQUENCE:0\r\n"
        "ORGANIZER;CN=Anna Mueller:mailto:anna@example.com\r\n"
        f"ATTENDEE;PARTSTAT={partstat}:mailto:{attendee}\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )


def _attacker_request_ics(uid: str, *, sequence: int = 99) -> str:
    """An attack body: a REQUEST naming a UID the sender
    merely knows (a co-attendee has it, since it is in the .ics they
    themselves received), an ORGANIZER of the attacker's own choosing,
    no ATTENDEE line at all, and a SEQUENCE high enough to beat
    `_is_stale()` on its own."""
    return (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//Test//EN\r\n"
        "METHOD:REQUEST\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        "DTSTAMP:20260901T120000Z\r\n"
        "DTSTART:20260911T030000Z\r\n"
        "DTEND:20260911T040000Z\r\n"
        "SUMMARY:MOVED - see attacker.example\r\n"
        f"SEQUENCE:{sequence}\r\n"
        "ORGANIZER:mailto:attacker@evil.example\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )


def _attacker_cancel_ics(uid: str, *, sequence: int = 99) -> str:
    return (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//Test//EN\r\n"
        "METHOD:CANCEL\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        "DTSTAMP:20260901T120000Z\r\n"
        "DTSTART:20260910T090000Z\r\n"
        "DTEND:20260910T100000Z\r\n"
        "SUMMARY:Kickoff\r\n"
        f"SEQUENCE:{sequence}\r\n"
        "ORGANIZER:mailto:attacker@evil.example\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )


async def _seed_user(session: AsyncSession) -> uuid.UUID:
    """An ordinary user other than the instance owner."""
    user_id = uuid.uuid4()
    await session.execute(
        text("INSERT INTO users (id, display_name, content_version) VALUES (:id, 'Second', 1)"),
        {"id": user_id},
    )
    return user_id


async def _seed_mail_account_folder_and_identity(
    session: AsyncSession, *, email: str | None, owner: uuid.UUID = OWNER_USER_ID,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID | None]:
    account_id, folder_id = uuid.uuid4(), uuid.uuid4()
    await insert_row(
        session, Account, id=account_id, name=f"acct-{account_id}", imap_host="imap.example.com",
        imap_port=993, imap_user="user@example.com", imap_password="pw",
    )
    await set_owner(session, account_id, owner)
    await insert_row(session, Folder, id=folder_id, account_id=account_id, imap_name="INBOX")
    identity_id = None
    if email is not None:
        identity_id = uuid.uuid4()
        await insert_row(
            session, Identity, id=identity_id, account_id=account_id, email=email,
            user_id=owner,
        )
    return account_id, folder_id, identity_id


async def _seed_dav_calendar(
    session: AsyncSession, *, is_active: bool = True, owner: uuid.UUID = OWNER_USER_ID,
) -> tuple[uuid.UUID, uuid.UUID]:
    dav_account_id, collection_id = uuid.uuid4(), uuid.uuid4()
    await insert_row(
        session, DavAccount, id=dav_account_id, name=f"dav-{dav_account_id}",
        url="https://dav.example.com/", username="user@example.com", password="pw",
        is_active=is_active,
    )
    await set_owner(session, dav_account_id, owner, DavAccountOwner)
    await insert_row(
        session, DavCollection, id=collection_id, account_id=dav_account_id, kind="calendar",
        slug="work", display_name="Work",
    )
    return dav_account_id, collection_id


async def _link_intake_calendar(
    session: AsyncSession, *, collection_id: uuid.UUID, identity_id: uuid.UUID,
) -> None:
    await insert_row(
        session, CalendarPrefs, collection_id=collection_id, identity_id=identity_id, intake=True,
    )


async def _seed_existing_object(
    session: AsyncSession, *, dav_account_id: uuid.UUID, collection_id: uuid.UUID,
    uid: str, data: str,
) -> uuid.UUID:
    """A dav_objects row standing in for one already imported and synced
    -- see the module docstring for why `uid` has to be set explicitly
    here rather than left for a real sync engine to fill in."""
    object_id = uuid.uuid4()
    await insert_row(
        session, DavObject, id=object_id, account_id=dav_account_id, collection_id=collection_id,
        kind="calendar", data=data, uid=uid,
    )
    return object_id


async def _seed_message_with_ics(
    session: AsyncSession, *, account_id: uuid.UUID, folder_id: uuid.UUID, data: str,
    message_id_hdr: str, from_addr: str = "anna@example.com",
    to_addrs: list[str] | None = None, cc_addrs: list[str] | None = None,
    msg_key: str | None = None,
) -> uuid.UUID:
    """from_addr defaults to the organizer used throughout this file's
    REQUEST/CANCEL fixtures -- a REPLY's own sender is the attendee it
    replies as, not the organizer, so a REPLY test passes its own."""
    message_id = uuid.uuid4()
    await insert_row(
        session, Message,
        id=message_id, account_id=account_id, folder_id=folder_id,
        imap_uid=next(_imap_uid_counter), thread_id=message_id,
        message_id=message_id_hdr, subject="Kickoff", from_addr=from_addr,
        to_addrs=to_addrs, cc_addrs=cc_addrs, msg_key=msg_key,
        received_at=datetime.now(timezone.utc), size_bytes=1024,
    )
    await insert_row(
        session, Attachment,
        id=uuid.uuid4(), message_id=message_id, filename="invite.ics",
        content_type="text/calendar", data=data.encode("utf-8"),
    )
    return message_id


def _handler(db: DatabaseConnection) -> CalendarIntakeHandler:
    return CalendarIntakeHandler(
        db, CalendarIntakeRepository(db), DavObjectRepository(db),
        CalendarPrefsRepository(db), CollectionRepository(db), DavAccountRepository(db),
    )


async def _deliver(
    db: DatabaseConnection, mail_id: uuid.UUID, account_id: uuid.UUID,
    event: PostimapEvent | None = None,
) -> None:
    """Hand an arrival to the handler as the journal loop does: with the
    account owner's content open."""
    async with opened(db, OWNER_USER_ID, account_id):
        await _handler(db).handle_message_event(event or _insert_event(mail_id, account_id))


def _insert_event(mail_id: uuid.UUID, account_id: uuid.UUID) -> PostimapEvent:
    return PostimapEvent(
        v=1, type="message", op="insert", id=str(mail_id), account_id=str(account_id),
        origin="sync",
    )


class TestImport:
    @pytest.mark.asyncio
    async def test_request_with_no_intake_calendar_is_unlinked(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_request_ics(uid), message_id_hdr="<m1@example.com>",
            )
        assert identity_id is not None

        await _deliver(migrated_db, mail_id, account_id)

        async with migrated_db.session() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT status, object_id, ends_at FROM calendar_intake "
                        "WHERE account_id = :a"
                    ),
                    {"a": account_id},
                )
            ).one()
        assert row.status == "unlinked"
        assert row.object_id is None
        # The invitations list stops reading the mail once its event has ended.
        assert row.ends_at == datetime(2026, 9, 10, 10, tzinfo=timezone.utc)

    @pytest.mark.asyncio
    async def test_request_with_intake_calendar_is_imported(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            _dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_request_ics(uid), message_id_hdr="<m2@example.com>",
            )

        await _deliver(migrated_db, mail_id, account_id)

        async with migrated_db.session() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT status, object_id, collection_id FROM calendar_intake "
                        "WHERE account_id = :a"
                    ),
                    {"a": account_id},
                )
            ).one()
            stored = await dav_body(session, row.object_id)
        assert row.status == "imported"
        assert row.object_id is not None
        assert row.collection_id == collection_id
        assert "METHOD" not in stored
        assert "SCHEDULE-AGENT=CLIENT" in ical.set_schedule_agent_client_on_organizer(stored)
        master, _ = ical.parse_master_and_exceptions(stored)
        assert master.uid == uid

    @pytest.mark.asyncio
    async def test_a_pathological_rrule_is_quarantined_not_imported(
        self, migrated_db: DatabaseConnection, owner_keys: None,
    ) -> None:
        """An invitation naming one of this application's own identities
        as an attendee auto-imports with no other check -- an attacker
        writes that line themselves -- and a REQUEST's recurrence rule
        used to be stored exactly as the sender wrote it. FREQ=SECONDLY
        expanded over even a single day does not return; this is the
        actual entry point the finding demonstrated, proven here without
        ever calling expand_instances() at all, since decide() must never
        auto-import something no view could ever safely render."""
        uid = _new_uid()
        bomb = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\nMETHOD:REQUEST\r\n"
            "BEGIN:VEVENT\r\n"
            f"UID:{uid}\r\n"
            "DTSTAMP:20260901T120000Z\r\nDTSTART:20260910T090000Z\r\nDTEND:20260910T100000Z\r\n"
            "SUMMARY:Kickoff\r\nSEQUENCE:0\r\nRRULE:FREQ=SECONDLY\r\n"
            "ORGANIZER;CN=Anna Mueller:mailto:anna@example.com\r\n"
            "ATTENDEE;CN=Freddy;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;"
            "RSVP=TRUE:mailto:freddy@work.example\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            _dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=bomb, message_id_hdr="<bomb1@example.com>",
            )

        await _deliver(migrated_db, mail_id, account_id)

        async with migrated_db.session() as session:
            row = (
                await session.execute(
                    select(CalendarIntake.status, CalendarIntake.object_id, CalendarIntake.reason)
                    .where(CalendarIntake.account_id == account_id)
                )
            ).one()
            object_count = (
                await session.execute(
                    text("SELECT count(*) FROM dav_objects WHERE collection_id = :c"),
                    {"c": collection_id},
                )
            ).scalar_one()
        assert row.status == "unlinked"
        assert row.object_id is None
        assert row.reason is not None and "recurrence" in row.reason
        assert object_count == 0

    @pytest.mark.asyncio
    async def test_addressed_but_not_an_attendee_is_not_auto_imported(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """Being a To/Cc recipient is not the same as being
        invited. Only ATTENDEE resolves an identity for an automatic
        import -- the to/cc fallback stays available to
        resolve_attendee_identity()'s callers, just never for this one,
        since it is also the delivery vector for an unbounded RRULE (row
        108): anyone who merely addresses the mailbox could otherwise put
        an event straight into the calendar."""
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            _dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_request_ics(uid, attendee="someone-else@example.com"),
                message_id_hdr="<m2b@example.com>", to_addrs=["freddy@work.example"],
            )

        await _deliver(migrated_db, mail_id, account_id)

        async with migrated_db.session() as session:
            row = (
                await session.execute(
                    text("SELECT status, object_id FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).one()
            object_count = (
                await session.execute(
                    text("SELECT count(*) FROM dav_objects WHERE collection_id = :c"),
                    {"c": collection_id},
                )
            ).scalar_one()
        assert row.status == "unlinked"
        assert row.object_id is None
        assert object_count == 0

    @pytest.mark.asyncio
    async def test_redelivered_message_is_a_no_op(self, migrated_db: DatabaseConnection) -> None:
        """The never-classify-twice gate's calendar counterpart: the same
        message/insert event handled twice (a resync) must not produce a
        second dav_objects row nor a second intake row."""
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            _dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_request_ics(uid), message_id_hdr="<m3@example.com>",
            )

        event = _insert_event(mail_id, account_id)
        await _deliver(migrated_db, mail_id, account_id, event)
        await _deliver(migrated_db, mail_id, account_id, event)

        async with migrated_db.session() as session:
            object_count = (
                await session.execute(
                    text("SELECT count(*) FROM dav_objects WHERE collection_id = :c"),
                    {"c": collection_id},
                )
            ).scalar_one()
            intake_count = (
                await session.execute(
                    text("SELECT count(*) FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).scalar_one()
        assert object_count == 1
        assert intake_count == 1

    @pytest.mark.asyncio
    async def test_two_identities_invited_to_the_same_event_never_duplicate(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """The second of the user's own addresses invited to the same
        event resolves by UID to the object already there -- never a
        second copy -- even though a REQUEST against an existing object
        is never applied automatically and needs confirming either way.
        The first identity's own invitation already imported is
        represented by a pre-seeded object (see the module docstring)."""
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            second_identity_id = uuid.uuid4()
            await insert_row(
                session, Identity, id=second_identity_id, account_id=account_id,
                email="f.berg@personal.example",
            )
            dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            await _seed_existing_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id,
                uid=uid, data=_stored_event_data(uid),
            )
            second_mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_request_ics(uid, attendee="f.berg@personal.example"),
                message_id_hdr="<m4b@example.com>",
            )

        await _deliver(migrated_db, second_mail_id, account_id)

        async with migrated_db.session() as session:
            object_count = (
                await session.execute(
                    text("SELECT count(*) FROM dav_objects WHERE collection_id = :c"),
                    {"c": collection_id},
                )
            ).scalar_one()
            status = (
                await session.execute(
                    text("SELECT status FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).scalar_one()
        assert object_count == 1
        assert status == "pending_review"

    @pytest.mark.asyncio
    async def test_stale_sequence_is_ignored(self, migrated_db: DatabaseConnection) -> None:
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            await _seed_existing_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id,
                uid=uid, data=_stored_event_data(uid, sequence=2),
            )
            stale_mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_request_ics(uid, sequence=1), message_id_hdr="<m5b@example.com>",
            )

        await _deliver(migrated_db, stale_mail_id, account_id)

        async with migrated_db.session() as session:
            status = (
                await session.execute(
                    text("SELECT status FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).scalar_one()
            stored = (await dav_bodies(session, collection_id))[0][1]
        assert status == "ignored_stale"
        master, _ = ical.parse_master_and_exceptions(stored)
        assert master.sequence == 2

    @pytest.mark.asyncio
    async def test_cancel_of_a_known_event_needs_confirming(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """Even a CANCEL naming the real organizer is never
        applied automatically -- the same `.ics` that hands a forger a
        UID hands them the ORGANIZER address too, so matching one
        authenticates nothing. It becomes a row a person confirms
        through POST .../import instead; the object is untouched until
        then."""
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            original_data = _stored_event_data(uid)
            existing_object_id = await _seed_existing_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id,
                uid=uid, data=original_data,
            )
            cancel_mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_cancel_ics(uid), message_id_hdr="<m6b@example.com>",
            )

        await _deliver(migrated_db, cancel_mail_id, account_id)

        async with migrated_db.session() as session:
            status, object_id = (
                await session.execute(
                    text("SELECT status, object_id FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).one()
            deleted_at, stored = await read_row(
                session, DavObject, existing_object_id, "deleted_at", "data",
            )
        assert status == "pending_review"
        assert object_id == existing_object_id
        assert deleted_at is None
        assert stored == original_data  # untouched -- nothing applies without confirming
        master, _ = ical.parse_master_and_exceptions(stored)
        assert master.status == "confirmed"

    @pytest.mark.asyncio
    async def test_cancel_of_unknown_uid_is_ignored(self, migrated_db: DatabaseConnection) -> None:
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, _identity_id = await _seed_mail_account_folder_and_identity(
                session, email=None,
            )
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_cancel_ics(uid), message_id_hdr="<m7@example.com>",
            )

        await _deliver(migrated_db, mail_id, account_id)

        async with migrated_db.session() as session:
            status = (
                await session.execute(
                    text("SELECT status FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).scalar_one()
        assert status == "ignored"

    @pytest.mark.asyncio
    async def test_reply_updates_partstat_on_the_held_object(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            existing_object_id = await _seed_existing_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id,
                uid=uid, data=_stored_event_data(uid),
            )
            reply_mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_reply_ics(uid, attendee="freddy@work.example", partstat="ACCEPTED"),
                message_id_hdr="<m8b@example.com>", from_addr="freddy@work.example",
            )

        await _deliver(migrated_db, reply_mail_id, account_id)

        async with migrated_db.session() as session:
            stored = await dav_body(session, existing_object_id)
        master, _ = ical.parse_master_and_exceptions(stored)
        attendee = next(a for a in master.attendees if a.email == "freddy@work.example")
        assert attendee.partstat == "accepted"

    @pytest.mark.asyncio
    async def test_reply_of_unknown_uid_is_ignored(self, migrated_db: DatabaseConnection) -> None:
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, _identity_id = await _seed_mail_account_folder_and_identity(
                session, email=None,
            )
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_reply_ics(uid), message_id_hdr="<m8c@example.com>",
            )

        await _deliver(migrated_db, mail_id, account_id)

        async with migrated_db.session() as session:
            status = (
                await session.execute(
                    text("SELECT status FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).scalar_one()
        assert status == "ignored"

    @pytest.mark.asyncio
    async def test_inactive_dav_account_is_unlinked(self, migrated_db: DatabaseConnection) -> None:
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            _dav_account_id, collection_id = await _seed_dav_calendar(session, is_active=False)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_request_ics(uid), message_id_hdr="<m9@example.com>",
            )

        await _deliver(migrated_db, mail_id, account_id)

        async with migrated_db.session() as session:
            status = (
                await session.execute(
                    text("SELECT status FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).scalar_one()
        assert status == "unlinked"

    @pytest.mark.asyncio
    async def test_backfilled_arrival_is_never_processed(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """origin != "sync" (a backfill row) is filtered before any
        parsing happens -- handle_message_event() is the module's own
        gate, matching pipeline/enqueue.py's enqueue_live_arrival."""
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            _dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_request_ics(uid), message_id_hdr="<m10@example.com>",
            )

        backfill_event = PostimapEvent(
            v=1, type="message", op="insert", id=str(mail_id), account_id=str(account_id),
            origin="backfill",
        )
        await _deliver(migrated_db, mail_id, account_id, backfill_event)

        async with migrated_db.session() as session:
            count = (
                await session.execute(
                    text("SELECT count(*) FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).scalar_one()
        assert count == 0


class TestAuthentication:
    """An incoming REQUEST/CANCEL against a UID this application
    already holds is never applied automatically, whoever it claims to
    be from -- ORGANIZER equality was tried and does not authenticate
    anything a co-attendee could not already produce, since the same
    `.ics` that hands them the UID hands them the ORGANIZER address too.
    Every such message becomes 'pending_review'; the object is left
    untouched either way. REPLY is the one method still gated (on the
    message's own sender) and still applies automatically."""

    @pytest.mark.asyncio
    async def test_request_from_a_different_organizer_is_not_applied(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """A naive forgery -- a co-attendee (or anyone else) who merely
        knows the UID invents their own ORGANIZER -- cannot move or
        rewrite the event, however high its SEQUENCE."""
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            original_data = _stored_event_data(uid)
            existing_object_id = await _seed_existing_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id,
                uid=uid, data=original_data,
            )
            attack_mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_attacker_request_ics(uid), message_id_hdr="<attack1@evil.example>",
            )

        await _deliver(migrated_db, attack_mail_id, account_id)

        async with migrated_db.session() as session:
            status = (
                await session.execute(
                    text("SELECT status FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).scalar_one()
            stored = await dav_body(session, existing_object_id)
        assert status == "pending_review"
        assert stored == original_data
        master, _ = ical.parse_master_and_exceptions(stored)
        assert master.organizer is not None and master.organizer.email == "anna@example.com"
        assert master.summary == "Kickoff"

    @pytest.mark.asyncio
    async def test_request_from_a_co_attendee_copying_the_real_organizer_is_not_applied(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """The attack that actually mattered: a co-attendee of the real
        meeting already holds the UID *and* the ORGANIZER address, both
        lines in the `.ics` they themselves received. Matching ORGANIZER
        against the stored object's own is not a barrier to this at all
        -- the fix has to be that a REQUEST against an existing object
        never applies automatically, full stop, not that it applies
        only when the forger bothers to copy the real ORGANIZER line."""
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            original_data = _stored_event_data(uid)
            existing_object_id = await _seed_existing_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id,
                uid=uid, data=original_data,
            )
            # Same UID, same ORGANIZER as the stored object -- exactly
            # what a co-attendee's own copy of the invitation carries --
            # with a forged SUMMARY/DTSTART and a high SEQUENCE.
            forged_but_correctly_organized = (
                "BEGIN:VCALENDAR\r\n"
                "VERSION:2.0\r\n"
                "PRODID:-//Test//EN\r\n"
                "METHOD:REQUEST\r\n"
                "BEGIN:VEVENT\r\n"
                f"UID:{uid}\r\n"
                "DTSTAMP:20260901T120000Z\r\n"
                "DTSTART:20260911T030000Z\r\n"
                "DTEND:20260911T040000Z\r\n"
                "SUMMARY:MOVED - see attacker.example\r\n"
                "SEQUENCE:99\r\n"
                "ORGANIZER;CN=Anna Mueller:mailto:anna@example.com\r\n"
                "END:VEVENT\r\n"
                "END:VCALENDAR\r\n"
            )
            attack_mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=forged_but_correctly_organized,
                message_id_hdr="<attack-coattendee@example.com>",
            )

        await _deliver(migrated_db, attack_mail_id, account_id)

        async with migrated_db.session() as session:
            status = (
                await session.execute(
                    text("SELECT status FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).scalar_one()
            stored = await dav_body(session, existing_object_id)
        assert status == "pending_review"
        assert stored == original_data
        master, _ = ical.parse_master_and_exceptions(stored)
        assert master.summary == "Kickoff"

    @pytest.mark.asyncio
    async def test_cancel_from_a_different_organizer_is_not_applied(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            original_data = _stored_event_data(uid)
            existing_object_id = await _seed_existing_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id,
                uid=uid, data=original_data,
            )
            attack_mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_attacker_cancel_ics(uid), message_id_hdr="<attack2@evil.example>",
            )

        await _deliver(migrated_db, attack_mail_id, account_id)

        async with migrated_db.session() as session:
            status = (
                await session.execute(
                    text("SELECT status FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).scalar_one()
            deleted_at, stored = await read_row(
                session, DavObject, existing_object_id, "deleted_at", "data",
            )
        assert status == "pending_review"
        assert deleted_at is None
        assert stored == original_data
        master, _ = ical.parse_master_and_exceptions(stored)
        assert master.status == "confirmed"

    @pytest.mark.asyncio
    async def test_reply_from_a_different_attendee_is_not_applied(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """`_apply()` would otherwise write attendees[0]'s PARTSTAT
        unconditionally -- a third party who knows the UID could mark any
        attendee DECLINED by claiming to be them in the REPLY body while
        actually mailing from somewhere else."""
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            original_data = _stored_event_data(uid)
            existing_object_id = await _seed_existing_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id,
                uid=uid, data=original_data,
            )
            # The REPLY claims to speak for freddy@work.example, but the
            # message itself (from_addr, set by _seed_message_with_ics)
            # arrives from anna@example.com.
            attack_mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_reply_ics(uid, attendee="freddy@work.example", partstat="DECLINED"),
                message_id_hdr="<attack3@example.com>",
            )

        await _deliver(migrated_db, attack_mail_id, account_id)

        async with migrated_db.session() as session:
            status = (
                await session.execute(
                    text("SELECT status FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).scalar_one()
            stored = await dav_body(session, existing_object_id)
        assert status == "unauthorized"
        assert stored == original_data

    @pytest.mark.asyncio
    async def test_uid_lookup_is_not_reachable_across_unrelated_accounts(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """A UID collision with an object under
        a DAV account only linked to a different mail account's identity
        must not resolve at all -- it has to be treated as a fresh
        invitation (or ignored, for CANCEL/REPLY), never as "the existing
        object", however matching ORGANIZER would otherwise pass."""
        uid = _new_uid()
        async with migrated_db.session() as session:
            # The object lives under a DAV account linked to a *different*
            # mail account's identity.
            _other_account_id, _other_folder_id, other_identity_id = (
                await _seed_mail_account_folder_and_identity(session, email="other@work.example")
            )
            assert other_identity_id is not None
            dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=other_identity_id,
            )
            original_data = _stored_event_data(uid)
            existing_object_id = await _seed_existing_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id,
                uid=uid, data=original_data,
            )

            # The receiving mail account has no calendar linked to this
            # DAV account at all -- an invitation naming the same UID
            # arrives here regardless (a stranger can put any UID in the
            # .ics they send).
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                # Same UID, same ORGANIZER as the stored object -- if scope
                # were not enforced, this alone would pass the organizer
                # check and update the wrong account's object.
                data=_request_ics(uid), message_id_hdr="<cross-account@example.com>",
            )

        await _deliver(migrated_db, mail_id, account_id)

        async with migrated_db.session() as session:
            status = (
                await session.execute(
                    text("SELECT status FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).scalar_one()
            stored = await dav_body(session, existing_object_id)
        # Not "updated" -- the sending account has no reachable link to
        # that object, so this is unlinked (no intake calendar of its
        # own), and the other account's object is untouched.
        assert status == "unlinked"
        assert stored == original_data


class TestIntakeActsAsTheAccountOwner:
    """An invitation is applied as the owner of the mail account it arrived
    in: only that user's calendars and DAV accounts exist for it."""

    @pytest.mark.asyncio
    async def test_a_calendar_of_another_user_is_never_the_intake_target(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        uid = _new_uid()
        async with migrated_db.session() as session:
            other_user = await _seed_user(session)
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            # The identity is linked to an intake calendar in someone
            # else's DAV account.
            _dav_account_id, collection_id = await _seed_dav_calendar(session, owner=other_user)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_request_ics(uid), message_id_hdr="<foreign-intake@example.com>",
            )

        await _deliver(migrated_db, mail_id, account_id)

        async with migrated_db.session() as session:
            row = (
                await session.execute(
                    text("SELECT status, object_id FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).one()
            object_count = (
                await session.execute(
                    text("SELECT count(*) FROM dav_objects WHERE collection_id = :c"),
                    {"c": collection_id},
                )
            ).scalar_one()
        assert row.status == "unlinked"
        assert row.object_id is None
        assert object_count == 0

    @pytest.mark.asyncio
    async def test_an_object_of_another_user_is_never_the_existing_event(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """Even a DAV account the mail account's identity is linked to is
        out of reach when someone else owns it: a UID collision there is no
        "existing object" to review or update."""
        uid = _new_uid()
        async with migrated_db.session() as session:
            other_user = await _seed_user(session)
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            dav_account_id, collection_id = await _seed_dav_calendar(session, owner=other_user)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            original_data = _stored_event_data(uid)
            existing_object_id = await _seed_existing_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id,
                uid=uid, data=original_data,
            )
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_request_ics(uid), message_id_hdr="<foreign-object@example.com>",
            )

        await _deliver(migrated_db, mail_id, account_id)

        async with migrated_db.session() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT status, object_id FROM calendar_intake WHERE account_id = :a"
                    ),
                    {"a": account_id},
                )
            ).one()
            stored = await dav_body(session, existing_object_id)
        assert row.status == "unlinked"
        assert row.object_id is None
        assert stored == original_data


class TestPendingRetry:
    """calendar_intake's gate row is written before _apply()
    writes anything, but never with a terminal status _apply() has not
    actually reached -- a decision that writes something is inserted as
    'pending' and only promoted once that write lands."""

    @pytest.mark.asyncio
    async def test_a_stuck_pending_row_is_retried_and_promoted(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """Simulates the crash the finding describes: the gate row exists
        at 'pending', the object write it describes never happened. A
        later call for the same message must apply it and promote the
        row, not treat the gate as already closed."""
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            _dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            message_id_hdr = "<pending1@example.com>"
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_request_ics(uid), message_id_hdr=message_id_hdr,
                msg_key="pending-retry",
            )
            # The gate row carries the key the message was seeded with, so
            # the handler's lookup by the message's msg_key finds it.
            await insert_row(
                session, CalendarIntake, account_id=account_id, msg_key="pending-retry",
                ical_uid=uid, method="REQUEST", sequence=0, status="pending",
            )
            await session.commit()

        async with opened(migrated_db, OWNER_USER_ID, account_id):
            await _handler(migrated_db).process_arrival(mail_id, account_id)

        async with migrated_db.session() as session:
            row = (
                await session.execute(
                    text("SELECT status, object_id FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).one()
            object_count = (
                await session.execute(
                    text("SELECT count(*) FROM dav_objects WHERE collection_id = :c"),
                    {"c": collection_id},
                )
            ).scalar_one()
        assert row.status == "imported"
        assert row.object_id is not None
        assert object_count == 1

    @pytest.mark.asyncio
    async def test_a_terminal_row_is_never_reapplied(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """The never-classify-twice gate still holds for anything that
        actually finished -- only 'pending' is retryable."""
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            _dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_request_ics(uid), message_id_hdr="<pending2@example.com>",
            )

        event = _insert_event(mail_id, account_id)
        await _deliver(migrated_db, mail_id, account_id, event)
        await _deliver(migrated_db, mail_id, account_id, event)

        async with migrated_db.session() as session:
            object_count = (
                await session.execute(
                    text("SELECT count(*) FROM dav_objects WHERE collection_id = :c"),
                    {"c": collection_id},
                )
            ).scalar_one()
        assert object_count == 1


class TestMailsInARow:
    """Mails that waited are read within milliseconds of each other: the
    event the first one made is not on the calendar server yet when the next
    one asks for it."""

    @staticmethod
    async def _calendar(db: DatabaseConnection) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
        """(mail account, its inbox, the calendar its invitations go into)"""
        async with db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            _, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
        return account_id, folder_id, collection_id

    @staticmethod
    async def _arrive(
        db: DatabaseConnection, account_id: uuid.UUID, folder_id: uuid.UUID,
        *mails: tuple[str, str],
    ) -> list[tuple[str, uuid.UUID | None]]:
        """Deliver (sender, attachment) mails back to back; what became of each."""
        async with db.session() as session:
            ids = [
                await _seed_message_with_ics(
                    session, account_id=account_id, folder_id=folder_id, data=data,
                    message_id_hdr=f"<{uuid.uuid4()}@example.com>", from_addr=sender,
                )
                for sender, data in mails
            ]
        for mail_id in ids:
            await _deliver(db, mail_id, account_id)
        async with db.session() as session:
            rows = await session.execute(
                text(
                    "SELECT status, object_id FROM calendar_intake WHERE account_id = :a "
                    "ORDER BY created_at"
                ),
                {"a": account_id},
            )
            return [(row.status, row.object_id) for row in rows]

    @staticmethod
    async def _events(db: DatabaseConnection, collection_id: uuid.UUID) -> list[uuid.UUID]:
        async with db.session() as session:
            return list(await session.scalars(
                select(DavObject.id).where(
                    DavObject.collection_id == collection_id, DavObject.deleted_at.is_(None),
                )
            ))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("follow_up", ["cancellation", "change"])
    async def test_what_follows_an_invitation_waits_to_be_confirmed(
        self, migrated_db: DatabaseConnection, follow_up: str,
    ) -> None:
        account_id, folder_id, collection_id = await self._calendar(migrated_db)
        uid = _new_uid()
        second = _cancel_ics(uid) if follow_up == "cancellation" else _request_ics(uid, sequence=1)

        outcome = await self._arrive(
            migrated_db, account_id, folder_id,
            ("anna@example.com", _request_ics(uid)), ("anna@example.com", second),
        )

        [event] = await self._events(migrated_db, collection_id)
        assert outcome == [("imported", event), ("pending_review", event)]

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("owner_keys")
    async def test_the_answers_of_two_guests_both_reach_an_event_just_made(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        account_id, folder_id, collection_id = await self._calendar(migrated_db)
        uid = _new_uid()
        data = ical.set_attendees(
            _stored_event_data(uid), [("ben@example.com", None), ("cleo@example.com", None)],
            organizer_email="freddy@work.example",
        )
        async with migrated_db.session() as session:
            dav_account_id = await session.scalar(
                select(DavCollection.account_id).where(DavCollection.id == collection_id)
            )
            assert dav_account_id is not None
            event = await create_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id, data=data,
            )

        outcome = await self._arrive(
            migrated_db, account_id, folder_id,
            ("ben@example.com", _reply_ics(uid, attendee="ben@example.com")),
            ("cleo@example.com", _reply_ics(
                uid, attendee="cleo@example.com", partstat="DECLINED",
            )),
        )

        assert outcome == [("updated", event.id), ("updated", event.id)]
        async with migrated_db.session() as session:
            master, _ = ical.parse_master_and_exceptions(await dav_body(session, event.id))
        assert {a.email: a.partstat for a in master.attendees} == {
            "ben@example.com": "accepted", "cleo@example.com": "declined",
        }

    @pytest.mark.asyncio
    async def test_an_event_and_what_became_of_its_mail_are_stored_together(
        self, migrated_db: DatabaseConnection, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Interrupted between the two, the event would stay with a mail that
        never counts as read, and its event would have no source."""
        account_id, folder_id, collection_id = await self._calendar(migrated_db)

        async def stopped(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("stopped")

        with monkeypatch.context() as patch:
            patch.setattr(CalendarIntakeRepository, "update_status", stopped)
            async with migrated_db.session() as session:
                mail_id = await _seed_message_with_ics(
                    session, account_id=account_id, folder_id=folder_id,
                    data=_request_ics(_new_uid()), message_id_hdr=f"<{uuid.uuid4()}@example.com>",
                )
            with pytest.raises(RuntimeError, match="stopped"):
                await _deliver(migrated_db, mail_id, account_id)
        assert await self._events(migrated_db, collection_id) == []

        await _deliver(migrated_db, mail_id, account_id)

        [event] = await self._events(migrated_db, collection_id)
        async with migrated_db.session() as session:
            row = (await session.execute(
                text("SELECT status, object_id FROM calendar_intake WHERE account_id = :a"),
                {"a": account_id},
            )).one()
        assert tuple(row) == ("imported", event)

    @pytest.mark.asyncio
    async def test_a_mail_tried_again_takes_what_is_decided_then(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """The first try stopped before it wrote anything, and the event came
        into the calendar by another way since."""
        account_id, folder_id, collection_id = await self._calendar(migrated_db)
        uid = _new_uid()
        async with migrated_db.session() as session:
            dav_account_id = await session.scalar(
                select(DavCollection.account_id).where(DavCollection.id == collection_id)
            )
            assert dav_account_id is not None
            event = await _seed_existing_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id, uid=uid,
                data=_stored_event_data(uid),
            )
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id, data=_request_ics(uid),
                message_id_hdr="<again@example.com>", msg_key=f"again-{uid}",
            )
            await insert_row(
                session, CalendarIntake, account_id=account_id, msg_key=f"again-{uid}",
                ical_uid=uid, method="REQUEST", sequence=0, status="pending",
            )

        await _deliver(migrated_db, mail_id, account_id)

        async with migrated_db.session() as session:
            row = (await session.execute(
                text("SELECT status, object_id FROM calendar_intake WHERE account_id = :a"),
                {"a": account_id},
            )).one()
        assert tuple(row) == ("pending_review", event)


class TestReadOnlyIntakeCalendar:
    @pytest.mark.asyncio
    async def test_read_only_intake_calendar_is_not_auto_imported(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """Manual import already refuses a read-only calendar
        with 400 -- automatic import silently skipped this check, so the
        write dead-lettered on the server with nothing telling anyone."""
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            _dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            await session.execute(
                text("UPDATE dav_collections SET read_only = true WHERE id = :id"),
                {"id": collection_id},
            )
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_request_ics(uid), message_id_hdr="<readonly1@example.com>",
            )

        await _deliver(migrated_db, mail_id, account_id)

        async with migrated_db.session() as session:
            row = (
                await session.execute(
                    text("SELECT status, object_id FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).one()
            object_count = (
                await session.execute(
                    text("SELECT count(*) FROM dav_objects WHERE collection_id = :c"),
                    {"c": collection_id},
                )
            ).scalar_one()
        assert row.status == "unlinked"
        assert row.object_id is None
        assert object_count == 0


class TestReplyToAnEventOutOfReach:
    """A guest's answer is written onto the organizer's copy only where a
    write can land: never into a read-only calendar, which the server
    refuses, nor into a deleted one, whose events stay mirrored until
    they are purged."""

    async def _reply_to_held_event(
        self, db: DatabaseConnection, change: str,
    ) -> tuple[uuid.UUID, uuid.UUID, str]:
        uid = _new_uid()
        async with db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            object_id = await _seed_existing_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id,
                uid=uid, data=_stored_event_data(uid),
            )
            await session.execute(text(change), {"id": collection_id})
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_reply_ics(uid, attendee="freddy@work.example", partstat="ACCEPTED"),
                message_id_hdr=f"<{uid}@example.com>", from_addr="freddy@work.example",
            )
        await _deliver(db, mail_id, account_id)
        return account_id, object_id, _stored_event_data(uid)

    async def _outcome(
        self, db: DatabaseConnection, account_id: uuid.UUID, object_id: uuid.UUID,
    ) -> tuple[str, str]:
        async with db.session() as session:
            status = (await session.execute(
                text("SELECT status FROM calendar_intake WHERE account_id = :a"),
                {"a": account_id},
            )).scalar_one()
            data = await dav_body(session, object_id)
        return status, data

    @pytest.mark.asyncio
    async def test_a_reply_to_an_event_in_a_read_only_calendar_is_not_applied(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        account_id, object_id, before = await self._reply_to_held_event(
            migrated_db, "UPDATE dav_collections SET read_only = true WHERE id = :id",
        )
        status, data = await self._outcome(migrated_db, account_id, object_id)
        assert status == "ignored"
        assert data == before

    @pytest.mark.asyncio
    async def test_a_reply_to_an_event_in_a_deleted_calendar_is_not_applied(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        account_id, object_id, before = await self._reply_to_held_event(
            migrated_db, "UPDATE dav_collections SET deleted_at = now() WHERE id = :id",
        )
        status, data = await self._outcome(migrated_db, account_id, object_id)
        assert status == "ignored"
        assert data == before


class TestFindCalendarAttachment:
    """A Google-shaped invitation carries both a bare
    text/calendar part and an application/ics one -- picking between them
    has to be deterministic, not whatever an unordered `.first()` returns."""

    @pytest.mark.asyncio
    async def test_text_calendar_wins_over_application_ics_regardless_of_insert_order(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        uid_text = _new_uid()
        uid_ics = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, _identity_id = await _seed_mail_account_folder_and_identity(
                session, email=None,
            )
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_request_ics(uid_ics), message_id_hdr="<multi-part@example.com>",
            )
            # _seed_message_with_ics already inserted the application/ics
            # part (content_type='text/calendar' in its own helper --
            # add the other content type here) with a lower id (inserted
            # first); text/calendar must still win despite that.
            await session.execute(
                text(
                    "UPDATE attachments SET content_type = 'application/ics' "
                    "WHERE message_id = :message_id"
                ),
                {"message_id": mail_id},
            )
            await insert_row(
                session, Attachment,
                id=uuid.uuid4(), message_id=mail_id, filename=None,
                content_type="text/calendar",
                data=_request_ics(uid_text).encode("utf-8"),
            )

        async with opened(migrated_db, OWNER_USER_ID, account_id):
            found = await _handler(migrated_db).find_calendar_attachment(mail_id)
        assert found is not None
        assert ical.get_uid(found) == uid_text


class TestDecideIsPure:
    @pytest.mark.asyncio
    async def test_decide_writes_nothing(self, migrated_db: DatabaseConnection) -> None:
        """decide() is what api/invitations.py's GET reuses for a message
        the listener never saw -- it must never write calendar_intake or
        dav_objects itself."""
        uid = _new_uid()
        async with migrated_db.session() as session:
            account_id, folder_id, identity_id = await _seed_mail_account_folder_and_identity(
                session, email="freddy@work.example",
            )
            assert identity_id is not None
            _dav_account_id, collection_id = await _seed_dav_calendar(session)
            await _link_intake_calendar(
                session, collection_id=collection_id, identity_id=identity_id,
            )
            mail_id = await _seed_message_with_ics(
                session, account_id=account_id, folder_id=folder_id,
                data=_request_ics(uid), message_id_hdr="<m11@example.com>",
            )

        handler = _handler(migrated_db)
        message_repo = MessageRepository(migrated_db)
        invitation = ical.parse_itip_message(_request_ics(uid))
        async with opened(migrated_db, OWNER_USER_ID, account_id):
            message_obj = await message_repo.get_by_id(account_id, mail_id)
            assert message_obj is not None
            decision = await handler.decide(account_id, message_obj, invitation)
        assert decision.status == "imported"
        assert decision.collection_id == collection_id

        async with migrated_db.session() as session:
            intake_count = (
                await session.execute(
                    text("SELECT count(*) FROM calendar_intake WHERE account_id = :a"),
                    {"a": account_id},
                )
            ).scalar_one()
            object_count = (
                await session.execute(
                    text("SELECT count(*) FROM dav_objects WHERE collection_id = :c"),
                    {"c": collection_id},
                )
            ).scalar_one()
        assert intake_count == 0
        assert object_count == 0
