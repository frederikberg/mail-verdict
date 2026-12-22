"""Calendar reminders per calendar, an event's source mail, invitations set
aside.

- `calendar_prefs.notify_reminders`: "Reminders from this calendar", NULL
  until somebody decides (calendar/prefs.py's calendar_notifies()).
- `calendar_event_sources`: the mail an event was made from by hand, keyed
  on the mail's (account_id, msg_key).
- `invitation_set_aside`: the open invitation items a person set aside.

Revision ID: 0068_calendar_reminders
Revises: 0067_assistant_own_key
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "0068_calendar_reminders"
down_revision: str | None = "0067_assistant_own_key"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column("calendar_prefs", sa.Column("notify_reminders", sa.Boolean(), nullable=True))
    op.create_table(
        "calendar_event_sources",
        sa.Column("object_id", sa.Uuid(), primary_key=True),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("msg_key", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(),
        ),
    )
    op.create_table(
        "invitation_set_aside",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("item", sa.Text(), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(),
        ),
    )


def downgrade() -> None:
    op.drop_table("invitation_set_aside")
    op.drop_table("calendar_event_sources")
    op.drop_column("calendar_prefs", "notify_reminders")
