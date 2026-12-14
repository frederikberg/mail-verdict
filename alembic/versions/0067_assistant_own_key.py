"""A person's own Anthropic key for the assistant, and the alert for a
confirmation card that waits.

- `users.assistant_api_key_encrypted`: the person's own key, encrypted with
  the server's encryption key (assistant/own_key.py). With one, their chats
  are billed to it and the monthly allowance does not apply.
- `alerts.kind` admits `assistant_waiting` (alerts/assistant_waiting.py).

Revision ID: 0067_assistant_own_key
Revises: 0066_embedding_skipped
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "0067_assistant_own_key"
down_revision: str | None = "0066_embedding_skipped"
branch_labels: str | None = None
depends_on: str | None = None

_PREVIOUS_ALERT_KINDS = (
    "'mail', 'reminder', 'outbox_stalled', 'glacier_conflict', 'webhook_failed', "
    "'provider_unavailable', 'account_unowned', 'access_key_refused', "
    "'encryption_key_missing'"
)
_ALERT_KINDS = f"{_PREVIOUS_ALERT_KINDS}, 'assistant_waiting'"


def upgrade() -> None:
    op.add_column(
        "users", sa.Column("assistant_api_key_encrypted", sa.LargeBinary(), nullable=True),
    )
    op.drop_constraint("ck_alerts_kind", "alerts", type_="check")
    op.create_check_constraint("ck_alerts_kind", "alerts", f"kind IN ({_ALERT_KINDS})")


def downgrade() -> None:
    op.execute("DELETE FROM alerts WHERE kind = 'assistant_waiting'")
    op.drop_constraint("ck_alerts_kind", "alerts", type_="check")
    op.create_check_constraint("ck_alerts_kind", "alerts", f"kind IN ({_PREVIOUS_ALERT_KINDS})")
    op.drop_column("users", "assistant_api_key_encrypted")
