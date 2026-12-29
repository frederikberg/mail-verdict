"""
The reading routes return a body as written unless a client asks for the
adaptive form, and the reply and forward quote never carries it: every
existing caller (older phone builds, the assistant, the composer) must see
exactly what it saw before the adaptive form existed.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mail_verdict.api.mails import router as mails_router
from mail_verdict.core.image_sanitizer import strip_remote_images
from mail_verdict.core.sanitizer import sanitize_email_html
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, Folder, Message
from tests.helpers.auth import act_as_owner_of_everything
from tests.helpers.mail_rows import insert_row

# Functions of the server are called with no request that would open content.
pytestmark = pytest.mark.usefixtures("owner_keys")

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
        await insert_row(
            session, Account, id=account_id, name=f"acct-{account_id}",
            imap_host="imap.example.com", imap_port=993, imap_user="user@example.com",
            imap_password="pw", is_active=False,
        )
        await insert_row(
            session, Folder, id=folder_id, account_id=account_id, imap_name="INBOX",
            special_use=None,
        )
        ids = []
        for uid, body_html in enumerate(bodies, start=1):
            msg_id = uuid.uuid4()
            await insert_row(
                session, Message,
                id=msg_id, account_id=account_id, folder_id=folder_id, imap_uid=uid,
                thread_id=thread_id, message_id=f"<{msg_id}@example.com>",
                subject="Digest", from_addr="news@example.com",
                body_html=body_html, body_text="plain body",
                received_at=datetime.now(UTC),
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
