"""An embedding that keeps failing is skipped, and a failed one is retried
in rounds.

- `message_embeddings.status` admits `skipped`: the row no longer counts as
  failed, and its `last_error` stays as the reason.
- `message_embeddings.retry_rounds` counts how often the reconciler has put
  a failed row back in the queue.

Revision ID: 0066_embedding_skipped
Revises: 0065_own_address_identity
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "0066_embedding_skipped"
down_revision: str | None = "0065_own_address_identity"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "message_embeddings",
        sa.Column("retry_rounds", sa.Integer, nullable=False, server_default="0"),
    )
    op.drop_constraint("ck_message_embeddings_status", "message_embeddings", type_="check")
    op.create_check_constraint(
        "ck_message_embeddings_status", "message_embeddings",
        "status IN ('pending', 'claimed', 'done', 'failed', 'skipped')",
    )


def downgrade() -> None:
    op.execute("UPDATE message_embeddings SET status = 'failed' WHERE status = 'skipped'")
    op.drop_constraint("ck_message_embeddings_status", "message_embeddings", type_="check")
    op.create_check_constraint(
        "ck_message_embeddings_status", "message_embeddings",
        "status IN ('pending', 'claimed', 'done', 'failed')",
    )
    op.drop_column("message_embeddings", "retry_rounds")
