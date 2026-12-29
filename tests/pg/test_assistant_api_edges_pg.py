"""
The assistant's routes at their edges, against a real database: the technical
details of every kind of item, a chat opened from a glaciered mail, and what
an attachment upload needs and is bounded by.

Built on the loop test's harness (scripted model, test tools, runner).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import func, select, update

from mail_verdict.assistant.model import fake_text, fake_tool_calls
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    AssistantAttachment,
    GlacierMessage,
    User,
)
from tests.helpers.assistant_setup import setup_env
from tests.helpers.auth import act_as, user_scope
from tests.helpers.mail_rows import insert_row
from tests.helpers.pipeline_pg import own_account
from tests.pg.test_assistant_loop_pg import Harness, _call, harness  # noqa: F401

__all__ = ["setup_env"]


async def _details(harness: Harness, chat_id: uuid.UUID, item_id: str) -> dict[str, object]:  # noqa: F811
    async with harness.client() as client:
        response = await client.get(f"/assistant/chats/{chat_id}/items/{item_id}/details")
    assert response.status_code == 200, response.text
    body: dict[str, object] = response.json()
    return body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "card_kind"),
    [
        ("event.delete", "confirmation"),
        ("mail.send", "send_preview"),
        ("rules.change", "rule_proposal"),
    ],
)
async def test_the_details_of_a_card_that_waits_for_a_yes_are_readable(
    harness: Harness, kind: str, card_kind: str,  # noqa: F811
) -> None:
    harness.model.script += [_call(kind=kind), fake_text("Done.")]
    chat_id = await harness.chat()
    await harness.say(chat_id)
    await harness.runner.drain()
    card = (await harness.items(chat_id, card_kind))[0]

    details = await _details(harness, chat_id, card["id"])

    assert details["item_id"] == card["id"]
    assert details["calls"] == []


@pytest.mark.asyncio
async def test_the_details_of_an_activity_line_list_its_calls(
    harness: Harness,  # noqa: F811
) -> None:
    harness.model.script += [
        fake_tool_calls(("look-1", "look", {"query": "heater"})), fake_text("Nothing."),
    ]
    chat_id = await harness.chat()
    await harness.say(chat_id)
    await harness.runner.drain()
    activity = (await harness.items(chat_id, "activity"))[0]

    details = await _details(harness, chat_id, activity["id"])

    calls = details["calls"]
    assert isinstance(calls, list) and [c["tool"] for c in calls] == ["look"]


async def _glaciered_mail(db: DatabaseConnection, user_id: uuid.UUID) -> uuid.UUID:
    """A mail that lives only in the glacier, on an account `user_id` owns.
    Returns its id."""
    account_id, glacier_folder_id, mail_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with db.session() as session:
        await insert_row(
            session, Account, id=account_id, name=f"acct-{account_id}", key_holder_id=user_id,
            imap_host="imap.example.com", imap_port=993, imap_user="user@example.com",
            imap_password="pw", is_active=False,
        )
        now = datetime.now(timezone.utc)
        await insert_row(
            session, GlacierMessage,
            id=mail_id, account_id=account_id, folder_id=glacier_folder_id, thread_id=mail_id,
            message_id=f"<{mail_id}@example.com>", subject="Old invoice",
            from_addr="sender@example.com", raw_source=b"x", size_bytes=1,
            received_at=now, msg_key=f"msg-{mail_id}", state="glaciered",
            visible_at=now, glaciered_at=now,
        )
    await own_account(db, account_id, user_id)
    return mail_id


@pytest.mark.asyncio
async def test_a_chat_opens_from_a_glaciered_mail_of_the_callers_own_account(
    harness: Harness,  # noqa: F811
) -> None:
    mail_id = await _glaciered_mail(harness.db, harness.user_id)
    async with harness.session() as session:
        account_id = await session.scalar(
            select(GlacierMessage.account_id).where(GlacierMessage.id == mail_id)
        )
    body = {"starter": {"kind": "mail", "message_id": str(mail_id)}}

    async with harness.client() as client:
        act_as(harness.app, user_scope(harness.user_id, [account_id]))
        opened = await client.post("/assistant/chats", json=body)
        act_as(harness.app, user_scope(harness.user_id))
        refused = await client.post("/assistant/chats", json=body)

    assert opened.status_code == 201, opened.text
    assert refused.status_code == 403
    origin = opened.json()["origin"]
    assert origin is not None, opened.text
    assert (origin["id"], origin["label"], origin["missing"]) == (
        str(mail_id), "Old invoice", False,
    )


async def _upload(harness: Harness, chat_id: uuid.UUID) -> httpx.Response:  # noqa: F811
    async with harness.client() as client:
        return await client.post(
            f"/assistant/chats/{chat_id}/attachments",
            files={"file": ("pic.png", b"\x89PNG", "image/png")},
        )


@pytest.mark.asyncio
async def test_a_chat_holds_no_more_attachments_than_the_setting_allows(
    harness: Harness, setup_env: None,  # noqa: F811
) -> None:
    await harness.settings(max_attachments_per_chat=2)
    chat_id, other_chat = await harness.chat(), await harness.chat()

    first, second, third = [await _upload(harness, chat_id) for _ in range(3)]
    elsewhere = await _upload(harness, other_chat)

    assert (first.status_code, second.status_code) == (201, 201)
    assert third.status_code == 413
    assert elsewhere.status_code == 201


@pytest.mark.asyncio
async def test_a_user_the_assistant_is_off_for_cannot_upload(
    harness: Harness, setup_env: None,  # noqa: F811
) -> None:
    chat_id = await harness.chat()
    async with harness.session() as session:
        await session.execute(
            update(User).where(User.id == harness.user_id).values(assistant_enabled=False)
        )

    response = await _upload(harness, chat_id)

    assert response.status_code == 403
    assert response.json()["detail"] == "assistant_disabled"
    async with harness.session() as session:
        held = await session.scalar(
            select(func.count()).select_from(AssistantAttachment)
            .where(AssistantAttachment.chat_id == chat_id)
        )
    assert held == 0


@pytest.mark.asyncio
async def test_a_setup_chat_keeps_its_passwords_on_a_server_without_an_encryption_key(
    harness: Harness, setup_env: None, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """They are sealed with the person's own key, which the operator's setting
    has no part in."""
    from mail_verdict.config.loader import get_config

    monkeypatch.setattr(get_config().security, "encryption_key", "")

    async with harness.client() as client:
        opened = await client.post("/assistant/chats", json={
            "starter": {"kind": "setup_mail"}, "text": "Add my account",
            "secrets": [{"name": "password", "value": "pw"}],
        })

    assert opened.status_code == 201, opened.text
    assert [s["state"] for s in opened.json()["secrets"]] == ["set"]
