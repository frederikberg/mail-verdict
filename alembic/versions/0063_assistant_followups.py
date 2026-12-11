"""The assistant's own notes, a refused secret, and the alert for a server
without an encryption key.

- `assistant_notes.assistant_body`: the lines the assistant wrote down itself,
  kept apart from what the person wrote (`body`).
- `assistant_secrets.state` admits `refused`: a value a server turned down at
  sign-in.
- `alerts.kind` admits `encryption_key_missing` (alerts/encryption_key.py).

Revision ID: 0063_assistant_followups
Revises: 0062_assistant
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "0063_assistant_followups"
down_revision: str | None = "0062_assistant"
branch_labels: str | None = None
depends_on: str | None = None

_PREVIOUS_ALERT_KINDS = (
    "'mail', 'reminder', 'outbox_stalled', 'glacier_conflict', 'webhook_failed', "
    "'provider_unavailable', 'account_unowned', 'access_key_refused'"
)
_ALERT_KINDS = f"{_PREVIOUS_ALERT_KINDS}, 'encryption_key_missing'"
_PREVIOUS_SECRET_STATES = "'set', 'used', 'expired', 'removed'"
_SECRET_STATES = f"{_PREVIOUS_SECRET_STATES}, 'refused'"


def upgrade() -> None:
    op.add_column(
        "assistant_notes",
        sa.Column("assistant_body", sa.Text(), nullable=False, server_default=""),
    )
    op.drop_constraint("ck_assistant_secrets_state", "assistant_secrets", type_="check")
    op.create_check_constraint(
        "ck_assistant_secrets_state", "assistant_secrets", f"state IN ({_SECRET_STATES})",
    )
    op.drop_constraint("ck_alerts_kind", "alerts", type_="check")
    op.create_check_constraint("ck_alerts_kind", "alerts", f"kind IN ({_ALERT_KINDS})")


def downgrade() -> None:
    op.execute("DELETE FROM alerts WHERE kind = 'encryption_key_missing'")
    op.drop_constraint("ck_alerts_kind", "alerts", type_="check")
    op.create_check_constraint("ck_alerts_kind", "alerts", f"kind IN ({_PREVIOUS_ALERT_KINDS})")
    op.execute("UPDATE assistant_secrets SET state = 'removed' WHERE state = 'refused'")
    op.drop_constraint("ck_assistant_secrets_state", "assistant_secrets", type_="check")
    op.create_check_constraint(
        "ck_assistant_secrets_state", "assistant_secrets",
        f"state IN ({_PREVIOUS_SECRET_STATES})",
    )
    op.drop_column("assistant_notes", "assistant_body")
