"""
Mail providers whose folder layout needs handling on MailVerdict's side.

Gmail exposes labels as IMAP folders and `[Gmail]/All Mail` as the `all`
role, so one message appears in its label folders, in Starred, in All
Mail and in the inbox at once. PostIMAP mirrors every copy faithfully;
what MailVerdict does with the copies is set here, once per folder.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from mail_verdict.database.models import Account, Folder, FolderPrefs
from mail_verdict.database.owner import owner_of

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.postimap.listener import PostimapEvent

logger = logging.getLogger(__name__)

GMAIL_IMAP_HOSTS: tuple[str, ...] = ("imap.gmail.com", "imap.googlemail.com")

# The folder Gmail keeps its own folders under, by the account's language
# setting; older servers list it as a folder of its own.
GMAIL_CONTAINERS: tuple[str, ...] = ("[Gmail]", "[Google Mail]")

# Roles whose folders hold mail of their own on Gmail; every other folder
# (labels, Starred, Important) holds copies.
_OWN_MAIL_ROLES = ("inbox", "sent", "drafts", "trash", "junk", "archive", "all")


class FolderDefaults(NamedTuple):
    """What a folder's preferences start with; None leaves a value unset."""

    is_visible: bool
    display_name: str | None
    pipeline_enabled: bool | None


def folder_defaults(
    imap_host: str, imap_name: str, separator: str | None, role: str | None,
) -> FolderDefaults | None:
    """
    The provider defaults of one folder, None for a folder that needs none.

    - The folder holding everything (`all`, on any server) is named by its
      last path segment, which the server writes in the account's language.
    - On a Gmail account, every folder that holds copies stops running the
      pipeline and the semantic index; Gmail's container and its own copies
      (Starred, Important) are hidden and named by their last segment. Which
      ones those are is decided by where they sit, since their names follow
      the account's language.
    """
    copies = imap_host in GMAIL_IMAP_HOSTS and role not in _OWN_MAIL_ROLES
    if role != "all" and not copies:
        return None
    top, _, below = imap_name.partition("/")
    gmails_own = copies and top in GMAIL_CONTAINERS and bool(below)
    return FolderDefaults(
        is_visible=not (gmails_own or (copies and imap_name in GMAIL_CONTAINERS)),
        display_name=(
            imap_name.rsplit(separator or "/", 1)[-1] if role == "all" or gmails_own else None
        ),
        pipeline_enabled=False if copies else None,
    )


async def apply_folder_defaults(
    session: AsyncSession, *, account_id: uuid.UUID, folder_id: uuid.UUID,
) -> None:
    """Set the provider defaults for one folder, only where the person has set
    nothing: a display name or a switch already present is kept, and
    visibility is decided only when the folder gets its preferences row, so a
    later choice survives the next run."""
    row = (
        await session.execute(
            select(Folder.imap_name, Folder.separator, Folder.special_use, Account.connection)
            .join(Account, Account.id == Folder.account_id)
            .where(
                Folder.id == folder_id, Folder.account_id == account_id,
                Folder.deleted_at.is_(None),
            )
        )
    ).one_or_none()
    if row is None:
        return
    defaults = folder_defaults(
        row.connection["imap"]["host"], row.imap_name, row.separator, row.special_use,
    )
    if defaults is None:
        return
    created = await session.scalar(
        pg_insert(FolderPrefs)
        .values(
            folder_id=folder_id, account_id=account_id, user_id=owner_of(account_id),
            **defaults._asdict(),
        )
        .on_conflict_do_nothing(index_elements=["folder_id"])
        .returning(FolderPrefs.folder_id)
    )
    if created is not None:
        return
    prefs = await session.get_one(FolderPrefs, folder_id, with_for_update=True)
    if prefs.display_name is None and defaults.display_name is not None:
        prefs.display_name = defaults.display_name
    if prefs.pipeline_enabled is None and defaults.pipeline_enabled is not None:
        prefs.pipeline_enabled = defaults.pipeline_enabled
    await session.flush()


async def apply_folder_defaults_for_event(db: DatabaseConnection, event: PostimapEvent) -> None:
    """Apply the defaults to the folder a `folder` event names -- on the
    folder's insert, and again when its first sync completes in case the
    insert event was missed."""
    try:
        folder_id = uuid.UUID(event.folder_id) if event.folder_id else uuid.UUID(event.id)
        account_id = uuid.UUID(event.account_id)
    except ValueError:
        logger.warning("Invalid ids in a folder event")
        return
    async with db.session() as session:
        await apply_folder_defaults(session, account_id=account_id, folder_id=folder_id)
