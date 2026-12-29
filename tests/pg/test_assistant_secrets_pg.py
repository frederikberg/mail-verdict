"""
The secrets of a chat: stored encrypted under a name, replaced by a new
value of the same name, removed or used up while the row stays, never
revealed past their lifetime, and the routes over them -- including a
secret request in the chat turning `filled` once its value arrives.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import select, update

from mail_verdict.api.assistant import owned_chat
from mail_verdict.api.assistant_secrets import router
from mail_verdict.assistant import secrets
from mail_verdict.assistant.setup import requests
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import AssistantSecret
from mail_verdict.seal.types import stored as stored_bytes
from tests.helpers.assistant_setup import (
    ChatKeys,
    SetupChat,
    chat_keys,
    close_setup_chat,
    new_setup_chat,
    setup_env,
)
from tests.helpers.sealed_pg import TEST_KEYS

__all__ = ["chat_keys", "setup_env"]


@pytest_asyncio.fixture()
async def setup_chat(
    migrated_db: DatabaseConnection, chat_keys: ChatKeys, setup_env: None,
) -> AsyncIterator[SetupChat]:
    yield await new_setup_chat(migrated_db, chat_keys)
    close_setup_chat()


async def _value(sc: SetupChat, name: str) -> str:
    return (await secrets.reveal(sc.db, chat_id=sc.chat_id, name=name)).get_secret_value()


@pytest.mark.asyncio
async def test_a_value_is_stored_sealed_and_revealed_only_while_set(
    setup_chat: SetupChat,
) -> None:
    sc = setup_chat
    stored = await secrets.store(sc.db, chat_id=sc.chat_id, name="password", value=SecretStr("v1"))
    assert stored.state == "set"
    async with sc.db.session() as session:
        raw = await session.scalar(
            select(stored_bytes(AssistantSecret.value)).where(AssistantSecret.chat_id == sc.chat_id)
        )
    assert raw is not None and b"v1" not in raw
    assert await _value(sc, "password") == "v1"

    await secrets.store(sc.db, chat_id=sc.chat_id, name="password", value=SecretStr("v2"))
    assert await _value(sc, "password") == "v2"
    assert [s.name for s in await secrets.list_for_chat(sc.db, sc.chat_id)] == ["password"]

    await secrets.mark_used(sc.db, chat_id=sc.chat_id, name="password", used_for="Gmail")
    (used,) = await secrets.list_for_chat(sc.db, sc.chat_id)
    assert (used.state, used.used_for) == ("used", "Gmail")
    with pytest.raises(secrets.SecretMissing):
        await secrets.reveal(sc.db, chat_id=sc.chat_id, name="password")

    # Typing it again makes it usable again, for a second attempt.
    await secrets.store(sc.db, chat_id=sc.chat_id, name="password", value=SecretStr("v3"))
    assert await _value(sc, "password") == "v3"
    await secrets.forget(sc.db, chat_id=sc.chat_id, name="password")
    (removed,) = await secrets.list_for_chat(sc.db, sc.chat_id)
    assert removed.state == "removed"
    with pytest.raises(secrets.SecretMissing):
        await secrets.reveal(sc.db, chat_id=sc.chat_id, name="password")


@pytest.mark.asyncio
async def test_a_value_past_its_lifetime_is_never_revealed_and_the_expiry_pass_drops_it(
    setup_chat: SetupChat,
) -> None:
    sc = setup_chat
    await secrets.store(sc.db, chat_id=sc.chat_id, name="old", value=SecretStr("o"))
    await secrets.store(sc.db, chat_id=sc.chat_id, name="fresh", value=SecretStr("f"))
    async with sc.db.session() as session:
        await session.execute(
            update(AssistantSecret)
            .where(AssistantSecret.chat_id == sc.chat_id, AssistantSecret.name == "old")
            .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        )

    with pytest.raises(secrets.SecretMissing):
        await secrets.reveal(sc.db, chat_id=sc.chat_id, name="old")
    states = {s.name: s.state for s in await secrets.list_for_chat(sc.db, sc.chat_id)}
    assert states == {"old": "expired", "fresh": "set"}

    await secrets.expire_secrets_once(sc.db)
    async with sc.db.session() as session:
        rows = dict(
            (
                await session.execute(
                    select(AssistantSecret.name, AssistantSecret.value)
                    .where(AssistantSecret.chat_id == sc.chat_id)
                )
            ).all()
        )
    assert rows["old"] is None and rows["fresh"] is not None
    assert any(
        event == "assistant.secrets" and data["chat_id"] == str(sc.chat_id)
        for _key, event, data in sc.ring.events
    )
    assert await _value(sc, "fresh") == "f"


@pytest.mark.asyncio
async def test_a_locked_persons_value_goes_in_time_too(setup_chat: SetupChat) -> None:
    sc = setup_chat
    await secrets.store(sc.db, chat_id=sc.chat_id, name="old", value=SecretStr("o"))
    async with sc.db.session() as session:
        await session.execute(
            update(AssistantSecret).where(AssistantSecret.chat_id == sc.chat_id)
            .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        )
    TEST_KEYS.lock(sc.user_id)
    try:
        await secrets.expire_secrets_once(sc.db)
    finally:
        TEST_KEYS.unlock(sc.user_id)
    sc.act()

    async with sc.db.session() as session:
        assert await session.scalar(
            select(AssistantSecret.value).where(AssistantSecret.chat_id == sc.chat_id)
        ) is None
    assert [s.state for s in await secrets.list_for_chat(sc.db, sc.chat_id)] == ["expired"]


def _client(sc: SetupChat) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(router, prefix="/api")

    async def mine(chat_id: uuid.UUID) -> uuid.UUID:
        if chat_id != sc.chat_id:
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="no such chat")
        return chat_id

    app.dependency_overrides[owned_chat] = mine
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


@pytest.mark.asyncio
async def test_the_routes_set_list_and_remove_a_secret_without_returning_it(
    setup_chat: SetupChat,
) -> None:
    sc = setup_chat
    base = f"/api/assistant/chats/{sc.chat_id}/secrets"
    async with _client(sc) as client:
        put = await client.put(base, json={"name": "password", "value": "route-value"})
        assert put.status_code == 200, put.text
        assert put.json()["state"] == "set" and "route-value" not in put.text
        listed = await client.get(base)
        assert [s["name"] for s in listed.json()] == ["password"]
        for name, status in (("password", 204), ("never-set", 404)):
            removed = await client.post(f"{base}/remove", json={"name": name})
            assert removed.status_code == status
        assert (await client.get(base)).json()[0]["state"] == "removed"


@pytest.mark.asyncio
async def test_saving_the_value_a_request_waits_for_fills_it_and_lets_the_assistant_go_on(
    setup_chat: SetupChat,
) -> None:
    sc = setup_chat
    asked = await requests.ask(
        chat_id=sc.chat_id, run_id=None, name="app_password", prompt="Enter the app password",
        field_label="App password", help_link=None,
    )
    other = await requests.ask(
        chat_id=sc.chat_id, run_id=None, name="smtp_password", prompt="And for sending",
        field_label="Password", help_link=None,
    )
    async with _client(sc) as client:
        put = await client.put(
            f"/api/assistant/chats/{sc.chat_id}/secrets",
            json={"name": "app_password", "value": "x"},
        )
    assert put.status_code == 200
    filled = {u["item_id"] for u in sc.writer.updated if u.get("state") == "filled"}
    assert filled == {asked}, f"only the request for that name is filled, not {other}"
    assert len(sc.writer.notes) == 1 and "app_password" in sc.writer.notes[0][1]
