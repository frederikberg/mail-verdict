"""Naming the people a list row's mail went to."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy import select

from mail_verdict.api.contacts import live_address_books
from mail_verdict.api.deps import current_scope
from mail_verdict.auth.principal import current_principal
from mail_verdict.core.folder_roles import effective_role
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import Folder, FolderPrefs
from mail_verdict.search.contacts import contact_names

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mail_verdict.database.projection import MessageDisplay

# Where a row names whom a mail went to rather than who sent it.
_OUTGOING = ("sent", "drafts")


async def recipient_names(
    session: AsyncSession, messages: Sequence[MessageDisplay],
) -> dict[uuid.UUID, list[str | None]]:
    """For each message the names of its `to_addrs`, in their order: the
    mail's own, and for what lies in Sent or Drafts the caller's contacts
    where the mail gave a bare address. None where neither has a name."""
    named = {
        m.id: [m.recipient_names.get(address) for address in m.to_addrs] for m in messages
    }
    bare = [m for m in messages if None in named[m.id]]
    # Contacts are only the caller's: work that runs for nobody has none.
    if not bare or current_principal() is None:
        return named
    outgoing = set(await session.scalars(
        select(Folder.id).outerjoin(FolderPrefs, FolderPrefs.folder_id == Folder.id)
        .where(Folder.id.in_({m.folder_id for m in bare}), effective_role().in_(_OUTGOING))
    ))
    asked = [m for m in bare if m.folder_id in outgoing]
    if not asked:
        return named
    scope = await current_scope()
    if not scope.dav_account_ids:
        return named
    contacts = await contact_names(
        get_db_connection(), scope, await live_address_books(scope), [
            address.lower() for m in asked
            for address, name in zip(m.to_addrs, named[m.id], strict=True) if name is None
        ],
    )
    for m in asked:
        named[m.id] = [
            name or contacts.get(address.lower())
            for address, name in zip(m.to_addrs, named[m.id], strict=True)
        ]
    return named
