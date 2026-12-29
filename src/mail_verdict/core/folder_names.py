"""
The name a folder is shown with: its own display name (the server's, then the
person's), else a role label for a special-use folder, else the server's raw
name -- so Posteo's "INBOX" reads "Inbox". The web client's `folderDisplayName`
(ui/src/lib/folders.ts) is the same rule.
"""

from __future__ import annotations

from typing import Any

ROLE_LABELS = {
    "inbox": "Inbox", "drafts": "Drafts", "sent": "Sent", "archive": "Archive",
    "junk": "Junk", "trash": "Trash",
}


def folder_display_name(
    display_name: str | None, role: str | None, imap_name: str, own_name: str | None = None,
) -> str:
    """A folder's shown name from its display name on the server, effective
    role and server name, and the name the person gave it here."""
    if shown := display_name or own_name:
        return shown
    return ROLE_LABELS.get((role or "").lower(), imap_name)


def name_columns() -> tuple[Any, Any, Any]:
    """A folder's two display names and its effective role as select columns,
    labelled `shown_name`, `own_name` and `role`, for `folder_display_name`;
    the query joins `FolderPrefs` on the folder with an outer join."""
    from mail_verdict.core.folder_roles import effective_role
    from mail_verdict.database.models import Folder, FolderPrefs

    return (
        Folder.display_name.label("shown_name"),
        FolderPrefs.display_name.label("own_name"),
        effective_role().label("role"),
    )
