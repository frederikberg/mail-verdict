"""Background work done for people: their scope opened, the locked left out."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from typing import TYPE_CHECKING

from mail_verdict.auth.scope import Scope
from mail_verdict.seal.errors import PersonLocked
from mail_verdict.seal.keys import unlocked

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

logger = logging.getLogger(__name__)

PersonJob = Callable[[Scope], Awaitable[None]]


class Opened:
    """What `opened` reports: whether the person turned out to be locked."""

    locked = False


@contextlib.asynccontextmanager
async def opened(
    db: DatabaseConnection, user_id: uuid.UUID, account_id: uuid.UUID | None = None,
) -> AsyncIterator[tuple[Scope, Opened]]:
    """
    Act for one person: their scope, with their content open.

    A person who is locked, or whom something locked meanwhile, ends the block
    without an error: `Opened.locked` is then True after it. Any other
    exception passes.

    Args:
        db: Database connection
        user_id: Whom the work is for
        account_id: The mail or DAV account the block writes content for
    """
    result = Opened()
    scope = await Scope.for_user(db, user_id)
    try:
        with scope.unsealed(account_id):
            yield scope, result
    except PersonLocked:
        result.locked = True


class PersonTimer:
    """
    Runs a job for each unlocked person on an interval, and for somebody whose
    keys arrive at once.

    A job that fails for one person is logged and does not keep the others
    from theirs. Behind an advisory lock, like queue/notify.py's
    ReconciliationTimer, which is for work that belongs to nobody.
    """

    def __init__(
        self, db: DatabaseConnection, name: str, lock_key: int, job: PersonJob,
        interval_seconds: float,
    ) -> None:
        """
        Args:
            db: Database connection
            name: For the log
            lock_key: A key no other timer uses (tests/unit/test_lock_keys.py)
            job: Given the person's scope, with their content open. It names
                the account it writes content for: `sealing_for(account_id)`
            interval_seconds: Time between two runs for everybody
        """
        self._db, self._name, self._lock_key = db, name, lock_key
        self._job, self._interval = job, interval_seconds
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start the periodic loop."""
        self._task = asyncio.create_task(self._loop(), name=f"timer-{self._name}")

    async def stop(self) -> None:
        """Stop the periodic loop."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def run_once(self, people: Iterable[uuid.UUID] | None = None) -> bool:
        """
        Run the job for `people`, or for everybody who is unlocked.

        Returns:
            False if another replica held the lock instead
        """
        async with self._db.advisory_lock(self._lock_key) as acquired:
            if not acquired:
                return False
            for user_id in unlocked().ready_people() if people is None else people:
                try:
                    async with opened(self._db, user_id) as (scope, _):
                        await self._job(scope)
                except Exception:
                    logger.exception(
                        "Timer failed for one person",
                        extra={"timer": self._name, "user_id": str(user_id)},
                    )
        return True

    async def _loop(self) -> None:
        arrivals = unlocked().arrivals()
        next_run = time.monotonic()
        while True:
            due = time.monotonic() >= next_run
            if due:
                next_run = time.monotonic() + self._interval
            try:
                if due:
                    await self.run_once()
                arrived = await arrivals.wait(max(next_run - time.monotonic(), 0))
                if arrived:
                    await self.run_once(arrived)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Timer failed", extra={"timer": self._name})
                await asyncio.sleep(1)
