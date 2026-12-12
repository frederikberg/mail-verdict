"""The folder holding every mail of an account is no longer the Archive, and
a folder's role can be taken away.

- A folder the server flags `all` (Gmail's All Mail) was given the explicit
  role `archive` when it appeared. It loses that role and keeps `all`, named
  by the last segment of its server name where it has no name of its own.
  Mail in it is then no longer kept read, swept to the glacier or counted as
  archived; the Archive action still files into it while the account has no
  archive folder (core/folder_roles.py's archive_target).
- `folder_prefs.special_use_override` admits `none`: no role, whatever the
  server flags.

Revision ID: 0064_all_mail_role
Revises: 0063_assistant_followups
"""

from __future__ import annotations

from alembic import op

revision: str = "0064_all_mail_role"
down_revision: str | None = "0063_assistant_followups"
branch_labels: str | None = None
depends_on: str | None = None


_PREVIOUS_ROLES = "'inbox', 'sent', 'drafts', 'trash', 'junk', 'archive', 'all', 'flagged'"
_ROLES = f"{_PREVIOUS_ROLES}, 'none'"


def _allow(roles: str) -> None:
    op.drop_constraint("ck_folder_prefs_special_use_override", "folder_prefs", type_="check")
    op.create_check_constraint(
        "ck_folder_prefs_special_use_override", "folder_prefs",
        f"special_use_override IN ({roles})",
    )


def upgrade() -> None:
    _allow(_ROLES)
    op.execute(
        """
        UPDATE folder_prefs fp
        SET special_use_override = NULL,
            display_name = coalesce(
                fp.display_name,
                reverse(split_part(reverse(f.imap_name), coalesce(f.separator, '/'), 1))
            )
        FROM folders f
        WHERE f.id = fp.folder_id
          AND f.special_use = 'all'
          AND fp.special_use_override = 'archive'
        """
    )


def downgrade() -> None:
    op.execute("UPDATE folder_prefs SET special_use_override = NULL "
               "WHERE special_use_override = 'none'")
    _allow(_PREVIOUS_ROLES)
    op.execute(
        """
        UPDATE folder_prefs fp
        SET special_use_override = 'archive'
        FROM folders f
        WHERE f.id = fp.folder_id
          AND f.special_use = 'all'
          AND fp.special_use_override IS NULL
        """
    )
