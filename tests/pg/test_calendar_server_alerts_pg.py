"""
What the calendar server refused, or does not answer to, reaches the person's
bell by the name of the entry, and leaves it once it is settled.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update

from mail_verdict.alerts import calendar_server
from mail_verdict.auth.scope import Scope
from mail_verdict.background.journal import JournalReader
from mail_verdict.calendar.repository import DavObjectRepository
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import DavAccount, DavCollection, DavNotification, DavObject
from mail_verdict.database.repository import AlertRepository
from mail_verdict.postimap.actions import delete_object, replace_object_data
from mail_verdict.seal.keys import unsealed
from tests.helpers.dav_rows import mirror, written_here
from tests.helpers.mail_rows import insert_row
from tests.helpers.pipeline_pg import insert_user
from tests.helpers.sealed_pg import TEST_KEYS

pytestmark = pytest.mark.asyncio

_EVENT = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//t//EN\r\nBEGIN:VEVENT\r\nUID:{uid}\r\n"
    "DTSTAMP:20260101T000000Z\r\nDTSTART:20270305T100000Z\r\nDTEND:20270305T110000Z\r\n"
    "SUMMARY:{title}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
)
_CARD = "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:{title}\r\nEND:VCARD\r\n"


class _Desk:
    """One person's calendar and address book, and the server's own reader."""

    def __init__(self, db: DatabaseConnection, person: uuid.UUID) -> None:
        self.db, self.person, self.account = db, person, uuid.uuid4()
        self.calendar, self.contacts = uuid.uuid4(), uuid.uuid4()
        self.services: Any = SimpleNamespace(db=db, event_ring=None, vapid=None)
        self.reader = JournalReader(
            db, "calendar-refusals", partial(calendar_server.tell_refused, self.services),
            types=["dav_notification"],
            catch_up=partial(calendar_server.tell_missed, self.services),
        )

    async def refuse(self, object_id: uuid.UUID, name: str, action: str = "put",
                     reverted: bool = False, error_class: str = "server_refused") -> int:
        """What PostIMAP writes when the server refuses for good."""
        async with self.db.session() as session:
            row_id = await insert_row(
                session, DavNotification, account_id=self.account, action=action,
                object_id=object_id, error="HTTP 403", error_class=error_class,
                detail={"attempted": {}, "attempts": 1, "summary": name},
            )
            if reverted:
                await session.execute(
                    text("UPDATE dav_notifications SET reverted_at = now() WHERE id = :id"),
                    {"id": row_id},
                )
        return int(row_id)

    async def read(self) -> None:
        """Read the journal to its end."""
        while await self.reader.read_once():
            pass

    async def watch(self) -> None:
        """The timer's pass."""
        scope = await Scope.for_user(self.db, self.person)
        with scope.unsealed():
            await calendar_server.watch(self.services, scope, threshold=timedelta(minutes=30))

    async def bell(self) -> list[tuple[str | None, str | None, str | None]]:
        """(title, body, url) of what the person's bell shows, oldest first."""
        scope = await Scope.for_user(self.db, self.person)
        with scope.unsealed():
            rows = await AlertRepository(self.db).list_recent(scope, unseen_only=True)
        return [(row.title, row.body, row.url) for row in reversed(rows)]


@pytest_asyncio.fixture()
async def desk(migrated_db: DatabaseConnection) -> AsyncIterator[_Desk]:
    person = await insert_user(migrated_db)
    made = _Desk(migrated_db, person)
    async with migrated_db.session() as session:
        await insert_row(
            session, DavAccount, id=made.account, name="Cloud", key_holder_id=person,
        )
        for collection, kind in ((made.calendar, "calendar"), (made.contacts, "addressbook")):
            await insert_row(
                session, DavCollection, id=collection, account_id=made.account, kind=kind,
                slug=kind,
            )
    yield made
    TEST_KEYS.unlock(person)


async def test_a_refused_new_event_is_told_by_name_and_stays_until_it_is_dealt_with(
    desk: _Desk,
) -> None:
    async with desk.db.session() as session:
        event = await written_here(
            session, desk.calendar, _EVENT.format(uid="a", title="Dentist"),
        )
    TEST_KEYS.lock(desk.person)
    await desk.refuse(event, "Dentist")
    await desk.read()
    TEST_KEYS.unlock(desk.person)
    await desk.read()
    await desk.watch()

    [(title, body, url)] = await desk.bell()
    assert title == "The event was not saved on the calendar server"
    assert body is not None and "Dentist" in body and "kept here" in body
    assert url == "/calendar?view=day&date=2027-03-05"

    scope = await Scope.for_user(desk.db, desk.person)
    objects = DavObjectRepository(desk.db)
    with scope.unsealed():
        assert event in await objects.get_write_errors([event])
        async with desk.db.session() as session:
            await replace_object_data(session, event, _EVENT.format(uid="a", title="Dentist 2"))
        assert await objects.get_write_errors([event]) == {}
    await desk.watch()
    assert await desk.bell() == []

    # The next refusal is news again.
    await desk.refuse(event, "Dentist 2")
    await desk.read()
    assert len(await desk.bell()) == 1


async def test_contacts_changes_and_removals_say_where_the_entry_is(desk: _Desk) -> None:
    async with desk.db.session() as session:
        card = await mirror(session, desk.contacts, _CARD.format(uid="c", title="Ada"))
        kept = await mirror(session, desk.calendar, _EVENT.format(uid="k", title="Choir"))
        gone = await mirror(session, desk.calendar, _EVENT.format(uid="g", title="Trip"))
        await delete_object(session, gone)
    await desk.refuse(card, "Ada")
    await desk.refuse(kept, "Choir", reverted=True, error_class="conflict")
    await desk.refuse(gone, "Trip", action="delete")
    await desk.read()

    contact, changed, removed = await desk.bell()
    assert contact[0] == "The contact was not saved on the contacts server"
    assert contact[1] is not None and "Ada" in contact[1] and contact[2] == "/contacts"
    assert changed[1] is not None and "Choir" in changed[1] and "server's version" in changed[1]
    assert removed[0] == "The event was not deleted"
    assert removed[1] is not None and "Trip" in removed[1]


async def test_refusals_whose_journal_lines_are_gone_are_told_once(desk: _Desk) -> None:
    async with desk.db.session() as session:
        event = await mirror(session, desk.calendar, _EVENT.format(uid="a", title="Dentist"))
    await desk.refuse(event, "Before")
    await desk.read()
    await desk.refuse(event, "In the gap")
    async with desk.db.session() as session:
        await session.execute(text("SELECT journal_purge(clock_timestamp())"))
    await desk.read()
    await desk.read()
    assert len(await desk.bell()) == 2


async def test_a_server_that_is_away_is_told_after_a_while_and_only_with_something_waiting(
    desk: _Desk,
) -> None:
    async def away(waiting: str, error_class: str = "host_unreachable") -> None:
        async with desk.db.session() as session:
            with unsealed(TEST_KEYS.ring_of_everything(), desk.account):
                await session.execute(
                    update(DavAccount).where(DavAccount.id == desk.account).values(
                        state="error", state_error="HTTP 503", state_error_class=error_class,
                        waiting_since=text(waiting),
                    ).execution_options(synchronize_session=False)
                )
        await desk.watch()

    await away("NULL")
    await away("now() - interval '10 minutes'")
    assert await desk.bell() == []
    since = "date_trunc('hour', now()) - interval '1 hour'"
    await away(since)
    await away(since)
    [(title, body, url)] = await desk.bell()
    assert title == "Your calendar server does not answer"
    assert body is not None and "Cloud" in body and "waits here" in body
    assert url == "/settings/accounts"

    await away("NULL")
    assert await desk.bell() == []
    # Another time, another word.
    await away("now() - interval '31 minutes'", "sign_in_refused")
    [(title, _, _)] = await desk.bell()
    assert title == "Your calendar server refuses the password"


async def test_nothing_is_told_of_somebody_elses(desk: _Desk) -> None:
    other = await insert_user(desk.db)
    async with desk.db.session() as session:
        event = await mirror(session, desk.calendar, _EVENT.format(uid="a", title="Dentist"))
    notice = await desk.refuse(event, "Dentist")
    scope = await Scope.for_user(desk.db, other)
    with scope.unsealed():
        await calendar_server.tell_missed(desk.services, scope, desk.account)
        await calendar_server._tell_one(desk.services, scope, notice)
        assert await AlertRepository(desk.db).list_recent(scope) == []
    async with desk.db.session() as session:
        assert await session.scalar(select(DavObject.deleted_at).where(DavObject.id == event)) \
            is None
