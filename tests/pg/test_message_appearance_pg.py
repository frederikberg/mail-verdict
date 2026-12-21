"""
The reading routes return a body as written unless a client asks for the
adaptive form, and the reply and forward quote never carries it: every
existing caller (older phone builds, the assistant, the composer) must see
exactly what it saw before the adaptive form existed.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from mail_verdict.api.mails import router as mails_router
from mail_verdict.core.image_sanitizer import strip_remote_images
from mail_verdict.core.sanitizer import sanitize_email_html
from mail_verdict.database.connection import DatabaseConnection
from tests.helpers.auth import act_as_owner_of_everything

FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "emails" / "appearance"
    / "white-card-on-grey.html"
)


@pytest.fixture()
def client(migrated_db: DatabaseConnection) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(mails_router)
    act_as_owner_of_everything(app, migrated_db)
    with TestClient(app) as c:
        yield c


async def _seed(migrated_db: DatabaseConnection, bodies: list[str | None]) -> list[uuid.UUID]:
    """One thread on an inactive account, one message per body."""
    async with migrated_db.session() as session:
        account_id, folder_id, thread_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        await session.execute(
            text(
                "INSERT INTO accounts (id, name, imap_host, imap_port, imap_user, "
                "imap_password, is_active) VALUES (:id, :name, 'imap.example.com', 993, "
                "'user@example.com', '\\x00' || convert_to('pw', 'UTF8'), false)"
            ),
            {"id": account_id, "name": f"acct-{account_id}"},
        )
        await session.execute(
            text(
                "INSERT INTO folders (id, account_id, imap_name, special_use) "
                "VALUES (:id, :account_id, 'INBOX', NULL)"
            ),
            {"id": folder_id, "account_id": account_id},
        )
        ids = []
        for uid, body_html in enumerate(bodies, start=1):
            msg_id = uuid.uuid4()
            await session.execute(
                text(
                    "INSERT INTO messages (id, account_id, folder_id, imap_uid, thread_id, "
                    "message_id, subject, from_addr, body_html, body_text, received_at) "
                    "VALUES (:id, :account_id, :folder_id, :uid, :thread_id, :message_id, "
                    "'Digest', 'news@example.com', :body_html, 'plain body', now())"
                ),
                {
                    "id": msg_id, "account_id": account_id, "folder_id": folder_id,
                    "uid": uid, "thread_id": thread_id, "message_id": f"<{msg_id}@example.com>",
                    "body_html": body_html,
                },
            )
            ids.append(msg_id)
        await session.commit()
    return ids


def test_without_asking_the_body_is_exactly_as_before(
    client: TestClient, migrated_db: DatabaseConnection,
) -> None:
    source = FIXTURE.read_text(encoding="utf-8")
    [message_id] = client.portal.call(_seed, migrated_db, [source])
    # What both routes served before the adaptive form existed, for a sender
    # nobody allowlisted: sanitised, remote images blocked.
    before = strip_remote_images(sanitize_email_html(source))[0]

    detail = client.get(f"/messages/{message_id}").json()
    [in_thread] = client.get(f"/messages/{message_id}/thread").json()["messages"]
    for served in (detail, in_thread):
        assert served["body_html"] == before
        assert served["body_appearance"] == "plain"


def test_asking_for_adaptive_returns_it_from_both_routes(
    client: TestClient, migrated_db: DatabaseConnection,
) -> None:
    source = FIXTURE.read_text(encoding="utf-8")
    html_id, text_id = client.portal.call(_seed, migrated_db, [source, None])

    detail = client.get(f"/messages/{html_id}", params={"appearance": "adaptive"}).json()
    thread = client.get(
        f"/messages/{html_id}/thread", params={"appearance": "adaptive"},
    ).json()["messages"]
    by_id = {m["id"]: m for m in thread}
    for served in (detail, by_id[str(html_id)]):
        assert served["body_appearance"] == "adaptive"
        assert served["body_html"].startswith('<div class="mv-root')
        assert "light-dark(" in served["body_html"]
    # Plain text has no colours to adapt: the client follows its own theme.
    assert by_id[str(text_id)]["body_appearance"] == "plain"
    assert by_id[str(text_id)]["body_html"] is None


def test_the_quote_never_carries_an_adaptive_body(
    client: TestClient, migrated_db: DatabaseConnection,
) -> None:
    """The quote is what goes out in a reply or forward: a recipient's mail
    client knows nothing of --mv-flow and would draw every light-dark()
    pair as its light half at best."""
    source = FIXTURE.read_text(encoding="utf-8")
    [message_id] = client.portal.call(_seed, migrated_db, [source])
    resp = client.get(f"/messages/{message_id}/quote", params={"appearance": "adaptive"})
    assert resp.status_code == 200, resp.text
    quoted = resp.json()["html"]
    assert "Your weekly digest" in quoted
    assert "mv-root" not in quoted
    assert "light-dark(" not in quoted
