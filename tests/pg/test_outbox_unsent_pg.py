"""
A message that could not be sent, or whose sending is unclear, handed out again
with its text and files; one that was sent or may still go out is not.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import update

from mail_verdict.api.outbox import router as outbox_router
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Outbox
from mail_verdict.seal.keys import unsealed
from mail_verdict.settings.service import reset_settings_service
from tests.helpers.auth import act_as_owner_of_everything
from tests.helpers.sealed_pg import TEST_KEYS
from tests.pg.test_outbox_undo_send_api_pg import _seed_account_and_settings

pytestmark = pytest.mark.usefixtures("owner_keys")


@pytest.fixture()
def client(migrated_db: DatabaseConnection) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(outbox_router)
    act_as_owner_of_everything(app, migrated_db)
    with (
        TestClient(app) as c,
        patch("mail_verdict.api.outbox.get_db_connection", return_value=migrated_db),
    ):
        yield c
    reset_settings_service()


async def _set(
    db: DatabaseConnection, account_id: uuid.UUID, outbox_id: str, status: str,
    error_class: str | None,
) -> None:
    with unsealed(TEST_KEYS.ring_of_everything(), account_id):
        async with db.session() as session:
            await session.execute(
                update(Outbox).where(Outbox.id == uuid.UUID(outbox_id)).values(
                    status=status, error_class=error_class, error=error_class and "Why",
                )
            )


def test_a_given_up_message_comes_back_as_it_was_written_and_no_other_does(
    client: TestClient, migrated_db: DatabaseConnection,
) -> None:
    assert client.portal is not None
    account_id = client.portal.call(_seed_account_and_settings, migrated_db, 0.0)
    written = {
        "account_id": str(account_id), "kind": "send", "to": ["bo@example.com"],
        "bcc": ["cy@example.com"], "subject": "The plan", "body_text": "Read this",
        "body_html": '<p>Read <img src="cid:pic"><img src="https://seen.example/1.png"></p>',
        "in_reply_to": "<a@example.com>",
        "references": ["<z@example.com>", "<a@example.com>"],
        "inline_attachment_content_ids": [None, "pic"],
    }
    sent = client.post("/outbox", data={"data": json.dumps(written)}, files=[
        ("attachments", ("plan.pdf", b"%PDF", "application/pdf")),
        ("attachments", ("pic.png", b"png", "image/png")),
    ])
    assert sent.status_code == 201, sent.text
    outbox_id = sent.json()["id"]
    path = f"/outbox/{outbox_id}"

    for status in ("pending", "failed", "sent"):
        client.portal.call(_set, migrated_db, account_id, outbox_id, status, None)
        assert client.get(path).status_code == 409, status

    client.portal.call(_set, migrated_db, account_id, outbox_id, "dead", "unconfirmed")
    assert client.get(path).json()["may_have_been_sent"] is True
    client.portal.call(_set, migrated_db, account_id, outbox_id, "dead", "server_refused")
    back = client.get(path)
    assert back.status_code == 200, back.text
    body = back.json()
    assert body["may_have_been_sent"] is False
    assert body["cc"] is None
    for name in ("to", "bcc", "subject", "body_text", "in_reply_to", "references"):
        assert body[name] == written[name], name
    assert "cid:pic" in body["body_html"]
    # A composer draws it, and opening a mail again tells nobody.
    assert ' src="https://' not in body["body_html"] and "seen.example" in body["body_html"]
    files = {
        f["filename"]: (
            f["content_id"], client.get(f"{path}/attachments/{f['id']}").content,
        ) for f in body["attachments"]
    }
    assert files == {"plan.pdf": (None, b"%PDF"), "pic.png": ("pic", b"png")}
    assert client.get(f"/outbox/{uuid.uuid4()}").status_code == 404
