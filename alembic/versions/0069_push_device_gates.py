"""Calendar notifications per device: reminders and invitations opt-in, and
the device's time zone.

- `push_subscriptions.reminders_enabled`: false on every existing device,
  and false by default for every device registered from now on.
  Registration never writes it, so only an app that knows the `reminder`
  kind turns it on.
- `push_subscriptions.invitations_enabled`: the same opt-in for the
  `invitation` kind, false by default.
- `push_subscriptions.time_zone` / `time_zone_changed_at`: the IANA zone
  the device last reported, and when that value last changed.
- `alerts.kind` admits `invitation`.

Revision ID: 0069_push_device_gates
Revises: 0068_calendar_reminders
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "0069_push_device_gates"
down_revision: str | None = "0068_calendar_reminders"
branch_labels: str | None = None
depends_on: str | None = None

_PREVIOUS_ALERT_KINDS = (
    "'mail', 'reminder', 'outbox_stalled', 'glacier_conflict', 'webhook_failed', "
    "'provider_unavailable', 'account_unowned', 'access_key_refused', "
    "'encryption_key_missing', 'assistant_waiting'"
)
_ALERT_KINDS = f"{_PREVIOUS_ALERT_KINDS}, 'invitation'"


def upgrade() -> None:
    op.execute("UPDATE push_subscriptions SET reminders_enabled = false")
    op.alter_column("push_subscriptions", "reminders_enabled", server_default=sa.false())
    op.add_column(
        "push_subscriptions",
        sa.Column("invitations_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("push_subscriptions", sa.Column("time_zone", sa.Text(), nullable=True))
    op.add_column(
        "push_subscriptions",
        sa.Column("time_zone_changed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.drop_constraint("ck_alerts_kind", "alerts", type_="check")
    op.create_check_constraint("ck_alerts_kind", "alerts", f"kind IN ({_ALERT_KINDS})")


def downgrade() -> None:
    """Leaves reminders_enabled false wherever the upgrade set it: which
    devices had it on before is not recorded anywhere."""
    op.execute("DELETE FROM alerts WHERE kind = 'invitation'")
    op.drop_constraint("ck_alerts_kind", "alerts", type_="check")
    op.create_check_constraint("ck_alerts_kind", "alerts", f"kind IN ({_PREVIOUS_ALERT_KINDS})")
    op.drop_column("push_subscriptions", "time_zone_changed_at")
    op.drop_column("push_subscriptions", "time_zone")
    op.drop_column("push_subscriptions", "invitations_enabled")
    op.alter_column("push_subscriptions", "reminders_enabled", server_default=sa.true())
