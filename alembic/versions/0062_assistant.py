"""The assistant: chats, their items, runs, model messages, secrets, attachments,
notes and trial accounts, and each user's switch and monthly allowance.

Every table under a chat goes with it. None has a foreign key onto a PostIMAP
table (docs/architecture.md).

Revision ID: 0062_assistant
Revises: 0061_push_read_sync
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "0062_assistant"
down_revision: str | None = "0061_push_read_sync"
branch_labels: str | None = None
depends_on: str | None = None

_EMPTY_OBJECT = sa.text("'{}'::jsonb")


def _created_at() -> sa.Column[sa.DateTime]:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(),
    )


def _updated_at() -> sa.Column[sa.DateTime]:
    return sa.Column(
        "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(),
    )


def _chat_id() -> sa.Column[sa.Uuid]:
    return sa.Column(
        "chat_id", sa.Uuid(), sa.ForeignKey("assistant_chats.id", ondelete="CASCADE"),
        nullable=False,
    )


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "assistant_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "users", sa.Column("assistant_monthly_allowance_tokens", sa.BigInteger(), nullable=True),
    )

    op.create_table(
        "assistant_chats",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("title", sa.Text(), nullable=False, server_default=""),
        sa.Column("title_source", sa.Text(), nullable=False, server_default="auto"),
        sa.Column("starter_kind", sa.Text(), nullable=False),
        sa.Column("starter", JSONB(), nullable=False, server_default=_EMPTY_OBJECT),
        sa.Column("status", sa.Text(), nullable=False, server_default="idle"),
        sa.Column("preview", sa.Text(), nullable=False, server_default=""),
        sa.Column("version", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_seq", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("context_epoch", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("context_tokens", sa.Integer(), nullable=True),
        _created_at(),
        _updated_at(),
        sa.CheckConstraint(
            "status IN ('idle', 'running', 'waiting', 'failed')", name="ck_assistant_chats_status",
        ),
        sa.CheckConstraint(
            "title_source IN ('auto', 'user')", name="ck_assistant_chats_title_source",
        ),
    )
    op.create_index(
        "ix_assistant_chats_user_updated", "assistant_chats", ["user_id", "updated_at"],
    )

    op.create_table(
        "assistant_items",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _chat_id(),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("state", sa.Text(), nullable=True),
        sa.Column("fallback_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("payload", JSONB(), nullable=False, server_default=_EMPTY_OBJECT),
        sa.Column("internal", JSONB(), nullable=False, server_default=_EMPTY_OBJECT),
        sa.Column("client_id", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        _created_at(),
        _updated_at(),
        sa.UniqueConstraint("chat_id", "seq", name="uq_assistant_items_chat_seq"),
        sa.UniqueConstraint("chat_id", "client_id", name="uq_assistant_items_chat_client_id"),
    )
    op.create_index("ix_assistant_items_chat_version", "assistant_items", ["chat_id", "version"])
    op.create_index(
        "ix_assistant_items_open_expiry", "assistant_items", ["expires_at"],
        postgresql_where=sa.text("state = 'open' AND expires_at IS NOT NULL"),
    )

    op.create_table(
        "assistant_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _chat_id(),
        sa.Column("kind", sa.Text(), nullable=False, server_default="message"),
        sa.Column("status", sa.Text(), nullable=False, server_default="queued"),
        sa.Column("steps", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("step_budget", sa.Integer(), nullable=False),
        sa.Column("stop_requested", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("exempt", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("timezone", sa.Text(), nullable=True),
        sa.Column("pending", JSONB(), nullable=False, server_default=_EMPTY_OBJECT),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("claimed_by", sa.Text(), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        _created_at(),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("kind IN ('message', 'compact')", name="ck_assistant_runs_kind"),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'waiting', 'done', 'stopped', 'failed')",
            name="ck_assistant_runs_status",
        ),
    )
    op.create_index(
        "uq_assistant_runs_active_chat", "assistant_runs", ["chat_id"], unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running', 'waiting')"),
    )
    op.create_index(
        "ix_assistant_runs_status_lease", "assistant_runs", ["status", "lease_until"],
    )

    op.create_table(
        "assistant_model_messages",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        _chat_id(),
        sa.Column("epoch", sa.Integer(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("content", JSONB(), nullable=False),
        _created_at(),
        sa.UniqueConstraint(
            "chat_id", "epoch", "seq", name="uq_assistant_model_messages_chat_epoch_seq",
        ),
    )

    op.create_table(
        "assistant_secrets",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _chat_id(),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("encrypted_value", sa.LargeBinary(), nullable=True),
        sa.Column("state", sa.Text(), nullable=False, server_default="set"),
        sa.Column("used_for", sa.Text(), nullable=True),
        _created_at(),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("chat_id", "name", name="uq_assistant_secrets_chat_name"),
        sa.CheckConstraint(
            "state IN ('set', 'used', 'expired', 'removed')", name="ck_assistant_secrets_state",
        ),
    )
    op.create_index(
        "ix_assistant_secrets_expiry", "assistant_secrets", ["expires_at"],
        postgresql_where=sa.text("encrypted_value IS NOT NULL"),
    )

    op.create_table(
        "assistant_attachments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _chat_id(),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("content_type", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        _created_at(),
    )
    op.create_index("ix_assistant_attachments_chat", "assistant_attachments", ["chat_id"])

    op.create_table(
        "assistant_notes",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        _updated_at(),
    )

    op.create_table(
        "assistant_trial_accounts",
        sa.Column("account_id", sa.Uuid(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("chat_id", sa.Uuid(), nullable=True),
        _created_at(),
        sa.CheckConstraint("kind IN ('mail', 'dav')", name="ck_assistant_trial_accounts_kind"),
    )
    op.create_index(
        "ix_assistant_trial_accounts_user_id", "assistant_trial_accounts", ["user_id"],
    )


def downgrade() -> None:
    op.drop_table("assistant_trial_accounts")
    op.drop_table("assistant_notes")
    op.drop_table("assistant_attachments")
    op.drop_table("assistant_secrets")
    op.drop_table("assistant_model_messages")
    op.drop_table("assistant_runs")
    op.drop_table("assistant_items")
    op.drop_table("assistant_chats")
    op.drop_column("users", "assistant_monthly_allowance_tokens")
    op.drop_column("users", "assistant_enabled")
