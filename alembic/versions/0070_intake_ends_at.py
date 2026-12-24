"""When an invitation mail stops waiting by its own time.

- `calendar_intake.ends_at`: for a REQUEST about one event or one occurrence,
  when that ends; NULL for a series, a cancellation, and every row written
  before this revision. Nothing is backfilled: the event's time is only in
  the mail's attachment, and the invitations list writes it on its first
  read of such a row.

Revision ID: 0070_intake_ends_at
Revises: 0069_push_device_gates
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "0070_intake_ends_at"
down_revision: str | None = "0069_push_device_gates"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "calendar_intake", sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("calendar_intake", "ends_at")
