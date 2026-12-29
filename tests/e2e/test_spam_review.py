"""
The spam review screen's read query and its two write paths, end to end
through the real API: listing an undecided verdict, confirming one moves
it to Junk, and rejecting one already sitting there moves it back to the
inbox. Verdicts are seeded directly through VerdictRepository rather than
the real classifier, which this proves nothing about.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Message, VerdictSource
from mail_verdict.database.repository import VerdictRepository
from tests.e2e.helpers import unique_email, wait_for, wait_for_account_active, wait_for_folder
from tests.helpers.live_events import live_events
from tests.setup.containers import DOVECOT_ALIAS, DOVECOT_IMAP_PORT, DOVECOT_PASSWORD
from tests.setup.mail_delivery import build_eml, deliver_message

# The SMTP envelope sender the seeds are delivered with, deliberately not
# their From header -- what the receiving server records as Return-Path.
ENVELOPE_SENDER = "bounce@bulk.example.net"


@pytest.fixture(scope="module")
def synced_account(
    app_client: httpx.Client, dovecot_endpoint: tuple[str, int, int],
) -> dict[str, Any]:
    """An active account with four INBOX messages, ready for verdicts to be
    seeded directly against."""
    host, _imap_port, lmtp_port = dovecot_endpoint
    email = unique_email("spam-review")

    for i in range(4):
        message = build_eml(
            sender="sender@example.com", recipient=email, subject=f"Spam review seed {i}",
            message_id=f"<spam-review-seed-{uuid.uuid4()}@example.com>",
        )
        deliver_message(message, host, lmtp_port, sender=ENVELOPE_SENDER, recipient=email)

    resp = app_client.post(
        "/api/accounts",
        json={
            "name": email,
            "imap_host": DOVECOT_ALIAS,
            "imap_port": DOVECOT_IMAP_PORT,
            "imap_user": email,
            "imap_password": DOVECOT_PASSWORD,
        },
    )
    assert resp.status_code == 201, resp.text
    account = resp.json()
    wait_for_account_active(app_client, account["id"])
    account["email"] = email
    return account


@pytest.fixture(scope="module")
def inbox_folder(app_client: httpx.Client, synced_account: dict[str, Any]) -> dict[str, Any]:
    return wait_for_folder(app_client, str(synced_account["id"]), "INBOX")


@pytest.fixture(scope="module")
def junk_folder(app_client: httpx.Client, synced_account: dict[str, Any]) -> dict[str, Any]:
    return wait_for_folder(app_client, str(synced_account["id"]), "Junk")


def _list_inbox(
    app_client: httpx.Client, account_id: str, inbox_folder: dict[str, Any],
) -> list[dict[str, Any]]:
    resp = app_client.get(
        f"/api/accounts/{account_id}/messages", params={"folder_id": inbox_folder["id"]},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["messages"]


def _find_seed(
    app_client: httpx.Client, account_id: str, inbox_folder: dict[str, Any], index: int,
) -> dict[str, Any]:
    """One of the four seeded messages, matched by its own subject rather
    than by position -- a ruling that moves an earlier seed out of the
    inbox changes what position N means for whichever test runs after it,
    but never which message carries subject N."""
    subject = f"Spam review seed {index}"
    for m in _list_inbox(app_client, account_id, inbox_folder):
        if m["subject"] == subject:
            return m
    raise AssertionError(f"seed message {subject!r} not found in the inbox")


def _spam_review_items(app_client: httpx.Client) -> list[dict[str, Any]]:
    resp = app_client.get("/api/verdicts/spam-review")
    assert resp.status_code == 200, resp.text
    return resp.json()["items"]


def _spam_review_ids(app_client: httpx.Client) -> set[str]:
    return {item["message_id"] for item in _spam_review_items(app_client)}


@pytest.mark.usefixtures("synced_account", "owner_keys")
class TestSpamReview:
    """Four seeded messages, each carried through a different outcome,
    sharing one account -- reading distinct rows from the same fixture
    rather than four separate accounts."""

    @pytest.mark.asyncio
    async def test_lists_a_message_with_an_undecided_ai_verdict(
        self,
        app_client: httpx.Client,
        synced_account: dict[str, Any],
        inbox_folder: dict[str, Any],
        db: DatabaseConnection,
    ) -> None:
        target = _find_seed(app_client, synced_account["id"], inbox_folder, 0)
        message_id = uuid.UUID(target["id"])

        await VerdictRepository(db).create_verdict(
            mail_id=message_id, account_id=uuid.UUID(synced_account["id"]),
            is_spam=True, source=VerdictSource.AI,
            model_used="test-model", reasoning="looks spammy",
        )

        items = {i["message_id"]: i for i in _spam_review_items(app_client)}
        item = items[str(message_id)]
        assert item["is_junk"] is False
        assert item["model_used"] == "test-model"
        assert item["reasoning"] == "looks spammy"
        assert item["from_addr"] and "sender@example.com" in item["from_addr"]
        assert item["envelope_sender"] == ENVELOPE_SENDER

        detail = app_client.get(f"/api/messages/{message_id}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["envelope_sender"] == ENVELOPE_SENDER

    @pytest.mark.asyncio
    async def test_accepting_a_spam_verdict_moves_it_to_junk(
        self,
        app_client: httpx.Client,
        synced_account: dict[str, Any],
        inbox_folder: dict[str, Any],
        junk_folder: dict[str, Any],
        db: DatabaseConnection,
    ) -> None:
        target = _find_seed(app_client, synced_account["id"], inbox_folder, 1)
        message_id = uuid.UUID(target["id"])
        account_id = uuid.UUID(synced_account["id"])

        await VerdictRepository(db).create_verdict(
            mail_id=message_id, account_id=account_id, is_spam=True, source=VerdictSource.AI,
        )
        assert str(message_id) in _spam_review_ids(app_client)

        resp = app_client.post(
            f"/api/mails/{message_id}/feedback",
            params={"account_id": str(account_id)},
            json={"is_spam": True},
        )
        assert resp.status_code == 200, resp.text

        assert str(message_id) not in _spam_review_ids(app_client)

        async with db.session() as session:
            result = await session.execute(
                select(Message.folder_id).where(Message.id == message_id)
            )
            assert result.scalar_one() == uuid.UUID(junk_folder["id"]), (
                "confirming a spam verdict must move the message to Junk"
            )

    @pytest.mark.asyncio
    async def test_rejecting_a_message_already_in_junk_moves_it_back(
        self,
        app_client: httpx.Client,
        synced_account: dict[str, Any],
        inbox_folder: dict[str, Any],
        junk_folder: dict[str, Any],
        db: DatabaseConnection,
    ) -> None:
        target = _find_seed(app_client, synced_account["id"], inbox_folder, 2)
        message_id = uuid.UUID(target["id"])
        account_id = uuid.UUID(synced_account["id"])

        await VerdictRepository(db).create_verdict(
            mail_id=message_id, account_id=account_id, is_spam=True, source=VerdictSource.AI,
        )

        # The generic move, not the spam action -- that one is itself a
        # ruling now (see apply_human_ruling) and would remove this
        # message from review before the rest of the test ever gets to
        # it. This stands in for whatever puts a message in Junk with no
        # ruling behind it: the pipeline's own auto-move-to-junk stage,
        # when enabled, or a third-party client's own move.
        resp = app_client.post(
            f"/api/messages/{message_id}/action",
            json={"action": "move", "target_folder_id": str(junk_folder["id"])},
        )
        assert resp.status_code == 200, resp.text

        items = {i["message_id"]: i for i in _spam_review_items(app_client)}
        assert items[str(message_id)]["is_junk"] is True

        resp = app_client.post(
            f"/api/messages/{message_id}/action", json={"action": "not_spam"},
        )
        assert resp.status_code == 200, resp.text

        assert str(message_id) not in _spam_review_ids(app_client)

        async with db.session() as session:
            result = await session.execute(
                select(Message.folder_id).where(Message.id == message_id)
            )
            assert result.scalar_one() == uuid.UUID(inbox_folder["id"]), (
                "rejecting a verdict on a message the pipeline moved to Junk "
                "must move it back to the inbox"
            )

    @pytest.mark.asyncio
    async def test_a_message_already_ruled_on_never_appears(
        self,
        app_client: httpx.Client,
        synced_account: dict[str, Any],
        inbox_folder: dict[str, Any],
        db: DatabaseConnection,
    ) -> None:
        """A later USER_FEEDBACK row, even one that agrees it's spam, is what
        'ruled on' means -- the message must not resurface just because its
        own is_spam still reads true."""
        target = _find_seed(app_client, synced_account["id"], inbox_folder, 3)
        message_id = uuid.UUID(target["id"])
        account_id = uuid.UUID(synced_account["id"])

        repo = VerdictRepository(db)
        await repo.create_verdict(
            mail_id=message_id, account_id=account_id, is_spam=True, source=VerdictSource.AI,
        )
        await repo.create_verdict(
            mail_id=message_id, account_id=account_id, is_spam=True,
            source=VerdictSource.USER_FEEDBACK,
        )

        assert str(message_id) not in _spam_review_ids(app_client)

    @pytest.mark.asyncio
    async def test_feedback_announces_itself_over_the_event_stream(
        self,
        app_client: httpx.Client,
        synced_account: dict[str, Any],
        inbox_folder: dict[str, Any],
        dovecot_endpoint: tuple[str, int, int],
        db: DatabaseConnection,
    ) -> None:
        """A correction changes what every viewer of the message sees, not
        only the browser that submitted it -- proven here by reading the
        event straight out of the ring buffer rather than through a
        browser's own EventSource, which is what actually carries it to a
        second viewer."""
        host, _imap_port, lmtp_port = dovecot_endpoint
        account_id = uuid.UUID(synced_account["id"])
        subject = f"Feedback SSE seed {uuid.uuid4()}"
        message = build_eml(
            sender="sender@example.com", recipient=synced_account["email"], subject=subject,
            message_id=f"<{uuid.uuid4()}@example.com>",
        )
        deliver_message(
            message, host, lmtp_port,
            sender="sender@example.com", recipient=synced_account["email"],
        )
        resp = app_client.post(f"/api/accounts/{synced_account['id']}/sync")
        assert resp.status_code == 200, resp.text

        def _find() -> dict[str, Any] | None:
            for m in _list_inbox(app_client, synced_account["id"], inbox_folder):
                if m["subject"] == subject:
                    return m
            return None

        target = wait_for(_find, description=f"{subject!r} synced into INBOX")
        message_id = uuid.UUID(target["id"])

        await VerdictRepository(db).create_verdict(
            mail_id=message_id, account_id=account_id, is_spam=True, source=VerdictSource.AI,
        )

        with live_events(app_client) as stream:
            resp = app_client.post(
                f"/api/mails/{message_id}/feedback",
                params={"account_id": str(account_id)},
                json={"is_spam": False},
            )
            assert resp.status_code == 200, resp.text
            stream.wait_for("event: verdict.issued")

        matching = [
            e for e in stream.of_type("verdict.issued") if e["message_id"] == str(message_id)
        ]
        assert len(matching) == 1, f"expected exactly one verdict.issued event: {stream.text}"
        assert matching[0]["is_spam"] is False
        assert matching[0]["source"] == "user_feedback"
