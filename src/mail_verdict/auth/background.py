"""What ways in need done without anybody asking (auth/ways_in.py)."""

from __future__ import annotations

from mail_verdict.auth.scope import Scope
from mail_verdict.auth.ways_in import get_ways_in
from mail_verdict.background.registry import Background

_CUSTODY_LOCK_KEY = 761_038_000
_SETTLE_LOCK_KEY = 761_038_001


async def _keep_custody_open() -> None:
    await get_ways_in().keep_custody_open()


async def _settle(scope: Scope) -> None:
    await get_ways_in().settle(scope.require_user())


def register(background: Background) -> None:
    """People in custody are unlocked by this server whenever their keys are
    gone; a visit that is over and a custody that may end are settled."""
    background.timer(_CUSTODY_LOCK_KEY, _keep_custody_open, every_seconds=5)
    background.person_timer("ways-in", _SETTLE_LOCK_KEY, _settle, every_seconds=3600)
