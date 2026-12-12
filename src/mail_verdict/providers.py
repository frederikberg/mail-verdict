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
from typing import TYPE_CHECKING

from sqlalchemy import text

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

_GMAIL = "a.imap_host = ANY(:gmail_hosts)"
_OWN_MAIL_ROLES_SQL = ", ".join(f"'{role}'" for role in _OWN_MAIL_ROLES)
_COPIES = f"coalesce(f.special_use, '') NOT IN ({_OWN_MAIL_ROLES_SQL})"
_CONTAINER = "f.imap_name = ANY(:gmail_containers)"
_IN_CONTAINER = (
    "split_part(f.imap_name, '/', 1) = ANY(:gmail_containers) AND f.imap_name LIKE '%/%'"
)
# Gmail's own copies (Starred, Important), decided by where they sit rather
# than by name, since the names follow the account's language.
_GMAIL_OWN_COPIES = f"{_GMAIL} AND {_IN_CONTAINER} AND {_COPIES}"
_LAST_SEGMENT = "reverse(split_part(reverse(f.imap_name), coalesce(f.separator, '/'), 1))"

# Fills only what the user has not set: a display name or a switch already
# present is kept, and visibility is decided only when the folder gets its
# preferences row, so a later choice survives the next run.
# - The folder holding everything (`all`, on any server) is named by its
#   last path segment, which the server writes in the account's language.
# - On a Gmail account, every folder that holds copies stops running the
#   pipeline and the semantic index; Gmail's container and its own copies
#   (Starred, Important) are hidden and named by their last segment.
_APPLY_DEFAULTS_SQL = f"""
INSERT INTO folder_prefs (folder_id, is_visible, display_name, pipeline_enabled)
SELECT f.id,
       NOT ({_GMAIL} AND ({_CONTAINER} OR ({_IN_CONTAINER} AND {_COPIES}))),
       CASE WHEN f.special_use = 'all' OR ({_GMAIL_OWN_COPIES}) THEN {_LAST_SEGMENT} END,
       CASE WHEN {_GMAIL} AND {_COPIES} THEN false END
FROM folders f
JOIN accounts a ON a.id = f.account_id
WHERE f.deleted_at IS NULL
  AND {{scope}}
  AND (f.special_use = 'all' OR ({_GMAIL} AND {_COPIES}))
ON CONFLICT (folder_id) DO UPDATE SET
    display_name = coalesce(folder_prefs.display_name, EXCLUDED.display_name),
    pipeline_enabled = coalesce(folder_prefs.pipeline_enabled, EXCLUDED.pipeline_enabled)
"""


async def apply_folder_defaults(
    session: AsyncSession, *, account_id: uuid.UUID, folder_id: uuid.UUID,
) -> None:
    """Set the provider defaults for one folder. Idempotent."""
    await session.execute(
        text(_APPLY_DEFAULTS_SQL.format(scope="f.id = :folder_id AND f.account_id = :account_id")),
        {
            "folder_id": folder_id, "account_id": account_id,
            "gmail_hosts": list(GMAIL_IMAP_HOSTS), "gmail_containers": list(GMAIL_CONTAINERS),
        },
    )


async def apply_folder_defaults_for_event(db: DatabaseConnection, event: PostimapEvent) -> None:
    """Apply the defaults to the folder a `folder` event names -- on the
    folder's insert, and again when its first sync completes in case the
    insert event was missed."""
    try:
        folder_id = uuid.UUID(event.folder_id) if event.folder_id else uuid.UUID(event.id)
        account_id = uuid.UUID(event.account_id)
    except ValueError:
        logger.warning("Invalid folder event payload: %s", event)
        return
    async with db.session() as session:
        await apply_folder_defaults(session, account_id=account_id, folder_id=folder_id)
