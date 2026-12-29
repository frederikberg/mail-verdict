"""
An MCP client's get_mail tool, against a real database, over FastMCP's
own in-memory Client rather than calling the underlying function
directly -- these tools are what an agent actually calls.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from unittest.mock import patch

import pytest
import pytest_asyncio
from fastmcp import Client
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.mcp_tools import mcp
from mail_verdict.auth.principal import OWNER_USER_ID, Principal
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Attachment, Message
from tests.helpers.auth import as_principal, owner_owns_everything
from tests.helpers.mail_rows import insert_row

_TARGETS = (
    "mail_verdict.api.mcp_tools.get_db_connection",
    "mail_verdict.api.deps.get_db_connection",
)


@pytest_asyncio.fixture()
async def mcp_client(migrated_db: DatabaseConnection) -> AsyncIterator[Client]:
    """get_mail resolves the attachment repository through api/deps.py,
    a second module-level binding of get_db_connection distinct from
    mcp_tools.py's own -- both need patching."""
    patchers = [patch(target, return_value=migrated_db) for target in _TARGETS]
    patchers.append(patch("mail_verdict.api.mcp_tools.current_scope", owner_owns_everything))
    for p in patchers:
        p.start()
    try:
        with as_principal(Principal(user_id=OWNER_USER_ID, subject="test:owner", is_admin=True)):
            async with Client(mcp) as client:
                yield client
    finally:
        for p in patchers:
            p.stop()


async def _seed_message_with_attachment(session: AsyncSession) -> uuid.UUID:
    account_id = uuid.uuid4()
    inbox_id = uuid.uuid4()
    message_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO accounts (id, name, imap_host, imap_port, imap_user, imap_password) "
            "VALUES (:id, :name, 'imap.example.com', 993, 'user@example.com', "
            "'\\x00' || convert_to('pw', 'UTF8'))"
        ),
        {"id": account_id, "name": f"acct-{account_id}"},
    )
    await session.execute(
        text(
            "INSERT INTO folders (id, account_id, imap_name, special_use) "
            "VALUES (:id, :account_id, 'INBOX', NULL)"
        ),
        {"id": inbox_id, "account_id": account_id},
    )
    await insert_row(
        session, Message,
        id=message_id, account_id=account_id, folder_id=inbox_id, imap_uid=1,
        thread_id=message_id, message_id=f"<{message_id}@example.com>",
        subject="Test message",
    )
    await insert_row(
        session, Attachment,
        id=uuid.uuid4(), message_id=message_id, filename="report.pdf",
        content_type="application/pdf", size_bytes=4, data=b"%PDF",
    )
    return message_id


class TestGetMailTool:
    @pytest.mark.asyncio
    async def test_get_mail_lists_the_messages_attachments(
        self, mcp_client: Client, migrated_db: DatabaseConnection,
    ) -> None:
        """The regression this guards: get_mail built its response from
        the Message row alone, with no attachment lookup at all -- an
        agent had no way to even learn a message had one."""
        async with migrated_db.session() as session:
            message_id = await _seed_message_with_attachment(session)
            await session.commit()

        result = await mcp_client.call_tool("get_mail", {"mail_id": str(message_id)})
        mail = result.data
        assert "error" not in mail, mail
        assert len(mail["attachments"]) == 1
        assert mail["attachments"][0]["filename"] == "report.pdf"
        assert mail["attachments"][0]["content_type"] == "application/pdf"

    @pytest.mark.asyncio
    async def test_get_mail_on_a_message_with_no_attachments_returns_an_empty_list(
        self, mcp_client: Client, migrated_db: DatabaseConnection,
    ) -> None:
        async with migrated_db.session() as session:
            account_id = uuid.uuid4()
            inbox_id = uuid.uuid4()
            message_id = uuid.uuid4()
            await session.execute(
                text(
                    "INSERT INTO accounts "
                    "(id, name, imap_host, imap_port, imap_user, imap_password) "
                    "VALUES (:id, :name, 'imap.example.com', 993, 'user@example.com', "
                    "'\\x00' || convert_to('pw', 'UTF8'))"
                ),
                {"id": account_id, "name": f"acct-{account_id}"},
            )
            await session.execute(
                text(
                    "INSERT INTO folders (id, account_id, imap_name, special_use) "
                    "VALUES (:id, :account_id, 'INBOX', NULL)"
                ),
                {"id": inbox_id, "account_id": account_id},
            )
            await insert_row(
                session, Message,
                id=message_id, account_id=account_id, folder_id=inbox_id, imap_uid=1,
                thread_id=message_id, message_id=f"<{message_id}@example.com>",
                subject="No attachments",
            )
            await session.commit()

        result = await mcp_client.call_tool("get_mail", {"mail_id": str(message_id)})
        assert result.data["attachments"] == []


async def _seed_account(migrated_db: DatabaseConnection) -> uuid.UUID:
    account_id = uuid.uuid4()
    async with migrated_db.session() as session:
        await session.execute(
            text(
                "INSERT INTO accounts (id, name, imap_host, imap_port, imap_user, imap_password) "
                "VALUES (:id, :name, 'imap.example.com', 993, 'user@example.com', "
                "'\\x00' || convert_to('pw', 'UTF8'))"
            ),
            {"id": account_id, "name": f"acct-{account_id}"},
        )
        await session.commit()
    return account_id


async def _sends_with_subject(migrated_db: DatabaseConnection, subject: str) -> int:
    async with migrated_db.session() as session:
        count = await session.scalar(
            text("SELECT count(*) FROM outbox WHERE kind = 'send' AND subject = :s"),
            {"s": subject},
        )
    return int(count or 0)


class TestSendMailIdempotencyKey:
    """An agent whose call timed out cannot tell whether the send went
    through, and send_mail goes at once -- a retry without a key sends the
    message a second time."""

    @pytest.mark.asyncio
    async def test_the_same_key_twice_sends_once(
        self, mcp_client: Client, migrated_db: DatabaseConnection,
    ) -> None:
        account_id = await _seed_account(migrated_db)
        subject = f"Keyed send {uuid.uuid4()}"
        args = {
            "account_id": str(account_id), "to": ["them@example.com"], "subject": subject,
            "body_text": "hi", "idempotency_key": str(uuid.uuid4()),
        }

        first = await mcp_client.call_tool("send_mail", args)
        second = await mcp_client.call_tool("send_mail", args)

        assert first.data["success"] is True, first.data
        assert second.data["success"] is True, second.data
        assert second.data["outbox_id"] == first.data["outbox_id"]
        assert await _sends_with_subject(migrated_db, subject) == 1

    @pytest.mark.asyncio
    async def test_without_a_key_every_call_sends(
        self, mcp_client: Client, migrated_db: DatabaseConnection,
    ) -> None:
        account_id = await _seed_account(migrated_db)
        subject = f"Unkeyed send {uuid.uuid4()}"
        args = {
            "account_id": str(account_id), "to": ["them@example.com"], "subject": subject,
            "body_text": "hi",
        }

        first = await mcp_client.call_tool("send_mail", args)
        second = await mcp_client.call_tool("send_mail", args)

        assert first.data["outbox_id"] != second.data["outbox_id"]
        assert await _sends_with_subject(migrated_db, subject) == 2

    @pytest.mark.asyncio
    async def test_different_keys_send_separately(
        self, mcp_client: Client, migrated_db: DatabaseConnection,
    ) -> None:
        account_id = await _seed_account(migrated_db)
        subject = f"Two keys {uuid.uuid4()}"
        for _ in range(2):
            await mcp_client.call_tool(
                "send_mail",
                {
                    "account_id": str(account_id), "to": ["them@example.com"],
                    "subject": subject, "body_text": "hi",
                    "idempotency_key": str(uuid.uuid4()),
                },
            )
        assert await _sends_with_subject(migrated_db, subject) == 2
