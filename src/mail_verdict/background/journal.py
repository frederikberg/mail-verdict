"""
Readers of PostIMAP's journal: whatever reacts to a change of mail, folders,
calendars or contacts.

A reader is a name, the event types it wants and a function. For every account
of every unlocked person it is given the changes in order, with that person's
scope open, and its position is stored once the function returned. So nothing
is missed while the server is down or the person is locked, and a change can
arrive a second time after a crash: the function has to be able to run twice.

- Changes made by PostIMAP mirroring a renumbered folder again (`replay`) are
  not new mail and are left out unless the reader asks for them.
- A function that raises is asked again, later and later; after a few times the
  changes are handed over one by one, and the one it fails on is left behind
  with an error in the log, so that one odd message never stops an account.
- After a gap -- lines removed by age, or a database restored from a backup --
  `catch_up` compares the reader's own state with the tables, and reading goes
  on from now.
- An open transaction that has written something holds up every reader, so a
  function commits before it calls anything over the network.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING

from sqlalchemy import text

from mail_verdict.auth.scope import Scope
from mail_verdict.background.people import opened
from mail_verdict.postimap.journal import (
    BEGINNING,
    Behind,
    Position,
    accounts_behind,
    lines_after,
    position_now,
    position_of,
    store_position,
)
from mail_verdict.postimap.listener import PostimapEvent
from mail_verdict.seal.errors import PersonLocked
from mail_verdict.seal.keys import unlocked

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection

    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.database.models import JournalLine

logger = logging.getLogger(__name__)

Handle = Callable[[Scope, Sequence[PostimapEvent]], Awaitable[None]]
CatchUp = Callable[[Scope, uuid.UUID], Awaitable[None]]

BATCH_LINES = 200
# Without a NOTIFY; the listener's makes the ordinary case immediate.
_POLL_SECONDS = 10.0
# A NOTIFY can arrive before its line may be read: look again this soon.
_AGAIN_SECONDS = (0.2, 0.5, 1.0, 2.0)
_TRIES_BEFORE_ONE_BY_ONE = 5
_LONGEST_PAUSE_SECONDS = 300.0


class JournalReader:
    """One reader, over all accounts of everybody who is unlocked."""

    def __init__(
        self, db: DatabaseConnection, name: str, handle: Handle, *, types: Sequence[str],
        catch_up: CatchUp | None = None, replays: bool = False,
    ) -> None:
        """
        Args:
            db: Database connection
            name: Names the reader's cursors: never change it
            handle: Given the scope and one account's changes, oldest first
            types: The event types it wants (`PostimapEvent.type`)
            catch_up: Given the scope and an account whose lines are partly
                gone; without one, what happened in the gap is left alone
            replays: Whether mail mirrored again counts as a change
        """
        self._db, self.name, self._handle = db, name, handle
        self._types, self._catch_up, self._replays = frozenset(types), catch_up, replays
        self._dav = any(t.startswith("dav_") for t in types)
        self._mail = any(not t.startswith("dav_") for t in types)
        self._arrivals = unlocked().arrivals()
        self._failures: dict[uuid.UUID, tuple[int, float]] = {}

    def nudge(self) -> None:
        """Something changed: look now rather than at the next poll."""
        self._arrivals.nudge()

    async def run(self) -> None:
        """Read until cancelled."""
        quick: list[float] = []
        while True:
            try:
                read = await self.read_once()
            except Exception:
                logger.exception("Reading the journal failed", extra={"consumer": self.name})
                read = False
            if read:
                quick = list(_AGAIN_SECONDS)
                continue
            pause = quick.pop(0) if quick else _POLL_SECONDS
            started = time.monotonic()
            await self._arrivals.wait(pause)
            if time.monotonic() - started < pause:
                quick = list(_AGAIN_SECONDS)

    async def read_once(self) -> bool:
        """
        Hand over one batch for each account that is behind.

        Returns:
            Whether anything was handled, so more may be waiting
        """
        async with self._db.session() as session:
            behind = await accounts_behind(
                session, self.name, unlocked().ready_people(), mail=self._mail, dav=self._dav,
            )
        handled = False
        for account in behind:
            _, not_before = self._failures.get(account.account_id, (0, 0.0))
            if time.monotonic() < not_before:
                continue
            handled = await self._read_account(account) or handled
        return handled

    async def _read_account(self, account: Behind) -> bool:
        async with self._db.session() as session:
            if account.state != "current":
                lines, reached = [], await position_now(session)
            else:
                lines = await lines_after(
                    session, account.account_id, account.position, BATCH_LINES,
                )
                if not lines:
                    return False
                reached = position_of(lines[-1])
        try:
            async with opened(self._db, account.user_id, account.account_id) as (scope, result):
                if account.state != "current":
                    logger.warning(
                        "Lines of the journal are gone; comparing with the tables instead",
                        extra={
                            "consumer": self.name, "account_id": str(account.account_id),
                            "state": account.state,
                        },
                    )
                    if self._catch_up is not None and account.position != BEGINNING:
                        await self._catch_up(scope, account.account_id)
                else:
                    await self._hand_over(scope, account, lines)
            if result.locked:
                return False
        except Exception:
            self._put_off(account)
            return False
        self._failures.pop(account.account_id, None)
        await self._store(account, reached)
        return True

    async def _hand_over(
        self, scope: Scope, account: Behind, lines: Sequence[JournalLine],
    ) -> None:
        wanted = [
            line for line in lines
            if line.type in self._types and (self._replays or not line.replay)
        ]
        if not wanted:
            return
        tries, _ = self._failures.get(account.account_id, (0, 0.0))
        if tries < _TRIES_BEFORE_ONE_BY_ONE:
            await self._handle(scope, [PostimapEvent.from_line(line) for line in wanted])
            return
        for line in wanted:
            try:
                await self._handle(scope, [PostimapEvent.from_line(line)])
            except PersonLocked:
                raise
            except Exception:
                logger.exception(
                    "Left a change behind that could not be handled",
                    extra={
                        "consumer": self.name, "account_id": str(account.account_id),
                        "seq": line.seq, "type": line.type,
                    },
                )

    def _put_off(self, account: Behind) -> None:
        tries = self._failures.get(account.account_id, (0, 0.0))[0] + 1
        pause = min(2.0 ** tries, _LONGEST_PAUSE_SECONDS)
        self._failures[account.account_id] = (tries, time.monotonic() + pause)
        logger.warning(
            "Could not handle changes; trying again later",
            extra={
                "consumer": self.name, "account_id": str(account.account_id), "attempt": tries,
                "delay": pause,
            },
            exc_info=True,
        )

    async def _store(self, account: Behind, reached: Position) -> None:
        async with self._db.session() as session:
            await store_position(
                session, self.name, account.account_id, account.user_id, reached,
            )


class JournalReaders:
    """All readers of one process. Only one replica reads at a time: whoever
    holds the advisory lock, for as long as its connection lives."""

    def __init__(self, db: DatabaseConnection, lock_key: int) -> None:
        """
        Args:
            db: Database connection
            lock_key: The lock of this process's readers
        """
        self._db, self._lock_key = db, lock_key
        self.readers: list[JournalReader] = []
        self._task: asyncio.Task[None] | None = None

    def add(
        self, name: str, handle: Handle, *, types: Sequence[str],
        catch_up: CatchUp | None = None, replays: bool = False,
    ) -> None:
        """Add a reader; see JournalReader."""
        if any(reader.name == name for reader in self.readers):
            raise ValueError(f"two journal readers are called {name}")
        self.readers.append(JournalReader(
            self._db, name, handle, types=types, catch_up=catch_up, replays=replays,
        ))

    def nudge(self) -> None:
        """Something changed."""
        for reader in self.readers:
            reader.nudge()

    async def start(self) -> None:
        """Start reading, once the lock is free."""
        if self.readers:
            self._task = asyncio.create_task(self._lead(), name="journal-readers")

    async def stop(self) -> None:
        """Stop every reader."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _lead(self) -> None:
        while True:
            try:
                async with self._db.lock_connection() as conn:
                    await self._read_while_leading(conn)
            except Exception:
                logger.exception("The journal readers stopped; starting again")
            await asyncio.sleep(_POLL_SECONDS / 2)

    async def _read_while_leading(self, conn: AsyncConnection) -> None:
        if not await conn.scalar(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": self._lock_key},
        ):
            return
        await conn.commit()
        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(reader.run(), name=f"journal-{reader.name}")
                for reader in self.readers
            ]
            try:
                while True:
                    await asyncio.sleep(_POLL_SECONDS)
                    # A lost connection has lost the lock: it raises here.
                    await conn.execute(text("SELECT 1"))
                    await conn.commit()
            finally:
                for task in tasks:
                    task.cancel()
