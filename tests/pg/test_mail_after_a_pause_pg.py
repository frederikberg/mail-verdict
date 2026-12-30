"""
Mail alerts after a pause: nothing is missed, nothing is told twice, and mail
that waited is one line per account.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update

from mail_verdict.alerts import background
from mail_verdict.alerts.dispatch import _finalize_pending_mail_alerts_once
from mail_verdict.alerts.resolve import resolve_for_message_event
from mail_verdict.auth.scope import Scope
from mail_verdict.background.journal import JournalReader
from mail_verdict.calendar.background import register as register_calendar
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, Alert, Folder, JournalCursor, Message
from mail_verdict.database.repository import AlertRepository
from mail_verdict.pipeline.enqueue import note_arrival
from mail_verdict.settings.service import SettingsService
from tests.helpers.mail_rows import insert_row
from tests.helpers.pipeline_pg import insert_user
from tests.helpers.sealed_pg import TEST_KEYS

pytestmark = pytest.mark.asyncio

_LONG_AGO = timedelta(hours=5)


class _Box:
    """One person with one mailbox, and the server's own reader of it."""

    def __init__(self, db: DatabaseConnection, person: uuid.UUID, account: uuid.UUID,
                 settings: SettingsService) -> None:
        self.db, self.person, self.account = db, person, account
        self.inbox, self.junk = uuid.uuid4(), uuid.uuid4()
        services: Any = SimpleNamespace(db=db, event_ring=None, vapid=None, settings=settings)
        self.settings = settings
        self.reader = JournalReader(
            db, background.READER, partial(background.announce_mail, services),
            types=["message"], catch_up=partial(background.announce_missed, services),
        )

    async def mail(
        self, subject: str, *, ago: timedelta = timedelta(0), folder: uuid.UUID | None = None,
        message_id: str | None = None, session: Any = None, written: timedelta | None = None,
        **values: Any,
    ) -> uuid.UUID:
        """PostIMAP mirrors a mail that arrived `ago`; `written`: how long ago
        its sender dates it, if not then."""
        if session is None:
            async with self.db.session() as own:
                return await self.mail(
                    subject, ago=ago, folder=folder, message_id=message_id, session=own,
                    written=written, **values,
                )
        row_id = uuid.uuid4()
        await session.execute(text("SET LOCAL postimap.writer = 'sync'"))
        await insert_row(
            session, Message, id=row_id, account_id=self.account, folder_id=folder or self.inbox,
            thread_id=uuid.uuid4(), subject=subject, from_addr="ada@example.org",
            message_id=message_id or f"<{row_id}@example.org>",
            received_at=datetime.now(timezone.utc) - (ago if written is None else written),
            arrived_at=datetime.now(timezone.utc) - ago, **values,
        )
        return row_id

    async def read(self) -> None:
        """Read the journal to its end."""
        while await self.reader.read_once():
            pass

    async def deliver(self) -> None:
        """What the timer does, once the wait for more late mail is over."""
        for _ in range(2):
            await _finalize_pending_mail_alerts_once(self.db, None, None, self.settings)
            async with self.db.session() as session:
                await session.execute(
                    text("UPDATE alerts SET deliver_at = now() WHERE account_id = :a"),
                    {"a": self.account},
                )

    async def bell(self, *, unseen: bool = True) -> list[str | None]:
        """The titles in the person's bell, oldest first."""
        scope = await Scope.for_user(self.db, self.person)
        with scope.unsealed():
            rows = await AlertRepository(self.db).list_recent(scope, unseen_only=unseen)
        return [row.title for row in reversed(rows)]


@pytest_asyncio.fixture()
async def box(migrated_db: DatabaseConnection) -> AsyncIterator[_Box]:
    person = await insert_user(migrated_db)
    account = uuid.uuid4()
    settings = SettingsService(migrated_db)
    await settings.load()
    with (await Scope.for_user(migrated_db, person)).unsealed():
        await settings.load_user(person)
        # Nothing here runs a pipeline an alert could wait for.
        await settings.update_for_user(
            "mail", person, {"notify_wait_seconds": 0.0}, is_admin=False,
        )
    made = _Box(migrated_db, person, account, settings)
    async with migrated_db.session() as session:
        await insert_row(session, Account, id=account, name="Post", key_holder_id=person)
        for folder, name, role in ((made.inbox, "INBOX", "inbox"), (made.junk, "Junk", "junk")):
            await insert_row(
                session, Folder, id=folder, account_id=account, imap_name=name, special_use=role,
            )
    yield made
    TEST_KEYS.unlock(person)


async def test_mail_that_waited_while_its_person_was_locked_is_one_line(box: _Box) -> None:
    """Locked for hours: old mail is counted, a mail of a minute ago is itself."""
    TEST_KEYS.lock(box.person)
    for number in range(3):
        await box.mail(f"old {number}", ago=_LONG_AGO)
    await box.mail("just now", ago=timedelta(minutes=1))
    await box.read()
    assert await _rows(box) == []

    TEST_KEYS.unlock(box.person)
    await box.read()
    await box.deliver()
    assert sorted(await box.bell(), key=str) == ["3 new messages", "just now"]
    # A second pass over the same lines, as after a crash, changes nothing.
    async with box.db.session() as session:
        await session.execute(
            update(JournalCursor).where(JournalCursor.account_id == box.account)
            .values(xid=0, seq=0, tag=None)
        )
    await box.read()
    await box.deliver()
    assert sorted(await box.bell(), key=str) == ["3 new messages", "just now"]


async def test_late_is_told_by_when_a_mail_arrived_not_by_its_date(box: _Box) -> None:
    """A mail held back on its way, or written long before it was sent, is new
    when it comes; a sender's clock that is ahead does not make old mail new."""
    await box.mail("held back", written=timedelta(minutes=40))
    await box.mail("newsletter", written=_LONG_AGO)
    await box.mail("clock ahead", ago=_LONG_AGO, written=timedelta(days=-1))
    await box.read()
    await box.deliver()
    assert sorted(await box.bell(), key=str) == ["1 new message", "held back", "newsletter"]


async def test_late_mail_that_keeps_coming_raises_the_number_on_the_same_line(box: _Box) -> None:
    await box.mail("one", ago=_LONG_AGO)
    await box.read()
    await box.deliver()
    assert await box.bell() == ["1 new message"]
    [first] = [r for r in await _rows(box) if r.kind == "mail_summary"]
    await box.mail("two", ago=_LONG_AGO)
    await box.read()
    await box.deliver()
    assert await box.bell() == ["2 new messages"]
    [now] = [r for r in await _rows(box) if r.kind == "mail_summary"]
    assert now.id == first.id


async def test_the_line_counts_no_spam_and_nothing_read_and_goes_with_the_last_unread(
    box: _Box,
) -> None:
    unread = await box.mail("worth it", ago=_LONG_AGO)
    await box.mail("spam", ago=_LONG_AGO, folder=box.junk)
    await box.mail("read on the phone", ago=_LONG_AGO, is_seen=True)
    await box.read()
    await box.deliver()
    assert await box.bell() == ["1 new message"]

    async with box.db.session() as session:
        await session.execute(
            text("UPDATE messages SET is_seen = true WHERE id = :id"), {"id": unread},
        )
    await resolve_for_message_event(box.db, None, str(unread))
    assert await box.bell() == []


async def test_old_mail_moved_by_another_client_is_not_news(box: _Box) -> None:
    known = "<moved@example.org>"
    await box.mail("seen long ago", ago=_LONG_AGO, folder=box.junk, message_id=known)
    async with box.db.session() as session:
        await session.execute(text("DELETE FROM journal WHERE account_id = :a"), {"a": box.account})
        await session.execute(
            text("UPDATE messages SET created_at = now() - interval '1 day' WHERE account_id = :a"),
            {"a": box.account},
        )
    await box.mail("seen long ago", ago=_LONG_AGO, message_id=known)
    await box.read()
    await box.deliver()
    assert await box.bell(unseen=False) == []


async def test_late_mail_a_server_files_in_two_folders_is_counted_once(box: _Box) -> None:
    """Gmail keeps a copy of every mail in All Mail: it is new all the same."""
    everything = uuid.uuid4()
    async with box.db.session() as session:
        await insert_row(
            session, Folder, id=everything, account_id=box.account, imap_name="All Mail",
            special_use="all",
        )
    both = "<both@example.org>"
    await box.mail("in two places", ago=_LONG_AGO, folder=everything, message_id=both)
    await box.mail("in two places", ago=_LONG_AGO, message_id=both)
    await box.read()
    await box.deliver()
    assert await box.bell() == ["1 new message"]


async def test_an_alert_waits_for_a_run_that_waits_for_its_embedding(box: _Box) -> None:
    async with box.db.session() as session:
        await session.execute(
            text(
                "INSERT INTO pipeline_folder_state"
                " (folder_id, user_id, account_id, backfill_completed_at)"
                " VALUES (:f, :u, :a, now() - interval '1 day')"
            ),
            {"f": box.inbox, "u": box.person, "a": box.account},
        )
    message = await box.mail("not judged yet")
    with (await Scope.for_user(box.db, box.person)).unsealed():
        async with box.db.session() as session:
            assert await note_arrival(session, account_id=box.account, message_id=message)
        await box.settings.update_for_user(
            "mail", box.person, {"notify_wait_seconds": 600.0}, is_admin=False,
        )
    await box.read()
    await box.deliver()
    assert await box.bell() == []


async def test_a_transaction_that_commits_late_is_not_passed_over(box: _Box) -> None:
    """The second mail is there first; both are told, each once."""
    async with box.db.session() as slow:
        # Another folder: PostIMAP counts a folder's mail in its row.
        await box.mail("slow", session=slow, folder=box.junk)
        await box.mail("quick")
        await box.read()
        await slow.commit()
    await box.read()
    await box.deliver()
    assert sorted(await box.bell(), key=str) == ["quick", "slow"]


async def test_lines_gone_by_age_are_made_up_for_from_the_tables(box: _Box) -> None:
    await box.mail("before")
    await box.read()
    await box.deliver()
    async with box.db.session() as session:
        # The reader last looked three hours ago.
        await session.execute(
            text("UPDATE journal_cursors SET updated_at = now() - interval '3 hours' "
                 "WHERE account_id = :a"), {"a": box.account},
        )
    await box.mail("in the gap", ago=timedelta(hours=1), written=timedelta(days=2))
    await box.mail("from long before the gap", ago=timedelta(days=30))
    async with box.db.session() as session:
        await session.execute(text("SELECT journal_purge(clock_timestamp())"))
    await box.read()
    await box.deliver()
    assert sorted(await box.bell(), key=str) == ["1 new message", "before"]


async def test_the_words_of_an_alert_are_nowhere_in_its_row(box: _Box) -> None:
    await box.mail("Zuckerrübensirup")
    await box.read()
    async with box.db.session() as session:
        stored = await session.scalar(
            text("SELECT a::text FROM alerts a WHERE account_id = :a"), {"a": box.account},
        )
    assert stored is not None
    for form in ("Zuckerrübensirup", "Zuckerrübensirup".encode().hex(), "ada@example.org"):
        assert form not in stored


def test_the_invitation_reader_makes_up_for_a_gap_too() -> None:
    """Registered with a way to catch up, like the alerts reader."""
    options: dict[str, Any] = {}
    register_calendar(SimpleNamespace(  # type: ignore[arg-type]
        services=SimpleNamespace(db=None),
        journal=lambda name, handle, **given: options.update(given, name=name),
    ))
    assert options["name"] == "invitations" and options["catch_up"] is not None


async def _rows(box: _Box) -> list[Alert]:
    with (await Scope.for_user(box.db, box.person)).unsealed():
        async with box.db.session() as session:
            return list(await session.scalars(
                select(Alert).where(Alert.account_id == box.account)
            ))
