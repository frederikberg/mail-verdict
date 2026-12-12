"""
What a new account turns out to hold once it exists: the folders, or the
calendars and address books, PostIMAP finds after it signs in, and the
first sync's progress on a passed card.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from sqlalchemy import Integer, Uuid, func, or_, select

from mail_verdict.assistant.setup import chat
from mail_verdict.database.models import AssistantItem, DavCollection, Folder, SyncState

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

_POLL_SECONDS = 0.5
# After the account is created, how long to wait for what it holds to be
# written: the assistant sets the account up from its folder list in the
# same turn.
_FOUND_WAIT_SECONDS = 20.0


async def folders_found(
    db: DatabaseConnection, account_id: uuid.UUID,
) -> tuple[int, int | None, int | None]:
    """How many folders a signed-in mail account has, and its first sync's
    folders done of total. Waits briefly for the folders to be written."""
    deadline = time.monotonic() + _FOUND_WAIT_SECONDS
    while True:
        async with db.session() as session:
            count = await session.scalar(
                select(func.count()).select_from(Folder).where(
                    Folder.account_id == account_id, Folder.deleted_at.is_(None),
                )
            ) or 0
            progress = (
                await session.execute(
                    select(SyncState.folders_synced, SyncState.folders_total)
                    .where(SyncState.account_id == account_id)
                )
            ).one_or_none()
        if count or time.monotonic() >= deadline:
            synced, total = (progress.folders_synced, progress.folders_total) if progress else (
                None, None,
            )
            return count, synced, total or None
        await asyncio.sleep(_POLL_SECONDS)


async def collections_found(db: DatabaseConnection, dav_account_id: uuid.UUID) -> tuple[int, int]:
    """Calendars and address books of a signed-in DAV account. Waits
    briefly for them to be written."""
    deadline = time.monotonic() + _FOUND_WAIT_SECONDS
    while True:
        async with db.session() as session:
            rows = (
                await session.execute(
                    select(DavCollection.kind, func.count())
                    .where(
                        DavCollection.account_id == dav_account_id,
                        DavCollection.deleted_at.is_(None),
                    )
                    .group_by(DavCollection.kind)
                )
            ).all()
        counts = {row[0]: row[1] for row in rows}
        if counts or time.monotonic() >= deadline:
            return counts.get("calendar", 0), counts.get("addressbook", 0)
        await asyncio.sleep(_POLL_SECONDS)


# How long after a passed test its card keeps counting the first sync.
_PROGRESS_FOLLOW = timedelta(days=1)


async def progress_once(db: DatabaseConnection) -> None:
    """Bring the folder count of every passed mail card whose account is
    still in its first sync up to date."""
    shown_synced = AssistantItem.payload["folders_synced"].astext.cast(Integer)
    shown_total = AssistantItem.payload["folders_total"].astext.cast(Integer)
    async with db.session() as session:
        rows = (
            await session.execute(
                select(
                    AssistantItem.id, AssistantItem.chat_id, AssistantItem.payload,
                    SyncState.folders_synced, SyncState.folders_total,
                )
                .join(
                    SyncState,
                    SyncState.account_id
                    == AssistantItem.payload["account"]["id"].astext.cast(Uuid),
                )
                .where(
                    AssistantItem.kind == "connection_test",
                    AssistantItem.payload["state"].astext == "passed",
                    AssistantItem.payload["account"]["dav"].astext == "false",
                    AssistantItem.updated_at > datetime.now(timezone.utc) - _PROGRESS_FOLLOW,
                    or_(shown_total.is_(None), func.coalesce(shown_synced, -1) < shown_total),
                )
            )
        ).all()
    for row in rows:
        synced, total = row.folders_synced, row.folders_total or None
        if (synced, total) == (row.payload.get("folders_synced"), row.payload.get("folders_total")):
            continue
        await chat.writer().update_item(
            row.chat_id, row.id, {"folders_synced": synced, "folders_total": total},
        )
