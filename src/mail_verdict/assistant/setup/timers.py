"""
The periodic work of setup: counting a passed card's first sync, and
dropping secrets past their lifetime. One advisory-locked timer each, safe with more than
one replica.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from mail_verdict.assistant.secrets import expire_secrets_once
from mail_verdict.assistant.setup.progress import progress_once
from mail_verdict.queue.notify import ReconciliationTimer

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

# Distinct from every other ReconciliationTimer's lock key in the process
# (tests/unit/test_lock_keys.py checks them all).
_PROGRESS_LOCK_KEY = 761_036_300
_SECRET_EXPIRY_LOCK_KEY = 761_036_400

# Short, so a card's "3 of 12 folders done" moves while the person looks
# at it; each pass is one small query.
_PROGRESS_INTERVAL_SECONDS = 15.0
_SECRET_EXPIRY_INTERVAL_SECONDS = 300.0


def create_timers(db: DatabaseConnection) -> list[ReconciliationTimer]:
    """The timers setup needs, not yet started."""

    async def progress() -> None:
        await progress_once(db)

    async def secrets() -> None:
        await expire_secrets_once(db)

    return [
        ReconciliationTimer(db, _PROGRESS_LOCK_KEY, progress, _PROGRESS_INTERVAL_SECONDS),
        ReconciliationTimer(db, _SECRET_EXPIRY_LOCK_KEY, secrets, _SECRET_EXPIRY_INTERVAL_SECONDS),
    ]
