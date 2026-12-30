"""
Work done for people: a locked person's waits and costs nothing, everybody
else's goes on, and it starts by itself when the keys arrive.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, cast

import pytest
import pytest_asyncio
from fastmcp import Client
from fastmcp.exceptions import ToolError
from sqlalchemy import Table, select, text

from mail_verdict.api.mcp_tools import mcp
from mail_verdict.auth.principal import Principal
from mail_verdict.auth.scope import Scope
from mail_verdict.background.journal import JournalReader
from mail_verdict.background.people import PersonTimer
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, Folder, JournalCursor, Message, WebhookDelivery
from mail_verdict.postimap.journal import position_now, store_position
from mail_verdict.postimap.listener import PostimapEvent
from mail_verdict.queue.work_queue import WorkQueue
from mail_verdict.queue.worker_loop import default_worker_loop
from mail_verdict.seal.keys import current_ring
from tests.helpers.auth import as_principal
from tests.helpers.mail_rows import insert_row
from tests.helpers.pipeline_pg import insert_user
from tests.helpers.sealed_pg import TEST_KEYS

_TIMER_KEY = 1


async def _until(condition: Callable[[], Awaitable[bool]]) -> None:
    async with asyncio.timeout(10):
        while not await condition():
            await asyncio.sleep(0.02)


async def _account(db: DatabaseConnection, person: uuid.UUID) -> uuid.UUID:
    account_id = uuid.uuid4()
    async with db.session() as session:
        await insert_row(session, Account, id=account_id, name="box", key_holder_id=person)
    return account_id


@pytest_asyncio.fixture()
async def two_people(migrated_db: DatabaseConnection) -> tuple[uuid.UUID, uuid.UUID]:
    """Two new people with an account each; the second one is locked."""
    unlocked, locked = await insert_user(migrated_db), await insert_user(migrated_db)
    for person in (unlocked, locked):
        TEST_KEYS.vault_of(person)
    TEST_KEYS.lock(locked)
    return unlocked, locked


class TestQueuedWork:
    @pytest.mark.asyncio
    async def test_a_locked_persons_waits_unspent_and_runs_when_the_keys_arrive(
        self, migrated_db: DatabaseConnection, two_people: tuple[uuid.UUID, uuid.UUID],
    ) -> None:
        unlocked, locked = two_people
        rows = {}
        for person in two_people:
            account_id = await _account(migrated_db, person)
            rows[person] = uuid.uuid4()
            async with migrated_db.session() as session:
                await insert_row(
                    session, WebhookDelivery, id=rows[person], user_id=person,
                    account_id=account_id, msg_key="m", name="hook", config={}, origin="live",
                    last_error=f"error of {person}", priority=-1,
                )
        queue = WorkQueue(migrated_db, cast("Table", WebhookDelivery.__table__))
        handled: dict[uuid.UUID, Any] = {}

        async def handle(row: Mapping[str, Any]) -> None:
            if row["id"] in rows.values():
                handled[row["id"]] = row["last_error"]
            await queue.complete(row["id"], worker_id="w", status="done")

        stop = asyncio.Event()
        loop = asyncio.create_task(default_worker_loop(
            queue, worker_id="w", stop_event=stop, batch_size=1, lease_seconds=30,
            handle_item=handle, poll_interval=30,
        ))
        try:
            await _until(lambda: _is(rows[unlocked] in handled))
            assert rows[locked] not in handled
            assert await _attempts(migrated_db, rows[locked]) == ("pending", 0)
            # The loop sleeps for half a minute now, unless the keys wake it.
            await asyncio.sleep(0.2)
            TEST_KEYS.unlock(locked)
            await _until(lambda: _is(rows[locked] in handled))
        finally:
            stop.set()
            loop.cancel()
        # The row's own sealed columns were opened with its person's keys.
        assert handled == {rows[p]: f"error of {p}" for p in two_people}

    @pytest.mark.asyncio
    async def test_people_take_turns_within_a_priority(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """Somebody back after a week has older work than everybody else; it
        does not go before all of theirs."""
        back, other, urgent = [await insert_user(migrated_db) for _ in range(3)]
        now = datetime.now(timezone.utc)
        plan = [
            *((back, 0, timedelta(days=7) - timedelta(minutes=n)) for n in range(5)),
            *((other, 0, timedelta(minutes=2 - n)) for n in range(2)),
            (urgent, -1, timedelta(0)), (urgent, 100, timedelta(days=30)),
        ]
        for person in (back, other, urgent):
            account_id = await _account(migrated_db, person)
            async with migrated_db.session() as session:
                for number, (whose, priority, age) in enumerate(plan):
                    if whose == person:
                        await insert_row(
                            session, WebhookDelivery, id=uuid.uuid4(), user_id=person,
                            account_id=account_id, msg_key=f"m{number}", name="hook", config={},
                            origin="live", priority=priority, next_attempt_at=now - age,
                        )
        queue = WorkQueue(migrated_db, cast("Table", WebhookDelivery.__table__))

        served = []
        while rows := await queue.claim_batch(
            worker_id="w", batch_size=1, lease_seconds=60, people=[back, other, urgent],
        ):
            [row] = rows
            served.append((row["user_id"], row["priority"], row["next_attempt_at"]))
            await queue.complete(row["id"], worker_id="w", status="done")

        assert [person for person, *_ in served[:5]] in (
            [urgent, back, other, back, other], [urgent, other, back, other, back],
        )
        assert [person for person, *_ in served[5:]] == [back] * 3 + [urgent]
        theirs = [at for person, _, at in served if person == back]
        assert theirs == sorted(theirs), "each person's own work stays in its order"

    @pytest.mark.parametrize("how", ["raise", "retry", "fail"])
    @pytest.mark.asyncio
    async def test_a_lock_in_the_middle_never_costs_an_attempt(
        self, migrated_db: DatabaseConnection, how: str,
    ) -> None:
        """A handler catches everything, as handlers do, and reports the
        failure: the queue refuses to charge a locked person for it."""
        person = await insert_user(migrated_db)
        account_id, row_id = await _account(migrated_db, person), uuid.uuid4()
        async with migrated_db.session() as session:
            await insert_row(
                session, WebhookDelivery, id=row_id, user_id=person, account_id=account_id,
                msg_key="m", name="hook", config={}, origin="live", priority=-1,
            )
        queue = WorkQueue(migrated_db, cast("Table", WebhookDelivery.__table__))
        stop = asyncio.Event()

        async def handle(row: Mapping[str, Any]) -> None:
            assert row["id"] == row_id
            TEST_KEYS.lock(person)
            stop.set()
            if how == "raise":
                current_ring().person_keys()
            elif how == "retry":
                await queue.retry(
                    row_id, worker_id="w", next_attempt_at=row["created_at"], last_error=None,
                )
            else:
                await queue.fail(row_id, worker_id="w", last_error="could not open it")

        await default_worker_loop(
            queue, worker_id="w", stop_event=stop, batch_size=1, lease_seconds=30,
            handle_item=handle,
        )
        assert await _attempts(migrated_db, row_id) == ("pending", 0)


async def _is(value: bool) -> bool:
    return value


async def _attempts(db: DatabaseConnection, row_id: uuid.UUID) -> tuple[str, int]:
    async with db.session() as session:
        row = (await session.execute(
            select(WebhookDelivery.status, WebhookDelivery.attempts)
            .where(WebhookDelivery.id == row_id)
        )).one()
    return row.status, row.attempts


class TestTimers:
    @pytest.mark.asyncio
    async def test_a_timer_leaves_out_the_locked_and_runs_for_them_on_arrival(
        self, migrated_db: DatabaseConnection, two_people: tuple[uuid.UUID, uuid.UUID],
    ) -> None:
        unlocked, locked = two_people
        ran: list[uuid.UUID] = []

        async def job(scope: Scope) -> None:
            ran.append(scope.require_user())
            if scope.user_id == unlocked:
                raise RuntimeError("one person's failure is not the next one's")

        timer = PersonTimer(migrated_db, "test", _TIMER_KEY, job, interval_seconds=60)
        await timer.start()
        try:
            await _until(lambda: _is(unlocked in ran))
            await asyncio.sleep(0.2)
            assert locked not in ran
            ran.clear()
            TEST_KEYS.unlock(locked)
            await _until(lambda: _is(locked in ran))
            # Everybody else is unlocked too, whom the tests before this one left.
            assert [person for person in ran if person in two_people] == [locked]
        finally:
            await timer.stop()


class TestTheJournal:
    @staticmethod
    async def _box(db: DatabaseConnection, person: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
        account_id, folder_id = await _account(db, person), uuid.uuid4()
        async with db.session() as session:
            await insert_row(
                session, Folder, id=folder_id, account_id=account_id, imap_name="INBOX",
                initial_sync_done=True,
            )
        return account_id, folder_id

    @staticmethod
    async def _mail(
        db: DatabaseConnection, box: tuple[uuid.UUID, uuid.UUID], subject: str,
        *, replay: bool = False,
    ) -> None:
        async with db.session() as session:
            if replay:
                await session.execute(text("SET LOCAL postimap.replay = 'on'"))
            await insert_row(
                session, Message, id=uuid.uuid4(), account_id=box[0], folder_id=box[1],
                thread_id=uuid.uuid4(), subject=subject,
            )

    @staticmethod
    def _reader(
        db: DatabaseConnection, seen: list[str], broken: Sequence[str] = (), **options: Any,
    ) -> JournalReader:
        async def handle(_scope: Scope, changes: Sequence[PostimapEvent]) -> None:
            for change in changes:
                async with db.session() as session:
                    envelope = await session.scalar(
                        select(Message.envelope).where(Message.id == uuid.UUID(change.id))
                    )
                if envelope["subject"] in broken:
                    raise RuntimeError("cannot handle this one")
                seen.append(envelope["subject"])

        return JournalReader(db, f"test-{uuid.uuid4()}", handle, types=["message"], **options)

    @staticmethod
    async def _read_all(reader: JournalReader) -> None:
        while await reader.read_once():
            pass

    @pytest.mark.asyncio
    async def test_a_locked_stretch_is_read_afterwards_in_order_and_once(
        self, migrated_db: DatabaseConnection, two_people: tuple[uuid.UUID, uuid.UUID],
    ) -> None:
        unlocked, locked = two_people
        boxes = {person: await self._box(migrated_db, person) for person in two_people}
        seen: list[str] = []
        reader = self._reader(migrated_db, seen)
        for subject in ("one", "two"):
            await self._mail(migrated_db, boxes[unlocked], f"open {subject}")
            await self._mail(migrated_db, boxes[locked], f"locked {subject}")
        await self._read_all(reader)
        mine = [s for s in seen if s and s.startswith(("open", "locked"))]
        assert mine == ["open one", "open two"]
        TEST_KEYS.unlock(locked)
        await self._read_all(reader)
        mine = [s for s in seen if s and s.startswith(("open", "locked"))]
        assert mine == ["open one", "open two", "locked one", "locked two"]

    @pytest.mark.asyncio
    async def test_mail_mirrored_again_is_not_new(self, migrated_db: DatabaseConnection) -> None:
        person = await insert_user(migrated_db)
        box = await self._box(migrated_db, person)
        await self._mail(migrated_db, box, "old mail again", replay=True)
        await self._mail(migrated_db, box, "new mail")
        announced: list[str] = []
        indexed: list[str] = []
        await self._read_all(self._reader(migrated_db, announced))
        await self._read_all(self._reader(migrated_db, indexed, replays=True))
        assert "new mail" in announced and "old mail again" not in announced
        assert "old mail again" in indexed

    @pytest.mark.asyncio
    async def test_one_change_nobody_can_handle_does_not_stop_the_account(
        self, migrated_db: DatabaseConnection, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        person = await insert_user(migrated_db)
        box = await self._box(migrated_db, person)
        for subject in ("before", "odd", "after"):
            await self._mail(migrated_db, box, subject)
        seen: list[str] = []
        reader = self._reader(migrated_db, seen, broken=["odd"])
        monkeypatch.setattr("mail_verdict.background.journal._LONGEST_PAUSE_SECONDS", 0.0)
        for _ in range(6):
            await reader.read_once()
        assert "after" in seen

    @pytest.mark.asyncio
    async def test_after_a_gap_the_reader_compares_and_goes_on_from_now(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        person = await insert_user(migrated_db)
        box = await self._box(migrated_db, person)
        compared: list[uuid.UUID] = []

        async def catch_up(_scope: Scope, account_id: uuid.UUID) -> None:
            compared.append(account_id)

        seen: list[str] = []
        reader = self._reader(migrated_db, seen, catch_up=catch_up)
        await self._mail(migrated_db, box, "read")
        await self._read_all(reader)
        await self._mail(migrated_db, box, "purged before it was read")
        async with migrated_db.session() as session:
            await session.execute(text("SELECT journal_purge(clock_timestamp())"))
        await self._read_all(reader)
        await self._mail(migrated_db, box, "afterwards")
        await self._read_all(reader)
        assert compared == [box[0]]
        assert [s for s in seen if s in ("read", "purged before it was read", "afterwards")] == [
            "read", "afterwards",
        ]

    @pytest.mark.asyncio
    async def test_a_cursor_from_another_database_is_not_trusted(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        person = await insert_user(migrated_db)
        box = await self._box(migrated_db, person)
        seen: list[str] = []
        reader = self._reader(migrated_db, seen)
        async with migrated_db.session() as session:
            ahead = (await position_now(session))._replace(xid=10**12, seq=1, tag=7)
            await store_position(session, reader.name, box[0], person, ahead)
        await self._read_all(reader)
        async with migrated_db.session() as session:
            stored = await session.scalar(
                select(JournalCursor.xid).where(
                    JournalCursor.consumer == reader.name, JournalCursor.account_id == box[0],
                )
            )
        assert stored is not None and stored < 10**12


@pytest.mark.asyncio
async def test_every_tool_of_a_locked_person_answers_the_same_way(
    migrated_db: DatabaseConnection, two_people: tuple[uuid.UUID, uuid.UUID],
) -> None:
    unlocked, locked = two_people
    await _account(migrated_db, unlocked)
    with as_principal(Principal(user_id=locked, subject="s", is_admin=False)):
        async with Client(mcp) as client:
            for tool in ("list_accounts", "list_folders"):
                with pytest.raises(ToolError, match='"detail": "locked"'):
                    await client.call_tool(tool, {})
    with as_principal(Principal(user_id=unlocked, subject="s", is_admin=False)):
        async with Client(mcp) as client:
            await client.call_tool("list_accounts", {})
