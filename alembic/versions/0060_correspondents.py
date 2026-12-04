"""Correspondents: the addresses an account has exchanged mail with.

One row per account and address, with how often and how recently mail went
to it and came from it -- what the compose autocomplete offers beside the
address book. `correspondent_cursors` holds how far the harvest has read each
folder (correspondents/index.py). Neither table has a foreign key onto
PostIMAP's tables (docs/architecture.md); an account's rows are removed with
the account.

Revision ID: 0060_correspondents
Revises: 0059_access_key_refused_alert
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "0060_correspondents"
down_revision: str | None = "0059_access_key_refused_alert"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "correspondents",
        sa.Column("account_id", sa.Uuid(), primary_key=True),
        sa.Column("address", sa.Text(), primary_key=True),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column("sent_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("received_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_received_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "correspondent_cursors",
        sa.Column("folder_id", sa.Uuid(), primary_key=True),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("uidvalidity", sa.BigInteger(), nullable=True),
        sa.Column("last_uid", sa.BigInteger(), nullable=False),
    )
    op.create_index(
        "idx_correspondent_cursors_account", "correspondent_cursors", ["account_id"],
    )


def downgrade() -> None:
    op.drop_index("idx_correspondent_cursors_account", table_name="correspondent_cursors")
    op.drop_table("correspondent_cursors")
    op.drop_table("correspondents")
