"""A Web Push device says whether it handles the silent read-sync message.

A browser and an Android helper app share the `webpush` transport, but only
the app understands `{"type": "read-sync", ...}`; a browser that receives a
push raising no notification may show a generic notice. `read_sync` is the
marker the sender filters on; existing rows are false until the device
registers again.

Revision ID: 0061_push_read_sync
Revises: 0060_correspondents
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "0061_push_read_sync"
down_revision: str | None = "0060_correspondents"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "push_subscriptions",
        sa.Column("read_sync", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )


def downgrade() -> None:
    op.drop_column("push_subscriptions", "read_sync")
