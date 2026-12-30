"""Whom a row of Sent or Drafts went to, by name: what the mail itself said,
and where it gave a bare address, the person's own contact card."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from mail_verdict.api.mails import list_message_page
from mail_verdict.api.schemas import MessageSummary
from mail_verdict.auth.principal import OWNER_USER_ID, Principal
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    DavAccount,
    DavCollection,
    DavObject,
    Folder,
    Message,
)
from mail_verdict.processes.search import SearchClient, set_search_client
from tests.helpers.auth import as_principal, owner_owns_everything
from tests.helpers.mail_rows import insert_row
from tests.helpers.search_files import SearchFiles, searched

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("owner_keys")]

_OWNER = Principal(user_id=OWNER_USER_ID, subject="owner", is_admin=True)


async def _seed(db: DatabaseConnection, role: str) -> tuple[uuid.UUID, uuid.UUID]:
    """A folder of `role` with one mail to three people, one of whom the mail
    names and another has a contact card. Returns account and folder."""
    account_id, folder_id = uuid.uuid4(), uuid.uuid4()
    dav_id, book_id = uuid.uuid4(), uuid.uuid4()
    async with db.session() as session:
        await insert_row(
            session, Account, id=account_id, name=f"a-{account_id}", is_active=False,
        )
        await insert_row(
            session, Folder, id=folder_id, account_id=account_id, imap_name=role,
            special_use=role,
        )
        await insert_row(
            session, Message, id=uuid.uuid4(), account_id=account_id, folder_id=folder_id,
            imap_uid=1, thread_id=uuid.uuid4(), received_at=datetime.now(timezone.utc),
            to_addrs=["anna@example.org", "Ben@example.org", "carl@example.org"],
            names={"anna@example.org": "Anna Mueller"},
        )
        await insert_row(session, DavAccount, id=dav_id, name="Dav", is_active=False)
        await insert_row(
            session, DavCollection, id=book_id, account_id=dav_id, kind="addressbook",
            slug="book", display_name="Book",
        )
        for name, email in (("Ben Keller", "ben@example.org"), ("Anna Card", "anna@example.org")):
            await insert_row(
                session, DavObject, id=uuid.uuid4(), account_id=dav_id, collection_id=book_id,
                kind="addressbook", etag="1", uid=name, summary=name, emails=[email],
                data=f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{name}\r\nFN:{name}\r\n"
                f"EMAIL:{email}\r\nEND:VCARD\r\n",
            )
    await owner_owns_everything()
    return account_id, folder_id


async def _row(
    db: DatabaseConnection, account_id: uuid.UUID, folder_id: uuid.UUID,
) -> MessageSummary:
    with as_principal(_OWNER):
        async with db.session() as session:
            page = await list_message_page(
                session, account_id=account_id, folder_id=folder_id, folder_scope=None,
                threaded=False, is_seen=None, since=None, before=None, after=None,
                around=None, limit=10,
            )
    return page.messages[0]


@pytest.mark.parametrize("role", ["sent", "drafts"])
async def test_a_sent_row_names_people_from_the_mail_then_from_the_contacts(
    migrated_db: DatabaseConnection, search_files: SearchFiles, role: str,
) -> None:
    account_id, folder_id = await _seed(migrated_db, role)
    # Filling the file is another process's work beside a running server, and a
    # list gives the names a second only: it is filled before the list asks.
    scope = await owner_owns_everything()
    await search_files.writer.settle(scope.account_ids | scope.dav_account_ids)
    search_files.follows = False

    row = await _row(migrated_db, account_id, folder_id)

    assert row.to_names == ["Anna Mueller", "Ben Keller", None]


async def test_a_search_result_names_them_too(migrated_db: DatabaseConnection) -> None:
    account_id, _ = await _seed(migrated_db, "sent")
    scope = await owner_owns_everything()

    with as_principal(_OWNER):
        found = await searched(scope=scope, q="carl@example.org", account_id=account_id)

    assert found.results[0].to_names[0] == "Anna Mueller"


async def test_a_list_does_not_wait_for_a_search_process(
    migrated_db: DatabaseConnection, tmp_path: Path,
) -> None:
    """Right after a start none listens; the row still shows what the mail says."""
    account_id, folder_id = await _seed(migrated_db, "sent")
    set_search_client(SearchClient([str(tmp_path / "nobody")]))

    async with asyncio.timeout(5):
        row = await _row(migrated_db, account_id, folder_id)

    assert row.to_names == ["Anna Mueller", None, None]
