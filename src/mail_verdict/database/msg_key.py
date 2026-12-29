"""
The durable message key: (account_id, msg_key) identifies a message across
PostIMAP row-id churn -- a UIDVALIDITY change or a folder rename on a server
without persistent ids replaces every messages.id in a folder, and the RFC
5322 Message-ID header is what survives that.

Every owned table that persists something about a specific message keys on
this rather than on messages.id.

PostIMAP computes the key: a keyed hash of that header and the sender, or of
the envelope for a message without one, the same in every copy of the message
and under the account's lookup key. This server copies it from the row
(`Message.msg_key`) and never makes one.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import desc, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.database.models import GlacierMessage, Message


@dataclass(frozen=True)
class ResolvedMessage:
    """Wherever a message durably identified by (account_id, msg_key)
    lives right now."""

    kind: Literal["live", "glacier"]
    id: uuid.UUID
    folder_id: uuid.UUID


async def resolve_by_msg_key(
    session: AsyncSession, *, account_id: uuid.UUID, msg_key: bytes,
) -> ResolvedMessage | None:
    """
    One resolver from the durable (account_id, msg_key) identity to
    wherever the message it names lives right now -- a live row, a
    visible glacier row, or neither (never mirrored under this key, or
    gone for good). Every caller that needs "the current copy of this
    message" (an id a client held before a move or a glacier round trip,
    a durable reference another feature stores) goes through this
    rather than re-deriving the same two-table lookup at each call site.

    Args:
        session: Active AsyncSession
        account_id: The account the key belongs to
        msg_key: The durable identity

    Returns:
        None if nothing currently answers to this identity
    """
    live = (await resolve_live_by_msg_keys(session, [(account_id, msg_key)])).get(
        (account_id, msg_key),
    )
    if live is not None:
        return live

    glacier = (
        await session.execute(
            select(GlacierMessage.id, GlacierMessage.folder_id).where(
                GlacierMessage.account_id == account_id, GlacierMessage.msg_key == msg_key,
                GlacierMessage.visible_at.is_not(None),
            )
        )
    ).one_or_none()
    if glacier is not None:
        return ResolvedMessage(kind="glacier", id=glacier.id, folder_id=glacier.folder_id)
    return None


async def resolve_live_by_msg_keys(
    session: AsyncSession, keys: Collection[tuple[uuid.UUID, bytes]],
) -> dict[tuple[uuid.UUID, bytes], ResolvedMessage]:
    """
    The live row each (account_id, msg_key) names, in one query -- the live
    half of resolve_by_msg_key(), for a caller holding many keys that only
    wants mail still in a folder. With several live copies, the newest.

    Args:
        session: Active AsyncSession
        keys: The durable identities

    Returns:
        key -> its live message; a key with none has no entry
    """
    if not keys:
        return {}
    rows = (
        await session.execute(
            select(Message.account_id, Message.msg_key, Message.id, Message.folder_id)
            .ext(distinct_on(Message.account_id, Message.msg_key))
            .where(
                Message.account_id.in_({account_id for account_id, _ in keys}),
                Message.msg_key.in_({msg_key for _, msg_key in keys}),
                Message.expunged_at.is_(None),
            )
            .order_by(Message.account_id, Message.msg_key, desc(Message.created_at))
        )
    ).all()
    return {
        (row.account_id, row.msg_key): ResolvedMessage(
            kind="live", id=row.id, folder_id=row.folder_id,
        )
        for row in rows
        if (row.account_id, row.msg_key) in keys
    }
