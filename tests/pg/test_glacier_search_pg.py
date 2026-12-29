"""
Text search over archived mail: a glaciered message is found by its words,
contributes to the date-range axis, and a search scoped to nothing (no
folder_ids at all) reaches it the same as one scoped to its own account.

Glacier rows here are inserted directly -- see test_glacier_listing_pg.py's
own docstring for why that is the right fixture for a read-path test.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.search import search_messages
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, AccountPrefs, Folder, GlacierMessage, Message
from tests.helpers.auth import owner_scope
from tests.helpers.mail_rows import insert_row

pytestmark = pytest.mark.usefixtures("owner_keys")


async def _seed_account(session: AsyncSession) -> uuid.UUID:
    account_id = uuid.uuid4()
    await insert_row(
        session, Account, id=account_id, name=f"acct-{account_id}", imap_host="imap.example.com",
        imap_port=993, imap_user="user@example.com", imap_password="pw", is_active=False,
    )
    return account_id


async def _enable_glacier(session: AsyncSession, account_id: uuid.UUID) -> uuid.UUID:
    glacier_folder_id = uuid.uuid4()
    await insert_row(
        session, AccountPrefs, account_id=account_id, glacier_enabled=True,
        glacier_folder_id=glacier_folder_id,
    )
    return glacier_folder_id


async def _seed_folder(session: AsyncSession, account_id: uuid.UUID) -> uuid.UUID:
    folder_id = uuid.uuid4()
    await insert_row(
        session, Folder, id=folder_id, account_id=account_id, imap_name="INBOX", special_use=None,
        initial_sync_done=True,
    )
    return folder_id


async def _seed_live_message(
    session: AsyncSession, *, account_id: uuid.UUID, folder_id: uuid.UUID,
    subject: str, received_at: datetime,
) -> uuid.UUID:
    message_id = uuid.uuid4()
    raw = b"From: sender@example.com\r\nSubject: Test\r\n\r\nBody\r\n"
    await insert_row(
        session, Message,
        id=message_id, account_id=account_id, folder_id=folder_id, imap_uid=1,
        thread_id=message_id, message_id=f"<{message_id}@example.com>",
        subject=subject, from_addr="sender@example.com", raw_source=raw,
        size_bytes=len(raw), received_at=received_at,
    )
    return message_id


async def _seed_glacier_message(
    session: AsyncSession, *, account_id: uuid.UUID, glacier_folder_id: uuid.UUID,
    subject: str, received_at: datetime,
) -> uuid.UUID:
    glacier_id = uuid.uuid4()
    raw = b"From: sender@example.com\r\nSubject: Test\r\n\r\nBody\r\n"
    await insert_row(
        session, GlacierMessage,
        id=glacier_id, account_id=account_id, folder_id=glacier_folder_id,
        thread_id=glacier_id, message_id=f"<{glacier_id}@example.com>",
        subject=subject, from_addr="sender@example.com", raw_source=raw,
        size_bytes=len(raw), received_at=received_at, msg_key=f"msg-{glacier_id}",
        state="glaciered", visible_at=datetime.now(timezone.utc),
        glaciered_at=datetime.now(timezone.utc),
    )
    return glacier_id


@pytest.mark.asyncio
async def test_a_glaciered_message_is_found_scoped_to_its_account(
    migrated_db: DatabaseConnection,
) -> None:
    now = datetime.now(timezone.utc)
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        glacier_folder_id = await _enable_glacier(session, account_id)
        live_folder_id = await _seed_folder(session, account_id)
        live_id = await _seed_live_message(
            session, account_id=account_id, folder_id=live_folder_id,
            subject="Ordinary quarterly report", received_at=now,
        )
        glacier_id = await _seed_glacier_message(
            session, account_id=account_id, glacier_folder_id=glacier_folder_id,
            subject="Archived quarterly figures", received_at=now - timedelta(days=400),
        )

    page = await search_messages(
        q="quarterly", account_id=account_id, folder_ids=None,
        fields=["subject"], before=None, limit=50, scope=owner_scope([account_id])
    )
    ids = {r.id for r in page.results}
    assert ids == {live_id, glacier_id}
    glacier_result = next(r for r in page.results if r.id == glacier_id)
    assert glacier_result.is_glacier is True
    assert glacier_result.pending_sync is False
    live_result = next(r for r in page.results if r.id == live_id)
    assert live_result.is_glacier is False


@pytest.mark.asyncio
async def test_a_glaciered_message_is_found_scoped_to_nothing(
    migrated_db: DatabaseConnection,
) -> None:
    """No account_id, no folder_ids -- the widest scope search offers: all
    of the caller's own mail."""
    now = datetime.now(timezone.utc)
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        glacier_folder_id = await _enable_glacier(session, account_id)
        glacier_id = await _seed_glacier_message(
            session, account_id=account_id, glacier_folder_id=glacier_folder_id,
            subject="Unscoped needle findme12345", received_at=now,
        )

    page = await search_messages(
        q="findme12345", account_id=None, folder_ids=None,
        fields=["subject"], before=None, limit=50, scope=owner_scope([account_id])
    )
    assert glacier_id in {r.id for r in page.results}


@pytest.mark.asyncio
async def test_search_scoped_to_the_glacier_folder_alone(
    migrated_db: DatabaseConnection,
) -> None:
    now = datetime.now(timezone.utc)
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        glacier_folder_id = await _enable_glacier(session, account_id)
        live_folder_id = await _seed_folder(session, account_id)
        await _seed_live_message(
            session, account_id=account_id, folder_id=live_folder_id,
            subject="Overlap term abcdefgh", received_at=now,
        )
        glacier_id = await _seed_glacier_message(
            session, account_id=account_id, glacier_folder_id=glacier_folder_id,
            subject="Overlap term abcdefgh", received_at=now,
        )

    page = await search_messages(
        q="abcdefgh", account_id=account_id, folder_ids=[glacier_folder_id],
        fields=["subject"], before=None, limit=50, scope=owner_scope([account_id])
    )
    assert {r.id for r in page.results} == {glacier_id}


@pytest.mark.asyncio
async def test_a_search_cursor_can_land_on_a_glaciered_result(
    migrated_db: DatabaseConnection,
) -> None:
    """A page that ends on an archived message goes on after it, also when
    that message is put back in between."""
    now = datetime.now(timezone.utc)
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        glacier_folder_id = await _enable_glacier(session, account_id)
        live_folder_id = await _seed_folder(session, account_id)
        newest_id = await _seed_live_message(
            session, account_id=account_id, folder_id=live_folder_id,
            subject="Cursor term cursorword newest", received_at=now,
        )
        cursor_glacier_id = await _seed_glacier_message(
            session, account_id=account_id, glacier_folder_id=glacier_folder_id,
            subject="Cursor term cursorword middle", received_at=now - timedelta(days=1),
        )
        oldest_id = await _seed_glacier_message(
            session, account_id=account_id, glacier_folder_id=glacier_folder_id,
            subject="Cursor term cursorword oldest", received_at=now - timedelta(days=2),
        )

    first_page = await search_messages(
        q="cursorword", account_id=account_id, folder_ids=None,
        fields=["subject"], before=None, limit=2, scope=owner_scope([account_id])
    )
    assert [r.id for r in first_page.results] == [newest_id, cursor_glacier_id]
    assert first_page.next_cursor is not None
    async with migrated_db.session() as session:
        await session.execute(
            text("UPDATE glacier_messages SET visible_at = NULL WHERE id = :id"),
            {"id": cursor_glacier_id},
        )
    next_page = await search_messages(
        q="cursorword", account_id=account_id, folder_ids=None, fields=["subject"],
        before=uuid.UUID(first_page.next_cursor), limit=50, scope=owner_scope([account_id])
    )
    ids = {r.id for r in next_page.results}
    assert ids == {oldest_id}
    assert newest_id not in ids
    assert cursor_glacier_id not in ids


@pytest.mark.asyncio
async def test_default_fields_do_not_crash_once_a_glacier_exists(
    migrated_db: DatabaseConnection,
) -> None:
    """The red team's reproduction: `_build_candidate_query` chained
    `.union()` a second time on what the first call had already turned
    into a `CompoundSelect` -- an `AttributeError` on every query using
    the default field set (subject, from, to, body) the instant any
    glacier exists, in the browser's own default search."""
    now = datetime.now(timezone.utc)
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        glacier_folder_id = await _enable_glacier(session, account_id)
        live_folder_id = await _seed_folder(session, account_id)
        live_id = await _seed_live_message(
            session, account_id=account_id, folder_id=live_folder_id,
            subject="Defaultfield search term", received_at=now,
        )
        glacier_id = await _seed_glacier_message(
            session, account_id=account_id, glacier_folder_id=glacier_folder_id,
            subject="Defaultfield search term", received_at=now - timedelta(days=400),
        )

    # fields=None -- api/search.py's own default (omitted entirely, it
    # is a bare FastAPI Query() default rather than a plain Python one,
    # so a direct call needs the explicit None to get the same behaviour
    # a real request gets) resolves to SEARCH_FIELDS: subject, from, to,
    # body -- the browser's own default search.
    page = await search_messages(
        q="defaultfield", account_id=account_id, folder_ids=None, fields=None,
        before=None, limit=50, scope=owner_scope([account_id])
    )
    assert {r.id for r in page.results} == {live_id, glacier_id}


@pytest.mark.asyncio
async def test_searching_the_to_field_alone_does_not_crash(
    migrated_db: DatabaseConnection,
) -> None:
    """The second union arm this bug affected on its own: fields=["to"]
    unions the to_addrs branch onto an already-empty base, and once a
    glacier exists that base itself is unioned a second time."""
    now = datetime.now(timezone.utc)
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        glacier_folder_id = await _enable_glacier(session, account_id)
        live_folder_id = await _seed_folder(session, account_id)
        await _seed_live_message(
            session, account_id=account_id, folder_id=live_folder_id,
            subject="Irrelevant", received_at=now,
        )
        await _seed_glacier_message(
            session, account_id=account_id, glacier_folder_id=glacier_folder_id,
            subject="Also irrelevant", received_at=now,
        )

    page = await search_messages(
        q="nomatch", account_id=account_id, folder_ids=None,
        fields=["to"], before=None, limit=50, scope=owner_scope([account_id])
    )
    assert page.results == []


@pytest.mark.asyncio
async def test_a_real_folder_search_never_reaches_the_glacier(
    migrated_db: DatabaseConnection,
) -> None:
    now = datetime.now(timezone.utc)
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        glacier_folder_id = await _enable_glacier(session, account_id)
        live_folder_id = await _seed_folder(session, account_id)
        live_id = await _seed_live_message(
            session, account_id=account_id, folder_id=live_folder_id,
            subject="Scoped term xyzscoped", received_at=now,
        )
        await _seed_glacier_message(
            session, account_id=account_id, glacier_folder_id=glacier_folder_id,
            subject="Scoped term xyzscoped", received_at=now,
        )

    page = await search_messages(
        q="xyzscoped", account_id=account_id, folder_ids=[live_folder_id],
        fields=["subject"], before=None, limit=50, scope=owner_scope([account_id])
    )
    assert {r.id for r in page.results} == {live_id}
