"""
VerdictRepository.create_verdict against a real messages table -- proving
msg_key and from_addr are copied from the message row for both a message
with a Message-ID header and one without, and that the durability gate
they back is enforced by the schema.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, Folder, Message, VerdictSource
from mail_verdict.database.repository import VerdictRepository
from tests.helpers.mail_rows import insert_row, msg_key_named


async def _seed_message(
    session: AsyncSession,
    *,
    message_id_hdr: str | None,
    from_addr: str = "sender@example.com",
    subject: str = "Hello",
    received_at: datetime = datetime(2026, 1, 1, tzinfo=timezone.utc),
    size_bytes: int = 1024,
    msg_key: str | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Insert a minimal account + message row, return (account_id, message_id)."""
    account_id = uuid.uuid4()
    folder_id = uuid.uuid4()
    mail_id = uuid.uuid4()

    await insert_row(
        session, Account, id=account_id, name=f"acct-{account_id}", imap_host="imap.example.com",
        imap_port=993, imap_user="user@example.com", imap_password="pw",
    )
    await insert_row(session, Folder, id=folder_id, account_id=account_id, imap_name="INBOX")
    await insert_row(
        session, Message,
        id=mail_id, account_id=account_id, folder_id=folder_id, imap_uid=1,
        thread_id=uuid.uuid4(), message_id=message_id_hdr, from_addr=from_addr,
        subject=subject, received_at=received_at, size_bytes=size_bytes, msg_key=msg_key,
    )
    return account_id, mail_id


@pytest.mark.asyncio
async def test_create_verdict_copies_the_message_key_and_sender(
    migrated_db: DatabaseConnection, owner_keys: None,
) -> None:
    """The verdict carries the message's msg_key and its from_addr -- both
    without the caller passing them."""
    repo = VerdictRepository(migrated_db)
    header = f"<{uuid.uuid4()}@example.com>"

    async with migrated_db.session() as session:
        account_id, mail_id = await _seed_message(
            session, message_id_hdr=header, msg_key="verdict-copy",
        )
        await session.commit()

    verdict = await repo.create_verdict(
        mail_id=mail_id, account_id=account_id, is_spam=True, source=VerdictSource.AI,
    )

    assert verdict.msg_key == msg_key_named(account_id, "verdict-copy")
    assert verdict.from_addr == "sender@example.com"


@pytest.mark.asyncio
async def test_create_verdict_keeps_a_durable_key_with_no_header(
    migrated_db: DatabaseConnection, owner_keys: None,
) -> None:
    """A message with no Message-ID header still gets a durable, non-null
    msg_key on its verdict -- the hole this closes: such a message used to
    skip the durability gate outright."""
    repo = VerdictRepository(migrated_db)

    async with migrated_db.session() as session:
        account_id, mail_id = await _seed_message(session, message_id_hdr=None)
        await session.commit()
        stored_key = await session.scalar(select(Message.msg_key).where(Message.id == mail_id))

    verdict = await repo.create_verdict(
        mail_id=mail_id, account_id=account_id, is_spam=True, source=VerdictSource.AI,
    )

    assert stored_key is not None
    assert verdict.msg_key == stored_key


@pytest.mark.asyncio
async def test_a_second_verdict_via_create_verdict_is_rejected(
    migrated_db: DatabaseConnection, owner_keys: None,
) -> None:
    """The gate holds end to end through the repository method, not only when a
    Verdict row is constructed by hand: a resync producing a second AI verdict
    for the same message is rejected at the database."""
    repo = VerdictRepository(migrated_db)
    header = f"<{uuid.uuid4()}@example.com>"

    async with migrated_db.session() as session:
        account_id, mail_id = await _seed_message(session, message_id_hdr=header)
        await session.commit()

    await repo.create_verdict(
        mail_id=mail_id, account_id=account_id, is_spam=False, source=VerdictSource.AI,
    )

    with pytest.raises(IntegrityError):
        await repo.create_verdict(
            mail_id=mail_id, account_id=account_id, is_spam=True, source=VerdictSource.AI,
        )
