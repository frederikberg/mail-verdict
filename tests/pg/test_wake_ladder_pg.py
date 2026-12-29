"""
Waking devices after a total outage, step by step, with a clock and a relay of
the test's own.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, update

from mail_verdict.config.loader import PushConfig
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import KeyHolder, Opener, User
from mail_verdict.database.repository import PushSubscriptionRepository
from mail_verdict.push import relay, wake
from mail_verdict.push.relay import RelayClient
from mail_verdict.push.vapid import VapidKeyRepository
from mail_verdict.push.wake import WakeLadder
from mail_verdict.seal.keeper import KeyService
from mail_verdict.seal.keys import unsealed
from tests.helpers.enrolment import enrol, key_service
from tests.helpers.pipeline_pg import insert_user
from tests.helpers.sealed_pg import TEST_KEYS
from tests.setup.keeper import RunningKeeper

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("instance_key")]

_RELAY = "https://relay.example"


class _World:
    """The ladder, what it is told is missing, and what the relay was sent."""

    def __init__(self, db: DatabaseConnection, key: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.db, self.now, self.sent = db, 0.0, []
        self.answers: list[int] = []
        self.keys = SimpleNamespace(without_keys=frozenset())
        self.relay = RelayClient(
            encryption_key=key, transport=httpx.MockTransport(self._answer),
            config=PushConfig(
                relay_urls=[_RELAY], relay_app="mailverdict", relay_timeout_seconds=5.0,
                read_sync_min_interval_seconds=600.0, webpush_timeout_seconds=5.0,
            ),
        )
        monkeypatch.setattr(relay, "_relay_client", self.relay)
        monkeypatch.setattr(wake, "get_key_service", lambda: self.keys)
        self.browser = AsyncMock()
        monkeypatch.setattr("mail_verdict.push.send.webpush_async", self.browser)
        self.ladder = self.restarted()

    sent: list[dict[str, Any]]

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(json.loads(request.content))
        return httpx.Response(self.answers.pop(0) if self.answers else 202)

    def restarted(self) -> WakeLadder:
        """A server process that knows nothing but the database."""
        self.ladder = WakeLadder(
            self.db, VapidKeyRepository(self.db, "00" * 32), clock=lambda: self.now,
        )
        return self.ladder

    async def phone(self, user_id: uuid.UUID) -> str:
        """Register a phone; returns its relay ticket."""
        ticket = f"ticket-{uuid.uuid4()}"
        with unsealed(TEST_KEYS.ring_of_everything(user_id)):
            await PushSubscriptionRepository(self.db).upsert_native(
                user_id, installation_id=uuid.uuid4(), relay_url=_RELAY,
                encrypted_relay_ticket=self.relay.seal_ticket(ticket),
                content_key=os.urandom(32), label="Phone", muted_channels=["mail", "system"],
            )
        return ticket

    def lose(self, user_id: uuid.UUID) -> None:
        """Every copy of the keys is gone."""
        TEST_KEYS.lock(user_id)
        self.keys.without_keys = frozenset({user_id})

    def unlock(self, user_id: uuid.UUID) -> None:
        """One of the person's devices unlocked."""
        TEST_KEYS.unlock(user_id)
        self.keys.without_keys = frozenset()

    async def at(self, seconds: float) -> list[tuple[str, str | None]]:
        """Let time pass; returns what the relay was sent: type and step."""
        self.sent.clear()
        while self.now < seconds:
            self.now = min(self.now + wake.TICK_SECONDS, seconds)
            await self.ladder.tick()
        assert all(push["collapse_id"] == "mv-unlock" for push in self.sent)
        return [(push["type"], _step(push)) for push in self.sent]


def _step(push: dict[str, Any]) -> str | None:
    if "blob" not in push:
        return None
    content = json.loads(base64.b64decode(push["blob"]))
    assert content == {"v": 1, "wake": "keys", "step": content["step"]}
    return str(content["step"])


@pytest_asyncio.fixture()
async def world(
    migrated_db: DatabaseConnection, instance_key: str, monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_World]:
    async with migrated_db.session() as session:
        # Nobody of an earlier test is owed a notice to be taken back.
        await session.execute(update(User).values(asked_to_open_at=None))
    yield _World(migrated_db, instance_key, monkeypatch)
    TEST_KEYS._locked.clear()


async def test_the_three_steps_and_nothing_after(world: _World) -> None:
    ada = await insert_user(world.db)
    await world.phone(ada)
    world.lose(ada)
    assert await world.at(20) == [("background", None)]
    assert await world.at(80) == []
    assert await world.at(120) == [("alert", "quiet")]
    assert await world.at(890) == []
    assert await world.at(920) == [("alert", "plain")]
    assert await world.at(5000) == []


async def test_somebody_who_unlocks_early_gets_no_further_step(world: _World) -> None:
    ada = await insert_user(world.db)
    await world.phone(ada)
    world.lose(ada)
    assert await world.at(20) == [("background", None)]
    world.unlock(ada)
    assert await world.at(2000) == []


async def test_after_the_unlock_the_other_devices_take_the_notice_back(world: _World) -> None:
    ada = await insert_user(world.db)
    await world.phone(ada)
    world.lose(ada)
    await world.at(1000)
    world.unlock(ada)
    assert await world.at(1010) == [("background", None)]
    # The next outage is told of from the start again.
    world.lose(ada)
    assert await world.at(3000) == [("background", None), ("alert", "quiet"), ("alert", "plain")]


async def test_a_server_that_restarts_again_and_again_asks_once(world: _World) -> None:
    ada = await insert_user(world.db)
    await world.phone(ada)
    world.lose(ada)
    await world.at(1000)
    world.restarted()
    assert await world.at(3000) == [("background", None)]


async def test_an_unreachable_relay_is_tried_again_until_somebody_was_told(world: _World) -> None:
    ada = await insert_user(world.db)
    await world.phone(ada)
    world.lose(ada)
    await world.at(890)
    world.answers = [503, 503]
    assert await world.at(1300) == [("alert", "plain")] * 3
    assert await world.at(5000) == []


async def test_keys_only_the_keeper_lost_wake_in_silence(world: _World) -> None:
    """This server still has them, so mail goes on and there is nothing to say."""
    ada = await insert_user(world.db)
    await world.phone(ada)
    world.keys.without_keys = frozenset({ada})
    assert await world.at(2000) == [("background", None)]
    # A restart now loses them here too: that is an outage of its own.
    world.lose(ada)
    assert await world.at(2200) == [("background", None), ("alert", "quiet")]


async def test_who_is_never_woken(world: _World) -> None:
    """Somebody in custody, whom this server unlocks; a mailbox set aside; and
    everybody while no copy of the key service can say what it holds."""
    custody, parked, owner = [await insert_user(world.db) for _ in range(3)]
    for person in (custody, parked, owner):
        await world.phone(person)
    async with world.db.session() as session:
        session.add(KeyHolder(id=custody, generation=1, key_id=custody.hex))
        await session.flush()
        session.add(Opener(
            user_id=custody, kind="custody", public=b"p", sealed=b"s", tag=b"t",
            held_secret=b"h",
        ))
        await session.execute(
            update(User).where(User.id == parked)
            .values(parked_for=owner, parked_at=User.created_at)
        )
    world.keys.without_keys = frozenset({custody, parked})
    assert await world.at(1000) == []
    world.lose(owner)
    world.keys.without_keys = None  # type: ignore[assignment]
    assert await world.at(3000) == []


async def test_a_browser_hears_from_the_second_step_and_nothing_it_is_sent_names_anybody(
    world: _World,
) -> None:
    ada = await insert_user(world.db)
    with unsealed(TEST_KEYS.ring_of_everything(ada)):
        await PushSubscriptionRepository(world.db).upsert(
            ada, endpoint=f"https://push.example/{uuid.uuid4()}", p256dh="p", auth="a",
            label="Firefox",
        )
    world.lose(ada)
    await world.at(80)
    world.browser.assert_not_awaited()
    await world.at(1000)
    messages = [json.loads(call.kwargs["data"]) for call in world.browser.await_args_list]
    assert [m["step"] for m in messages] == ["quiet", "plain"]
    assert all(m["type"] == "wake" and m["tag"] == "mv-unlock" for m in messages)
    async with world.db.session() as session:
        asked = await session.scalar(select(User.asked_to_open_at).where(User.id == ada))
    assert asked is not None


async def test_with_the_real_key_service_an_outage_starts_the_ladder_and_an_unlock_ends_it(
    world: _World, keeper: RunningKeeper, tables_url: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The keeper forgets everybody and the server restarts with it."""
    ada = await insert_user(world.db)
    ticket = await world.phone(ada)
    async with key_service(world.db, tables_url, keeper) as (service, _):
        way_in = await enrol(service, ada)
        await service.refresh()
        assert ada not in (service.without_keys or ())
    keeper.forget()
    async with key_service(world.db, tables_url, keeper) as (service, held):
        monkeypatch.setattr(wake, "get_key_service", lambda: service)
        monkeypatch.setattr(wake, "unlocked", lambda: held)
        await _until_told(service, ada, missing=True)
        await world.at(100)
        mine = [_step(push) for push in world.sent if push["ticket"] == ticket]
        assert mine == [None, "quiet"]
        await service.unlock(ada, way_in.opener_id, way_in.secret)
        await _until_told(service, ada, missing=False)
        await world.at(2000)
        mine = [push["type"] for push in world.sent if push["ticket"] == ticket]
        assert mine == ["background"], "taken back, and no further step"


async def _until_told(service: KeyService, user_id: uuid.UUID, *, missing: bool) -> None:
    for _ in range(120):
        await service.refresh()
        if service.without_keys is not None and (user_id in service.without_keys) is missing:
            return
        await asyncio.sleep(0.5)
    raise AssertionError("the key service never noticed")
