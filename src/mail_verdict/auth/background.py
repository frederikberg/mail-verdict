"""What ways in need done without anybody asking (auth/ways_in.py)."""

from __future__ import annotations

import asyncio
import logging
import uuid

from mail_verdict.alerts.access_key_refused import tell_what_was_kept
from mail_verdict.auth.scope import Scope
from mail_verdict.auth.ways_in import get_ways_in
from mail_verdict.background.registry import Background
from mail_verdict.seal.errors import PersonLocked
from mail_verdict.seal.reseal import reseal

logger = logging.getLogger(__name__)

_CUSTODY_LOCK_KEY = 761_038_000
_SETTLE_LOCK_KEY = 761_038_001
_RESEAL_LOCK_KEY = 761_038_002
# After a change of locks; what is still left then waits for the timer.
_RESEAL_AGAIN_SECONDS = (10, 20, 30, 60, 120)
_OPEN_LOCK_KEY = 761_038_003


def register(background: Background) -> None:
    """People in custody are unlocked by this server whenever their keys are
    gone; a visit that is over and a custody that may end are settled, and what
    an access key was refused while its person was locked is told; and content
    is sealed again after somebody changed all their locks, at once and then
    until no retired key is left. Every minute it is written down whose mail is
    open, which is how an outage knows its beginning."""
    db = background.services.db
    running: set[asyncio.Task[None]] = set()

    async def keep_custody_open() -> None:
        await get_ways_in().keep_custody_open()

    async def note_open() -> None:
        await get_ways_in().note_open()

    async def settle(scope: Scope) -> None:
        await get_ways_in().settle(scope.require_user())
        await tell_what_was_kept(scope.require_user())

    async def seal_again(scope: Scope) -> None:
        await reseal(db, scope)

    async def seal_again_now(user_id: uuid.UUID) -> None:
        try:
            # The sync service moves its tables meanwhile, so the keys of the
            # accounts go a little later than the person's.
            for wait in (*_RESEAL_AGAIN_SECONDS, None):
                scope = await Scope.for_user(db, user_id)
                with scope.unsealed():
                    if await reseal(db, scope) or wait is None:
                        return
                await asyncio.sleep(wait)
        except PersonLocked:
            pass
        except Exception:
            logger.exception("Sealing a person's content again failed",
                             extra={"user_id": str(user_id)})

    def renewed(user_id: uuid.UUID) -> None:
        task = asyncio.create_task(seal_again_now(user_id), name="reseal")
        running.add(task)
        task.add_done_callback(running.discard)

    background.timer(_CUSTODY_LOCK_KEY, keep_custody_open, every_seconds=5)
    background.timer(_OPEN_LOCK_KEY, note_open, every_seconds=60)
    background.person_timer("ways-in", _SETTLE_LOCK_KEY, settle, every_seconds=3600)
    background.person_timer("reseal", _RESEAL_LOCK_KEY, seal_again, every_seconds=600)
    if background.process == "web":
        get_ways_in().on_renewed = renewed
