"""
"Not spam" on a message in Junk files it back to the inbox even when no
verdict was ever recorded for it -- mail the provider's own filter puts in
Junk is never classified -- and a message outside Junk is not moved, which
the answer says (applied=false) instead of claiming a rescue.
"""

from __future__ import annotations

import functools
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from mail_verdict.api.mails import account_router, router
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Message
from mail_verdict.database.repository import VerdictRepository
from mail_verdict.spam.feedback import SpamFeedbackHandler
from tests.helpers.auth import act_as_owner_of_everything
from tests.pg.test_bulk_actions_and_outbox import _seed_account_two_folders, _seed_messages


@pytest.fixture()
def client(migrated_db: DatabaseConnection) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(router)
    app.include_router(account_router)
    act_as_owner_of_everything(app, migrated_db)
    with TestClient(app) as c:
        yield c


async def _seed(
    db: DatabaseConnection, *, in_junk: bool,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A message with no verdict in Junk or in the inbox: (message, inbox, junk)."""
    async with db.session() as session:
        account_id, inbox_id, junk_id = await _seed_account_two_folders(session)
        (message_id,) = await _seed_messages(
            session, account_id, junk_id if in_junk else inbox_id, 1,
        )
        await session.commit()
    return message_id, inbox_id, junk_id


async def _folder_of(db: DatabaseConnection, message_id: uuid.UUID) -> uuid.UUID:
    async with db.session() as session:
        return (
            await session.execute(select(Message.folder_id).where(Message.id == message_id))
        ).scalar_one()


def _not_spam(
    client: TestClient, db: DatabaseConnection, message_id: uuid.UUID,
) -> dict[str, object]:
    processor = SimpleNamespace(feedback=SpamFeedbackHandler(db, VerdictRepository(db)))
    with patch("mail_verdict.api.mails.get_db_connection", return_value=db), \
         patch("mail_verdict.spam.processor.get_spam_processor", return_value=processor):
        resp = client.post(f"/messages/{message_id}/action", json={"action": "not_spam"})
    assert resp.status_code == 200, resp.text
    body: dict[str, object] = resp.json()
    return body


def test_a_junk_message_without_a_verdict_goes_to_the_inbox(
    client: TestClient, migrated_db: DatabaseConnection,
) -> None:
    message_id, inbox_id, junk_id = client.portal.call(
        functools.partial(_seed, in_junk=True), migrated_db,
    )
    assert client.portal.call(_folder_of, migrated_db, message_id) == junk_id

    body = _not_spam(client, migrated_db, message_id)

    assert body["applied"] is True
    assert client.portal.call(_folder_of, migrated_db, message_id) == inbox_id


def test_a_message_outside_junk_stays_and_the_answer_says_nothing_moved(
    client: TestClient, migrated_db: DatabaseConnection,
) -> None:
    message_id, inbox_id, _junk_id = client.portal.call(
        functools.partial(_seed, in_junk=False), migrated_db,
    )

    body = _not_spam(client, migrated_db, message_id)

    assert body["success"] is True
    assert body["applied"] is False
    assert client.portal.call(_folder_of, migrated_db, message_id) == inbox_id
