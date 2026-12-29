"""Removing a mail account leaves no row of this server's about it, and none
of another account's goes with it."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import func, select

from mail_verdict.api.accounts import _tables_about_accounts, remove_mail_account
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    AccountPrefs,
    Folder,
    FolderPrefs,
    GlacierMessage,
    Identity,
    MailTag,
    Message,
    TagSource,
)
from tests.helpers.mail_rows import insert_row


async def _seed(db: DatabaseConnection) -> uuid.UUID:
    account_id, folder_id, message_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with db.session() as session:
        await insert_row(session, Account, id=account_id, name="Work")
        await insert_row(
            session, Folder, id=folder_id, account_id=account_id, imap_name="INBOX",
        )
        await insert_row(
            session, Message, id=message_id, account_id=account_id, folder_id=folder_id,
            imap_uid=1, thread_id=message_id, subject="Kept or gone",
        )
        await insert_row(session, AccountPrefs, account_id=account_id, emoji="x")
        await insert_row(session, FolderPrefs, folder_id=folder_id, display_name="Mine")
        await insert_row(session, Identity, account_id=account_id, email="a@example.com")
        await insert_row(
            session, MailTag, mail_id=message_id, tag_name="tax", source=TagSource.USER,
        )
        # What is left of a mail put back onto the server.
        await insert_row(
            session, GlacierMessage, account_id=account_id, folder_id=uuid.uuid4(),
            thread_id=uuid.uuid4(), subject="Restored", state="restored",
        )
    return account_id


async def _rows_about(db: DatabaseConnection, account_id: uuid.UUID) -> dict[str, int]:
    async with db.session() as session:
        counts = {
            table.name: await session.scalar(
                select(func.count()).select_from(table).where(table.c.account_id == account_id)
            )
            for table in _tables_about_accounts()
        }
    return {name: count for name, count in counts.items() if count}


@pytest.mark.asyncio
async def test_everything_about_a_removed_account_goes_and_nothing_else(
    migrated_db: DatabaseConnection, owner_keys: None,
) -> None:
    removed, kept = await _seed(migrated_db), await _seed(migrated_db)
    before = await _rows_about(migrated_db, kept)
    assert set(before) == {
        "account_prefs", "folder_prefs", "identities", "mail_tags", "glacier_messages",
    }

    async with migrated_db.session() as session:
        await remove_mail_account(session, removed)

    assert await _rows_about(migrated_db, removed) == {}
    assert await _rows_about(migrated_db, kept) == before
