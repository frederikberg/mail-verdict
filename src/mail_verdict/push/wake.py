"""
Getting people's keys back after everything restarted at once.

The keys live in memory only (seal/keeper.py). When the last copy is gone, one
of the person's devices has to show its secret, and a device that is asleep
has to be woken for it. `WakeLadder` does that, one step after another and
only while the person's keys are missing:

- `silent`: a push nobody sees. The device unlocks in the background.
- `quiet`: a notification without a sound, whose app unlocks before it shows
  it and writes what came of it.
- `plain`: one ordinary notification asking the person to open the app. Once
  per outage, however often the server restarts in it (`users.asked_to_open_at`).

Somebody whose keys only the keeper lost, while this server still has them,
gets the silent step alone: their mail goes on.

No push carries anything of the person or of this server, since nobody's key is
there to encrypt it with. What a phone is sent is docs/unlock.md's *Wake pushes*.
All steps share one collapse id, so a device shows one notification at most, and
once the person is unlocked their other devices are woken to take it back.

A step no device could be reached for is tried again; until one of them was
reached the ordinary notification counts as not sent.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import func, select, update

from mail_verdict.database.models import Opener, PushSubscription, User
from mail_verdict.database.repository import PushSubscriptionRepository
from mail_verdict.push.relay import RelayOutcome, get_relay_client_if_ready
from mail_verdict.seal.keeper import get_key_service
from mail_verdict.seal.keys import unlocked

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.push.vapid import VapidKeyRepository

logger = logging.getLogger(__name__)

LOCK_KEY = 761_041_000
TICK_SECONDS = 5.0

COLLAPSE_ID = "mv-unlock"

Step = Literal["silent", "quiet", "plain"]

# After how long without the keys each step is due. The first leaves a moment
# for devices that are connected and for this server to become reachable: a
# phone gets few silent pushes, and one that finds nobody is a wasted one.
STEPS: tuple[tuple[Step, float], ...] = (("silent", 10.0), ("quiet", 90.0), ("plain", 900.0))

# How long a push may wait for a device that is switched off.
_TTL_SECONDS: dict[Step, int] = {
    "silent": 600, "quiet": 900, "plain": int(timedelta(days=1).total_seconds()),
}
_RETRY_SECONDS = (60.0, 120.0, 300.0, 900.0)
_SENDS_AT_ONCE = 8

# What a browser shows when its service worker has nothing better to say.
_WORDS: dict[Step, str] = {
    "silent": "", "quiet": "Catching up after a restart. This continues by itself.",
    "plain": "Open MailVerdict to keep receiving mail.",
}


def wake_blob(step: Step) -> str:
    """What a phone's notification carries: readable, and naming nobody."""
    return base64.b64encode(
        json.dumps({"v": 1, "wake": "keys", "step": step}, separators=(",", ":")).encode()
    ).decode()


def wake_message(step: Step) -> dict[str, Any]:
    """The same for a device reached by Web Push."""
    return {
        "type": "wake", "v": 1, "wake": "keys", "step": step, "title": "MailVerdict",
        "body": _WORDS[step], "url": "/", "tag": COLLAPSE_ID, "kind": "wake",
    }


@dataclass
class _Climb:
    """How far one person's outage has come."""

    since: float
    is_locked: bool
    # How many of STEPS were taken.
    taken: int = 0
    # Whether a notification may be lying on a device.
    is_shown: bool = False
    # The devices the last step did not reach, and when they are tried again.
    missed: frozenset[uuid.UUID] = frozenset()
    tries: int = 0
    retry_at: float = field(default=0.0)


class WakeLadder:
    """Everybody whose keys are missing, and the steps taken for them."""

    def __init__(
        self, db: DatabaseConnection, vapid: VapidKeyRepository, *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """
        Args:
            db: Database connection
            vapid: This server's Web Push identity
            clock: Seconds that only go up
        """
        self._db, self._vapid, self._clock = db, vapid, clock
        self._climbs: dict[uuid.UUID, _Climb] = {}
        self._asked: set[uuid.UUID] | None = None
        self._sends = asyncio.Semaphore(_SENDS_AT_ONCE)

    async def tick(self) -> None:
        """Take every step that is due."""
        if self._asked is None:
            async with self._db.session() as session:
                self._asked = set(await session.scalars(
                    select(User.id).where(User.asked_to_open_at.is_not(None))
                ))
        missing = await self._missing()
        if missing is None:
            return
        back = (self._climbs.keys() | self._asked) - missing
        await asyncio.gather(*(self._over(user_id) for user_id in back))
        await asyncio.gather(*(self._climb(user_id) for user_id in missing))

    async def wake(self, user_id: uuid.UUID) -> None:
        """Wake a locked person's devices now, silently, for a reason of its
        own: one of theirs has something to answer."""
        await self._send(user_id, "silent")

    async def _missing(self) -> set[uuid.UUID] | None:
        """Whose devices should unlock; None while the keeper cannot say.
        Nobody who was set aside or is in custody: this server unlocks those
        in custody itself."""
        keys = get_key_service()
        if keys.without_keys is None:
            return None
        if not keys.without_keys:
            return set()
        in_custody = select(Opener.id).where(
            Opener.user_id == User.id, Opener.kind == "custody",
        )
        async with self._db.session() as session:
            return set(await session.scalars(select(User.id).where(
                User.id.in_(keys.without_keys), User.parked_at.is_(None),
                User.disabled.is_(False), ~in_custody.exists(),
            )))

    async def _climb(self, user_id: uuid.UUID) -> None:
        now, is_locked = self._clock(), unlocked().vault_of(user_id) is None
        climb = self._climbs.get(user_id)
        if climb is None or (is_locked and not climb.is_locked):
            climb = self._climbs[user_id] = _Climb(since=now, is_locked=is_locked)
        assert self._asked is not None
        # Somebody asked already is not told less urgently afterwards.
        steps = STEPS if is_locked and user_id not in self._asked else STEPS[:1]
        due = sum(now - climb.since >= after for _, after in steps)
        if due > climb.taken:
            climb.taken, climb.tries, only = due, 0, None
        elif climb.missed and now >= climb.retry_at:
            only = climb.missed
        else:
            return
        step = STEPS[climb.taken - 1][0]
        outcomes = await self._send(user_id, step, only)
        reached = RelayOutcome.DELIVERED in outcomes.values()
        climb.is_shown |= reached and step != "silent"
        climb.missed = frozenset(
            device for device, outcome in outcomes.items() if outcome is RelayOutcome.FAILED
        )
        climb.retry_at = now + _RETRY_SECONDS[min(climb.tries, len(_RETRY_SECONDS) - 1)]
        climb.tries += 1
        if step == "plain" and reached:
            self._asked.add(user_id)
            await self._note_asked(user_id, True)

    async def _over(self, user_id: uuid.UUID) -> None:
        """The keys are back: no further step, and what a device may still
        show is taken back."""
        assert self._asked is not None
        climb = self._climbs.pop(user_id, None)
        if (climb is not None and climb.is_shown) or user_id in self._asked:
            await self._send(user_id, "silent", take_back=True)
        if user_id in self._asked:
            await self._note_asked(user_id, False)
            self._asked.discard(user_id)

    async def _note_asked(self, user_id: uuid.UUID, asked: bool) -> None:
        async with self._db.session() as session:
            await session.execute(
                update(User).where(User.id == user_id)
                .values(asked_to_open_at=func.now() if asked else None)
                .execution_options(synchronize_session=False)
            )

    async def _send(
        self, user_id: uuid.UUID, step: Step, only: Collection[uuid.UUID] | None = None, *,
        take_back: bool = False,
    ) -> dict[uuid.UUID, RelayOutcome]:
        """One step to each device it is for, or to `only` those."""
        repo = PushSubscriptionRepository(self._db)
        devices = [
            device for device in await repo.list_to_wake(user_id, browsers=step != "silent")
            if only is None or device.id in only
        ]
        outcomes = dict(zip(
            (device.id for device in devices),
            await asyncio.gather(*(self._send_one(d, step, take_back) for d in devices)),
        ))
        for device_id, outcome in outcomes.items():
            if outcome is RelayOutcome.GONE:
                await repo.delete(device_id)
            elif outcome is RelayOutcome.FAILED:
                await repo.mark_failed(device_id)
        logger.info("Woke a person's devices", extra={
            "user_id": str(user_id), "devices": len(devices), "kind": step,
        })
        return outcomes

    async def _send_one(
        self, device: PushSubscription, step: Step, take_back: bool,
    ) -> RelayOutcome:
        # Imported here: push.send reaches this module's importers.
        from mail_verdict.push.send import post_webpush

        async with self._sends:
            try:
                if device.transport != "native":
                    message = (
                        {"type": "read-sync", "resolved": [COLLAPSE_ID]} if take_back
                        else wake_message(step)
                    )
                    return await post_webpush(
                        self._vapid, device, message, ttl_seconds=_TTL_SECONDS[step],
                    )
                relay = get_relay_client_if_ready()
                if relay is None or not relay.allows(device.relay_url):
                    return RelayOutcome.FAILED
                return await relay.send_wake(
                    device, blob=None if step == "silent" else wake_blob(step),
                    collapse_id=COLLAPSE_ID, ttl_seconds=_TTL_SECONDS[step],
                )
            except Exception:
                logger.exception("Waking a device failed", extra={"device_id": str(device.id)})
                return RelayOutcome.FAILED

