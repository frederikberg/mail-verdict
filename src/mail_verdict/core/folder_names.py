"""
The name a folder is shown with: its own display name (the server's, then the
person's), else a role label for a special-use folder, else the server's raw
name -- so Posteo's "INBOX" reads "Inbox". The web client's `folderDisplayName`
(ui/src/lib/folders.ts) is the same rule.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func

ROLE_LABELS = {
    "inbox": "Inbox", "drafts": "Drafts", "sent": "Sent", "archive": "Archive",
    "junk": "Junk", "trash": "Trash",
}


def folder_display_name(display_name: str | None, role: str | None, imap_name: str) -> str:
    """A folder's shown name from its display name, effective role and
    server name."""
    if display_name:
        return display_name
    return ROLE_LABELS.get((role or "").lower(), imap_name)


def name_columns() -> tuple[Any, Any]:
    """The display name and effective role of a folder as select columns,
    labelled `shown_name` and `role`; the query joins `FolderPrefs` on the
    folder with an outer join."""
    from mail_verdict.core.folder_roles import effective_role
    from mail_verdict.database.models import Folder, FolderPrefs

    return (
        func.coalesce(Folder.display_name, FolderPrefs.display_name).label("shown_name"),
        effective_role().label("role"),
    )
