"""
A secret's value stays out of everything a real assistant run touches.

An account-setup chat is driven through the real loop with the real setup
tools and a scripted model: the model asks for a password, the person types
it into the key field (the secrets route), the run carries on, lists the
secrets and tests the sign-in on servers outside the address's domain, which
waits for a yes; once the person approves it, PostIMAP's sign-in probe runs
and the server refuses the password. Then neither typed
value may appear in any request the model was sent (system prompt, tool
list, every message and tool result), in any item or text column of any
assistant_* table (the model's transcript included), in any event put on
the ring, in any response body, or in any log record.

`test_assistant_secret_leak.py` pushes the same values through the tools
without the loop; this one is what the model actually receives.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from testcontainers.core.container import DockerContainer

from mail_verdict.api import assistant as assistant_api
from mail_verdict.api.assistant_secrets import router as secrets_router
from mail_verdict.api.events import init_event_ring
from mail_verdict.assistant import runner as runs
from mail_verdict.assistant.model import FakeChatModel, fake_text, fake_tool_calls
from mail_verdict.assistant.setup import chat as setup_chat
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.settings.service import (
    get_settings_service,
    init_settings_service,
    reset_settings_service,
)
from tests.helpers.assistant_setup import RecordingRing, give_keys, setup_env, signing_in
from tests.helpers.auth import act_as, user_scope
from tests.helpers.pipeline_pg import insert_user
from tests.pg.test_assistant_loop_pg import _config
from tests.pg.test_assistant_secret_leak import (  # noqa: F401
    _column_texts,
    _Records,
    _sentinel,
    log_records,
)
from tests.setup.containers import DOVECOT_ALIAS, DOVECOT_IMAP_PORT

__all__ = ["setup_env", "signing_in"]


@pytest_asyncio.fixture()
async def run_env(
    signing_in: DatabaseConnection, setup_env: None, dovecot_container: DockerContainer,
) -> AsyncIterator[tuple[FastAPI, runs.AssistantRunner, FakeChatModel, RecordingRing, uuid.UUID]]:
    """The assistant routes and a runner with every real tool, over one
    database, with the setup chat's writer connected the way the server does."""
    await init_settings_service(signing_in)
    await get_settings_service().update("assistant", {"provider": "fake"})
    ring = RecordingRing()
    init_event_ring(ring)
    model = FakeChatModel()

    async def factory(settings: dict[str, Any], user_id: uuid.UUID) -> FakeChatModel:
        return model

    runner = runs.AssistantRunner(signing_in, _config(), model_factory=factory)
    runs.init_runner(runner)
    setup_chat.connect(runs.StoreChatWriter(signing_in))
    app = FastAPI()
    app.include_router(assistant_api.router)
    app.include_router(secrets_router)
    user_id = await insert_user(signing_in)
    await give_keys(user_id)
    act_as(app, user_scope(user_id))
    try:
        yield app, runner, model, ring, user_id
    finally:
        setup_chat.disconnect()
        runs.reset_runner()
        init_event_ring(None)  # type: ignore[arg-type]
        reset_settings_service()


@pytest.mark.asyncio
async def test_no_secret_value_reaches_the_model_the_items_events_responses_or_logs(
    run_env: tuple[FastAPI, runs.AssistantRunner, FakeChatModel, RecordingRing, uuid.UUID],
    signing_in: DatabaseConnection, log_records: _Records,  # noqa: F811
) -> None:
    app, runner, model, ring, user_id = run_env
    password, smtp_password = _sentinel(), _sentinel()
    bodies: list[str] = []
    address = f"leak-{uuid.uuid4().hex[:8]}@example.com"
    model.script += [
        fake_tool_calls(("ask", "request_secret", {
            "name": "password", "prompt": "Enter the password for this mailbox",
            "field_label": "Password",
        })),
        fake_text("I need your password; type it into the field below."),
        fake_tool_calls(("secrets", "list_secrets", {})),
        fake_tool_calls(("test", "test_mail_account", {
            "email": address, "display_name": f"Leak {address[:10]}", "imap_host": DOVECOT_ALIAS,
            "imap_port": DOVECOT_IMAP_PORT, "password_secret": "password",
            "smtp_host": "mailpit", "smtp_password_secret": "smtp_password",
        })),
        fake_text("The server refused that sign-in."),
    ]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t",
    ) as client:
        opened = await client.post("/assistant/chats", json={
            "starter": {"kind": "setup_mail", "email": address}, "text": f"Add {address}",
            "timezone": "Europe/Berlin",
        })
        bodies.append(opened.text)
        assert opened.status_code == 201, opened.text
        chat_id = opened.json()["id"]
        await runner.drain()

        # The person types the values into the key fields; the run carries on.
        for name, value in (("password", password), ("smtp_password", smtp_password)):
            saved = await client.put(
                f"/assistant/chats/{chat_id}/secrets", json={"name": name, "value": value},
            )
            bodies.append(saved.text)
            assert saved.status_code == 200, saved.text
        await runner.drain()

        # The test servers are not under the address's domain, so the
        # sign-in waits for a yes showing them; the person gives it.
        waiting = (await client.get(f"/assistant/chats/{chat_id}/items")).json()["items"]
        bodies.append(json.dumps(waiting))
        asked = next(i for i in waiting if i["kind"] == "confirmation" and i["state"] == "open")
        assert DOVECOT_ALIAS in json.dumps(asked), asked
        approved = await client.post(
            f"/assistant/chats/{chat_id}/items/{asked['id']}/answer",
            json={"decision": "approve"},
        )
        bodies.append(approved.text)
        assert approved.status_code == 200, approved.text
        await runner.drain()
        bodies.append((await client.get(f"/assistant/chats/{chat_id}/items")).text)
        bodies.append((await client.get(f"/assistant/chats/{chat_id}")).text)
        items = (await client.get(f"/assistant/chats/{chat_id}/items")).json()["items"]

    # The run went all the way through the real loop and tools.
    assert not model.script, "the scripted model was not asked every step"
    assert len(model.requests) == 5
    card = next(i for i in items if i["kind"] == "connection_test")
    assert card["state"] == "failed", card
    told = json.dumps(model.requests)
    assert "test_mail_account" in told and "list_secrets" in told

    surfaces = {
        "requests to the model": [json.dumps(r) for r in model.requests],
        "the chat's items and the model's transcript": await _column_texts(signing_in, user_id),
        "events": [repr(event) for event in ring.events],
        "response bodies": bodies,
        "logs": log_records.texts,
    }
    assert all(surfaces[name] for name in (
        "requests to the model", "the chat's items and the model's transcript", "events",
        "response bodies",
    ))
    for name, texts in surfaces.items():
        for value in (password, smtp_password):
            leaked = [text[:200] for text in texts if value in text]
            assert not leaked, f"a secret's value is in {name}: {leaked}"
