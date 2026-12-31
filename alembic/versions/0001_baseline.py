"""The tables this server owns.

PostIMAP's tables are created by its own schema, before this runs; nothing
here refers to one of them.

Revision ID: 0001_baseline
Revises:
"""

# ruff: noqa: E501
from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0001_baseline"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create the tables."""
    op.create_table(
        "circuit_breakers",
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), server_default="closed", nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retry_after", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "reason IS NULL OR reason ~ '^[a-z0-9_]{1,40}$'", name="ck_circuit_breakers_reason"
        ),
        sa.CheckConstraint(
            "state IN ('closed', 'open', 'suspended')",
            name="ck_circuit_breakers_state",
        ),
        sa.PrimaryKeyConstraint("name"),
    )
    op.create_table(
        "provider_credentials",
        sa.Column("provider", sa.String(length=50), nullable=False),
        sa.Column("encrypted_key", sa.LargeBinary(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("provider"),
    )
    op.create_table(
        "queue_state",
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), server_default="running", nullable=False),
        sa.Column("concurrency", sa.Integer(), server_default="1", nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("concurrency >= 0", name="ck_queue_state_concurrency"),
        sa.CheckConstraint("state IN ('running', 'paused')", name="ck_queue_state_state"),
        sa.PrimaryKeyConstraint("name"),
    )
    op.create_table(
        "settings",
        sa.Column("category", sa.String(length=100), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("category"),
    )
    op.create_table(
        "usage_export_state",
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("last_id", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_error_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("name"),
    )
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.Text(), nullable=True),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), server_default="user", nullable=False),
        sa.Column("disabled", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("content_version", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_open_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("parked_for", sa.Uuid(), nullable=True),
        sa.Column("parked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("parked_account_ids", sa.ARRAY(sa.Uuid()), nullable=True),
        sa.Column("asked_to_open_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "assistant_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column("assistant_monthly_allowance_tokens", sa.BigInteger(), nullable=True),
        sa.Column("assistant_api_key", sa.LargeBinary(), nullable=True),
        sa.CheckConstraint("role IN ('admin', 'user')", name="ck_users_role"),
        sa.ForeignKeyConstraint(["parked_for"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "vapid_keypair",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("encrypted_private_key", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("id = 1", name="ck_vapid_keypair_singleton"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "access_key_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), nullable=True),
        sa.Column("detail", sa.LargeBinary(), nullable=True),
        sa.Column(
            "at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(
            "kind IN ('created', 'changed', 'revoked', 'refused')", name="ck_access_key_events_kind"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("access_key_events", schema=None) as batch_op:
        batch_op.create_index("ix_access_key_events_subject_at", ["subject", "at"], unique=False)
        batch_op.create_index(batch_op.f("ix_access_key_events_user_id"), ["user_id"], unique=False)

    op.create_table(
        "account_owners",
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("account_id"),
    )
    with op.batch_alter_table("account_owners", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_account_owners_user_id"), ["user_id"], unique=False)

    op.create_table(
        "account_prefs",
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("emoji", sa.LargeBinary(), nullable=True),
        sa.Column("spam_enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("folder_order", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("trash_retention_days", sa.Integer(), nullable=True),
        sa.Column("junk_retention_days", sa.Integer(), nullable=True),
        sa.Column("orders_enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("glacier_enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("glacier_folder_id", sa.Uuid(), nullable=True),
        sa.Column("glacier_auto_days", sa.Integer(), nullable=True),
        sa.Column("glacier_sweep_last_refusal", sa.LargeBinary(), nullable=True),
        sa.CheckConstraint(
            "glacier_auto_days >= 1", name="ck_account_prefs_glacier_auto_days_min",
        ),
        sa.CheckConstraint(
            "junk_retention_days >= 1", name="ck_account_prefs_junk_retention_days_min",
        ),
        sa.CheckConstraint(
            "trash_retention_days >= 1", name="ck_account_prefs_trash_retention_days_min",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("account_id"),
        sa.UniqueConstraint("glacier_folder_id"),
    )
    with op.batch_alter_table("account_prefs", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_account_prefs_user_id"), ["user_id"], unique=False)

    op.create_table(
        "alerts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("code", sa.Text(), nullable=True),
        sa.Column("deliver_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("title", sa.LargeBinary(), nullable=True),
        sa.Column("body", sa.LargeBinary(), nullable=True),
        sa.Column("url", sa.LargeBinary(), nullable=True),
        sa.Column("dedupe_key", sa.Text(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=True),
        sa.Column("message_id", sa.Uuid(), nullable=True),
        sa.Column("folder_id", sa.Uuid(), nullable=True),
        sa.Column("object_id", sa.Uuid(), nullable=True),
        sa.Column("recurrence_id", sa.Text(), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dismissed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("code IS NULL OR code ~ '^[a-z0-9_.:-]{1,80}$'", name="ck_alerts_code"),
        sa.CheckConstraint(
            "user_id IS NOT NULL OR (title IS NULL AND body IS NULL AND url IS NULL)",
            name="ck_alerts_ownerless_has_no_text",
        ),
        sa.CheckConstraint(
            "kind IN ('mail', 'mail_summary', 'mail_in_summary', 'reminder', 'invitation', "
            "'outbox_stalled', 'glacier_conflict', 'webhook_failed', 'provider_unavailable', "
            "'account_unowned', 'access_key_refused', 'encryption_key_missing', "
            "'assistant_waiting', 'device_approval', 'restore_lost', "
            "'calendar_refused', 'calendar_waiting')",
            name="ck_alerts_kind",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.CheckConstraint(
            "recurrence_id ~ '^[0-9TZ]{1,20}$'", name="ck_alerts_recurrence_id"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("dedupe_key"),
    )
    with op.batch_alter_table("alerts", schema=None) as batch_op:
        batch_op.create_index(
            "idx_alerts_object",
            ["object_id"],
            unique=False,
            postgresql_where=sa.text("object_id IS NOT NULL"),
        )
        batch_op.create_index(
            "idx_alerts_due",
            ["deliver_at"],
            unique=False,
            postgresql_where=sa.text("delivered_at IS NULL"),
        )
        batch_op.create_index(
            "idx_alerts_unresolved_mail",
            ["message_id"],
            unique=False,
            postgresql_where=sa.text("kind = 'mail' AND dismissed_at IS NULL"),
        )
        batch_op.create_index(batch_op.f("ix_alerts_user_id"), ["user_id"], unique=False)

    op.create_table(
        "assistant_chats",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("headline", sa.LargeBinary(), nullable=False),
        sa.Column("title_source", sa.Text(), server_default="auto", nullable=False),
        sa.Column("starter_kind", sa.Text(), nullable=False),
        sa.Column("starter", sa.LargeBinary(), nullable=True),
        sa.Column("status", sa.Text(), server_default="idle", nullable=False),
        sa.Column("version", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("next_seq", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("context_epoch", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("context_tokens", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('idle', 'running', 'waiting', 'failed')", name="ck_assistant_chats_status"
        ),
        sa.CheckConstraint(
            "title_source IN ('auto', 'user')", name="ck_assistant_chats_title_source"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.CheckConstraint(
            "starter_kind IN ('blank', 'mail', 'rule', 'setup_mail', 'setup_dav', 'fix_account')",
            name="ck_assistant_chats_starter_kind",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("assistant_chats", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_assistant_chats_user_id"), ["user_id"], unique=False)
        batch_op.create_index(
            "ix_assistant_chats_user_updated", ["user_id", "updated_at"], unique=False
        )

    op.create_table(
        "assistant_notes",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("body", sa.LargeBinary(), nullable=False),
        sa.Column("assistant_body", sa.LargeBinary(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )
    op.create_table(
        "identities",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.LargeBinary(), nullable=False),
        sa.Column("email_hash", sa.LargeBinary(), nullable=False),
        sa.Column("display_name", sa.LargeBinary(), nullable=True),
        sa.Column("is_default", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("identities", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_identities_account_id"), ["account_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_identities_user_id"), ["user_id"], unique=False)
        batch_op.create_index(
            "uq_identities_account_email", ["account_id", "email_hash"], unique=True
        )
        batch_op.create_index(
            "uq_identities_default",
            ["account_id"],
            unique=True,
            postgresql_where=sa.text("is_default"),
        )

    op.create_table(
        "calendar_event_sources",
        sa.Column("object_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("msg_key", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("object_id"),
    )
    with op.batch_alter_table("calendar_event_sources", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_calendar_event_sources_user_id"), ["user_id"], unique=False
        )

    op.create_table(
        "calendar_intake",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("msg_key", sa.LargeBinary(), nullable=False),
        sa.Column("ical_uid", sa.LargeBinary(), nullable=False),
        sa.Column("ical_uid_hash", sa.LargeBinary(), nullable=False),
        sa.Column("method", sa.Text(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=True),
        sa.Column("recurrence_id", sa.Text(), nullable=True),
        sa.Column("dav_account_id", sa.Uuid(), nullable=True),
        sa.Column("collection_id", sa.Uuid(), nullable=True),
        sa.Column("object_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("reason", sa.LargeBinary(), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "method IN ('REQUEST', 'REPLY', 'CANCEL', 'COUNTER')", name="ck_calendar_intake_method"
        ),
        sa.CheckConstraint(
            "status IN ('imported', 'updated', 'cancelled', 'ignored_stale', 'unlinked', "
            "'failed', 'ignored', 'unauthorized', 'pending', 'pending_review')",
            name="ck_calendar_intake_status",
        ),
        sa.CheckConstraint(
            "recurrence_id ~ '^[0-9TZ]{1,20}$'", name="ck_calendar_intake_recurrence_id"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("account_id", "msg_key", name="uq_calendar_intake_account_msg_key"),
    )
    with op.batch_alter_table("calendar_intake", schema=None) as batch_op:
        batch_op.create_index("idx_calendar_intake_uid", ["user_id", "ical_uid_hash"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_calendar_intake_object_id"), ["object_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_calendar_intake_user_id"), ["user_id"], unique=False)

    op.create_table(
        "calendar_links_revision",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("revision", sa.Integer(), server_default="0", nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )
    op.create_table(
        "calendar_prefs",
        sa.Column("collection_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("identity_id", sa.Uuid(), nullable=True),
        sa.Column("intake", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("is_visible", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), nullable=True),
        sa.Column("color_override", sa.Text(), nullable=True),
        sa.Column("default_reminder_minutes", sa.Integer(), nullable=True),
        sa.Column("reminders_enabled", sa.Boolean(), nullable=True),
        sa.Column("notify_reminders", sa.Boolean(), nullable=True),
        sa.CheckConstraint(
            "color_override ~ '^#[0-9A-Fa-f]{3,8}$'", name="ck_calendar_prefs_color_override"
        ),
        sa.ForeignKeyConstraint(["identity_id"], ["identities.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("collection_id"),
    )
    with op.batch_alter_table("calendar_prefs", schema=None) as batch_op:
        batch_op.create_index(
            "uq_calendar_prefs_intake",
            ["identity_id"],
            unique=True,
            postgresql_where=sa.text("intake"),
        )
        batch_op.create_index(
            batch_op.f("ix_calendar_prefs_identity_id"), ["identity_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_calendar_prefs_user_id"), ["user_id"], unique=False)

    op.create_table(
        "calendar_replies",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("object_id", sa.Uuid(), nullable=False),
        sa.Column("recurrence_id", sa.Text(), nullable=True),
        sa.Column("identity_id", sa.Uuid(), nullable=True),
        sa.Column("partstat", sa.Text(), nullable=False),
        sa.Column("outbox_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "partstat IN ('accepted', 'declined', 'tentative')", name="ck_calendar_replies_partstat"
        ),
        sa.CheckConstraint(
            "recurrence_id ~ '^[0-9TZ]{1,20}$'", name="ck_calendar_replies_recurrence_id"
        ),
        sa.ForeignKeyConstraint(["identity_id"], ["identities.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("calendar_replies", schema=None) as batch_op:
        batch_op.create_index(
            "idx_calendar_replies_object",
            ["object_id", "recurrence_id", "identity_id", sa.literal_column("created_at DESC")],
            unique=False,
        )
        batch_op.create_index(batch_op.f("ix_calendar_replies_user_id"), ["user_id"], unique=False)

    op.create_table(
        "dav_account_owners",
        sa.Column("dav_account_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("dav_account_id"),
    )
    with op.batch_alter_table("dav_account_owners", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_dav_account_owners_user_id"), ["user_id"], unique=False
        )

    op.create_table(
        "folder_prefs",
        sa.Column("folder_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("is_visible", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("display_name", sa.LargeBinary(), nullable=True),
        sa.Column("special_use_override", sa.Text(), nullable=True),
        sa.Column("pipeline_enabled", sa.Boolean(), nullable=True),
        sa.CheckConstraint(
            "special_use_override IN ('inbox', 'sent', 'drafts', 'trash', 'junk', 'archive', 'all', 'flagged', 'none')",
            name="ck_folder_prefs_special_use_override",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("folder_id"),
    )
    with op.batch_alter_table("folder_prefs", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_folder_prefs_account_id"), ["account_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_folder_prefs_user_id"), ["user_id"], unique=False)

    op.create_table(
        "glacier_messages",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("folder_id", sa.Uuid(), nullable=False),
        sa.Column("imap_uid", sa.BigInteger(), nullable=True),
        sa.Column("thread_id", sa.Uuid(), nullable=False),
        sa.Column("msg_key", sa.LargeBinary(), nullable=False),
        sa.Column("message_id", sa.LargeBinary(), nullable=True),
        sa.Column("message_id_hash", sa.LargeBinary(), nullable=True),
        sa.Column("in_reply_to", sa.LargeBinary(), nullable=True),
        sa.Column("references", sa.LargeBinary(), nullable=True),
        sa.Column("envelope", sa.LargeBinary(), nullable=False),
        sa.Column("body_text", sa.LargeBinary(), nullable=True),
        sa.Column("body_html", sa.LargeBinary(), nullable=True),
        sa.Column("raw_headers", sa.LargeBinary(), nullable=True),
        sa.Column("raw_source", sa.LargeBinary(), nullable=True),
        sa.Column("raw_source_digest", sa.LargeBinary(), nullable=True),
        sa.Column("keywords", sa.LargeBinary(), nullable=True),
        sa.Column("keywords_hashes", sa.ARRAY(sa.LargeBinary()), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "arrived_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("size_bytes", sa.Integer(), nullable=True),
        sa.Column("is_truncated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("is_seen", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("is_flagged", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("is_answered", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("is_draft", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("is_deleted", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("modseq", sa.BigInteger(), nullable=True),
        sa.Column("expunged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attachment_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("origin_message_id", sa.Uuid(), nullable=True),
        sa.Column("origin_folder_id", sa.Uuid(), nullable=True),
        sa.Column("origin_imap_name", sa.LargeBinary(), nullable=True),
        sa.Column("origin_imap_uid", sa.BigInteger(), nullable=True),
        sa.Column("state", sa.Text(), server_default="copied", nullable=False),
        sa.Column("visible_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("glaciered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expunge_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("restore_outbox_id", sa.Uuid(), nullable=True),
        sa.Column("restore_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("restored_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.LargeBinary(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "state IN ('copied', 'verified', 'removing', 'glaciered', 'restoring', "
            "'expunge_failed', 'restore_failed', 'restored', 'expunged')",
            name="ck_glacier_messages_state",
        ),
        sa.UniqueConstraint("account_id", "msg_key", name="uq_glacier_messages_account_msg_key"),
    )
    with op.batch_alter_table("glacier_messages", schema=None) as batch_op:
        batch_op.create_index(
            "idx_glacier_messages_account_received",
            ["account_id", "received_at"],
            unique=False,
            postgresql_where=sa.text("visible_at IS NOT NULL"),
        )
        batch_op.create_index(
            "idx_glacier_messages_account_thread",
            ["account_id", "thread_id"],
            unique=False,
            postgresql_where=sa.text("visible_at IS NOT NULL"),
        )
        batch_op.create_index(
            "idx_glacier_messages_folder_received",
            ["folder_id", sa.literal_column("received_at DESC")],
            unique=False,
            postgresql_where=sa.text("visible_at IS NOT NULL"),
        )
        batch_op.create_index(
            "idx_glacier_messages_message_id",
            ["account_id", "message_id_hash"],
            unique=False,
            postgresql_where=sa.text("message_id_hash IS NOT NULL"),
        )
        batch_op.create_index(
            "idx_glacier_messages_state",
            ["state"],
            unique=False,
            postgresql_where=sa.text("state <> 'glaciered'"),
        )
        batch_op.create_index(batch_op.f("ix_glacier_messages_user_id"), ["user_id"], unique=False)

    # The search files' writer hears that archived mail came, went, moved or was
    # read (search/writer.py). It names the account and nothing else.
    op.execute("""
        CREATE FUNCTION announce_archive_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('mail_verdict_archive', coalesce(NEW.account_id, OLD.account_id)::text);
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER announce_archive_change
        AFTER INSERT OR DELETE OR UPDATE OF visible_at, folder_id, is_seen ON glacier_messages
        FOR EACH ROW EXECUTE FUNCTION announce_archive_change()
    """)
    op.create_table(
        "image_exceptions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column(
            "exception_type",
            sa.Enum("sender", "domain", name="imageexceptiontype", native_enum=False),
            nullable=False,
        ),
        sa.Column("value", sa.LargeBinary(), nullable=False),
        sa.Column("value_hash", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "account_id", "exception_type", "value_hash", name="uq_image_exception"
        ),
    )
    with op.batch_alter_table("image_exceptions", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_image_exceptions_account_id"), ["account_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_image_exceptions_user_id"), ["user_id"], unique=False)

    op.create_table(
        "invitation_set_aside",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("item", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "item"),
    )
    op.create_table(
        "journal_cursors",
        sa.Column("consumer", sa.Text(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("xid", sa.BigInteger(), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("tag", sa.Integer(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("consumer", "account_id"),
    )
    with op.batch_alter_table("journal_cursors", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_journal_cursors_user_id"), ["user_id"], unique=False)

    op.create_table(
        "llm_usage",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=False),
        sa.Column("cache_write_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("llm_usage", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_llm_usage_created_at"), ["created_at"], unique=False)
        batch_op.create_index(batch_op.f("ix_llm_usage_user_id"), ["user_id"], unique=False)

    op.create_table(
        "mail_tags",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("mail_id", sa.Uuid(), nullable=False),
        sa.Column("tag_name", sa.LargeBinary(), nullable=False),
        sa.Column("tag_hash", sa.LargeBinary(), nullable=False),
        sa.Column(
            "source",
            sa.Enum(
                "enrichment", "rule", "user", "spam", "imap", name="tagsource", native_enum=False
            ),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("mail_id", "tag_hash", name="uq_mail_tag"),
    )
    with op.batch_alter_table("mail_tags", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_mail_tags_mail_id"), ["mail_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_mail_tags_user_id"), ["user_id"], unique=False)

    op.create_table(
        "message_action_submissions",
        sa.Column("idempotency_key", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("fingerprint", sa.LargeBinary(), nullable=False),
        sa.Column("response", sa.LargeBinary(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claim_token", sa.Uuid(), nullable=False),
        sa.Column(
            "heartbeat_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("idempotency_key"),
    )
    with op.batch_alter_table("message_action_submissions", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_message_action_submissions_user_id"), ["user_id"], unique=False
        )

    op.create_table(
        "message_embeddings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("msg_key", sa.LargeBinary(), nullable=False),
        sa.Column("message_id", sa.Uuid(), nullable=True),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("content_level", sa.Text(), server_default="full", nullable=False),
        sa.Column("source_hash", sa.LargeBinary(), nullable=True),
        sa.Column("embedding", sa.LargeBinary(), nullable=True),
        sa.Column("dimensions", sa.Integer(), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retry_rounds", sa.Integer(), server_default="0", nullable=False),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("priority", sa.Integer(), server_default="100", nullable=False),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("claimed_by", sa.Text(), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.LargeBinary(), nullable=True),
        sa.Column("error_class", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "error_class IS NULL OR error_class ~ '^[a-z0-9_]{1,40}$'",
            name="ck_message_embeddings_error_class",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'claimed', 'done', 'failed', 'skipped')",
            name="ck_message_embeddings_status",
        ),
        sa.CheckConstraint("content_level IN ('full', 'envelope')", name="ck_message_embeddings_content_level"),
        sa.CheckConstraint("status <> 'done' OR embedding IS NOT NULL", name="ck_message_embeddings_done_has_vector"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "account_id", "msg_key", "model", name="uq_message_embeddings_account_msgkey_model"
        ),
    )
    with op.batch_alter_table("message_embeddings", schema=None) as batch_op:
        batch_op.create_index(
            "ix_message_embeddings_claim",
            ["user_id", "priority", "next_attempt_at"],
            unique=False,
            postgresql_where=sa.text("status = 'pending'"),
        )
        batch_op.create_index(
            "ix_message_embeddings_lease",
            ["lease_expires_at"],
            unique=False,
            postgresql_where=sa.text("status = 'claimed'"),
        )
        batch_op.create_index(
            batch_op.f("ix_message_embeddings_message_id"), ["message_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_message_embeddings_user_id"), ["user_id"], unique=False
        )

    op.create_table(
        "order_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=True),
        sa.Column("msg_key", sa.LargeBinary(), nullable=True),
        sa.Column("message_id", sa.Uuid(), nullable=True),
        sa.Column("order_id", sa.Uuid(), nullable=True),
        sa.Column("file_id", sa.Uuid(), nullable=True),
        sa.Column("origin", sa.Text(), nullable=False),
        sa.Column("filter_reason", sa.LargeBinary(), nullable=True),
        sa.Column("outcome", sa.Text(), nullable=True),
        sa.Column("decision", sa.LargeBinary(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("priority", sa.Integer(), server_default="100", nullable=False),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("claimed_by", sa.Text(), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.LargeBinary(), nullable=True),
        sa.Column("error_class", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "error_class IS NULL OR error_class ~ '^[a-z0-9_]{1,40}$'",
            name="ck_order_jobs_error_class",
        ),
        sa.CheckConstraint(
            "kind <> 'file' OR file_id IS NOT NULL", name="ck_order_jobs_file_fields"
        ),
        sa.CheckConstraint(
            "kind <> 'mail' OR (account_id IS NOT NULL AND msg_key IS NOT NULL)",
            name="ck_order_jobs_mail_fields",
        ),
        sa.CheckConstraint(
            "kind <> 'write' OR order_id IS NOT NULL", name="ck_order_jobs_write_fields"
        ),
        sa.CheckConstraint("kind IN ('mail', 'write', 'file')", name="ck_order_jobs_kind"),
        sa.CheckConstraint(
            "origin IN ('live', 'thread', 'catchup', 'manual', 'upload')",
            name="ck_order_jobs_origin",
        ),
        sa.CheckConstraint(
            "outcome IS NULL OR outcome IN ('attached', 'created', 'none', 'skipped', 'detached', 'written')",
            name="ck_order_jobs_outcome",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'claimed', 'done', 'skipped', 'failed')",
            name="ck_order_jobs_status",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("order_jobs", schema=None) as batch_op:
        batch_op.create_index(
            "ix_order_jobs_claim",
            ["user_id", "priority", "next_attempt_at"],
            unique=False,
            postgresql_where=sa.text("status = 'pending'"),
        )
        batch_op.create_index(batch_op.f("ix_order_jobs_user_id"), ["user_id"], unique=False)
        batch_op.create_index(
            "uq_order_jobs_file",
            ["file_id"],
            unique=True,
            postgresql_where=sa.text("kind = 'file'"),
        )
        batch_op.create_index(
            "uq_order_jobs_mail",
            ["account_id", "msg_key"],
            unique=True,
            postgresql_where=sa.text("kind = 'mail'"),
        )
        batch_op.create_index(
            "uq_order_jobs_write",
            ["order_id"],
            unique=True,
            postgresql_where=sa.text("kind = 'write' AND status = 'pending'"),
        )

    op.create_table(
        "orders",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("headline", sa.LargeBinary(), nullable=False),
        sa.Column("summary", sa.LargeBinary(), nullable=True),
        sa.Column("is_open", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("icon", sa.Text(), server_default="receipt", nullable=False),
        sa.Column("text_stale", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("is_favorite", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("is_sealed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("open_set_by", sa.Text(), server_default="ai", nullable=False),
        sa.Column("expected_until", sa.Date(), nullable=True),
        sa.Column("written_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("kind", sa.Text(), server_default="order", nullable=False),
        sa.Column("kind_set_by", sa.Text(), server_default="ai", nullable=False),
        sa.Column("event_start", sa.Date(), nullable=True),
        sa.Column("event_end", sa.Date(), nullable=True),
        sa.Column("mail_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("file_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("first_mail_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_mail_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("first_activity_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("kind IN ('ticket', 'order', 'other')", name="ck_orders_kind"),
        sa.CheckConstraint("kind_set_by IN ('ai', 'user')", name="ck_orders_kind_set_by"),
        sa.CheckConstraint("open_set_by IN ('ai', 'user', 'auto')", name="ck_orders_open_set_by"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("orders", schema=None) as batch_op:
        batch_op.create_index(
            "ix_orders_list",
            ["user_id", sa.literal_column("last_activity_at DESC"), sa.literal_column("id DESC")],
            unique=False,
            postgresql_where=sa.text("written_at IS NOT NULL"),
        )
        batch_op.create_index(batch_op.f("ix_orders_user_id"), ["user_id"], unique=False)

    op.create_table(
        "outbox_submissions",
        sa.Column("idempotency_key", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("target_id", sa.Uuid(), nullable=False),
        sa.Column("fingerprint", sa.LargeBinary(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("idempotency_key"),
    )
    with op.batch_alter_table("outbox_submissions", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_outbox_submissions_user_id"), ["user_id"], unique=False
        )

    op.create_table(
        "pending_sends",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("draft", sa.LargeBinary(), nullable=False),
        sa.Column("replaces_message_id", sa.Uuid(), nullable=True),
        sa.Column("send_after", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("pending_sends", schema=None) as batch_op:
        batch_op.create_index(
            "idx_pending_sends_due",
            ["send_after"],
            unique=False,
            postgresql_where=sa.text("cancelled_at IS NULL"),
        )
        batch_op.create_index(batch_op.f("ix_pending_sends_user_id"), ["user_id"], unique=False)

    op.create_table(
        "person_keys",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("key_id", sa.LargeBinary(), nullable=True),
        sa.Column("wrap_id", sa.Text(), nullable=False),
        sa.Column("wrapped", sa.LargeBinary(), nullable=False),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(purpose = 'seal') = (key_id IS NOT NULL AND octet_length(key_id) = 8)",
            name="ck_person_keys_key_id",
        ),
        sa.CheckConstraint("purpose = 'seal' OR retired_at IS NULL", name="ck_person_keys_retired"),
        sa.CheckConstraint("purpose IN ('seal', 'lookup')", name="ck_person_keys_purpose"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("wrap_id"),
    )
    with op.batch_alter_table("person_keys", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_person_keys_user_id"), ["user_id"], unique=False)
        batch_op.create_index(
            "uq_person_keys_current",
            ["user_id", "purpose"],
            unique=True,
            postgresql_where=sa.text("retired_at IS NULL"),
        )
        batch_op.create_index(
            "uq_person_keys_key_id",
            ["key_id"],
            unique=True,
            postgresql_where=sa.text("key_id IS NOT NULL"),
        )

    op.create_table(
        "pipeline_folder_state",
        sa.Column("folder_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("backfill_completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("folder_id"),
    )
    with op.batch_alter_table("pipeline_folder_state", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_pipeline_folder_state_account_id"), ["account_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_pipeline_folder_state_user_id"), ["user_id"], unique=False
        )

    op.create_table(
        "pipeline_revisions",
        sa.Column("revision", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("document", sa.LargeBinary(), nullable=False),
        sa.Column("note", sa.LargeBinary(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("revision"),
    )
    with op.batch_alter_table("pipeline_revisions", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_pipeline_revisions_user_id"), ["user_id"], unique=False
        )
        batch_op.create_index(
            "ix_pipeline_revisions_user_revision", ["user_id", "revision"], unique=False
        )

    op.create_table(
        "pipeline_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("msg_key", sa.LargeBinary(), nullable=False),
        sa.Column("message_id", sa.Uuid(), nullable=True),
        sa.Column("folder_id", sa.Uuid(), nullable=True),
        sa.Column("sweep_id", sa.Uuid(), nullable=True),
        sa.Column("dedup_key", sa.Text(), nullable=False),
        sa.Column("from_addr", sa.LargeBinary(), nullable=True),
        sa.Column("origin", sa.Text(), nullable=False),
        sa.Column("apply", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("skip_reason", sa.Text(), nullable=True),
        sa.Column("pipeline_rev", sa.Integer(), nullable=True),
        sa.Column("halted_at_stage", sa.LargeBinary(), nullable=True),
        sa.Column("failed_stage", sa.LargeBinary(), nullable=True),
        sa.Column("trace", sa.LargeBinary(), nullable=True),
        sa.Column("model_calls", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "awaits_agreement", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("priority", sa.Integer(), server_default="100", nullable=False),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("claimed_by", sa.Text(), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.LargeBinary(), nullable=True),
        sa.Column("error_class", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "error_class IS NULL OR error_class ~ '^[a-z0-9_]{1,40}$'",
            name="ck_pipeline_runs_error_class",
        ),
        sa.CheckConstraint(
            "skip_reason IS NULL OR skip_reason ~ '^[a-z0-9_]{1,40}$'",
            name="ck_pipeline_runs_skip_reason",
        ),
        sa.CheckConstraint("origin IN ('live', 'historical')", name="ck_pipeline_run_origin"),
        sa.CheckConstraint(
            "status IN ('pending', 'waiting', 'claimed', 'done', 'skipped', 'failed', "
            "'cancelled')",
            name="ck_pipeline_run_status",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("pipeline_runs", schema=None) as batch_op:
        batch_op.create_index(
            "idx_pipeline_run_claim",
            ["user_id", "priority", "next_attempt_at"],
            unique=False,
            postgresql_where=sa.text("status = 'pending'"),
        )
        batch_op.create_index(
            "idx_pipeline_run_failed",
            ["account_id", "finished_at"],
            unique=False,
            postgresql_where=sa.text("status = 'failed'"),
        )
        batch_op.create_index(
            "idx_pipeline_run_lease",
            ["lease_expires_at"],
            unique=False,
            postgresql_where=sa.text("status = 'claimed'"),
        )
        batch_op.create_index(
            batch_op.f("ix_pipeline_runs_sweep_id"),
            ["sweep_id"],
            unique=False,
            postgresql_where=sa.text("sweep_id IS NOT NULL"),
        )
        batch_op.create_index(batch_op.f("ix_pipeline_runs_user_id"), ["user_id"], unique=False)
        batch_op.create_index(
            "uq_pipeline_run", ["account_id", "msg_key", "dedup_key"], unique=True
        )

    op.create_table(
        "retention_entries",
        sa.Column("message_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column(
            "entered_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("message_id"),
    )
    with op.batch_alter_table("retention_entries", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_retention_entries_account_id"), ["account_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_retention_entries_user_id"), ["user_id"], unique=False)

    op.create_table(
        "secrets",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.LargeBinary(), nullable=False),
        sa.Column("name_hash", sa.LargeBinary(), nullable=False),
        sa.Column("value", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "name_hash", name="uq_secrets_user_name"),
    )
    with op.batch_alter_table("secrets", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_secrets_user_id"), ["user_id"], unique=False)

    op.create_table(
        "sign_ins",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("handle", sa.Text(), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("name", sa.LargeBinary(), nullable=True),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("kind IN ('phone', 'browser', 'machine')", name="ck_sign_ins_kind"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("kind", "handle", name="uq_sign_ins_kind_handle"),
    )
    with op.batch_alter_table("sign_ins", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_sign_ins_user_id"), ["user_id"], unique=False)

    op.create_table(
        "unified_views",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.LargeBinary(), nullable=False),
        sa.Column("name_hash", sa.LargeBinary(), nullable=False),
        sa.Column("emoji", sa.LargeBinary(), nullable=True),
        sa.Column("position", sa.Integer(), server_default="0", nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "name_hash", name="uq_unified_views_user_name"),
    )
    with op.batch_alter_table("unified_views", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_unified_views_user_id"), ["user_id"], unique=False)

    op.create_table(
        "unlock_history",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("opener_id", sa.Uuid(), nullable=True),
        sa.Column("opener_kind", sa.Text(), nullable=False),
        sa.Column("cause", sa.Text(), nullable=False),
        sa.Column("locked_since", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "cause IN ('cold_start', 'enrolment', 'drill')", name="ck_unlock_history_cause"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("unlock_history", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_unlock_history_user_id"), ["user_id"], unique=False)

    op.create_table(
        "user_identities",
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("label", sa.LargeBinary(), nullable=True),
        sa.Column("access", sa.Text(), server_default="full", nullable=False),
        sa.Column("scopes", sa.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("calendar_write_ids", sa.ARRAY(sa.Uuid()), nullable=True),
        sa.Column("addressbook_write_ids", sa.ARRAY(sa.Uuid()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "access = 'scoped' OR (scopes = '{}' AND calendar_write_ids IS NULL AND addressbook_write_ids IS NULL)",
            name="ck_user_identities_full_has_no_grant",
        ),
        sa.CheckConstraint("access IN ('full', 'scoped')", name="ck_user_identities_access"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("subject"),
    )
    with op.batch_alter_table("user_identities", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_user_identities_user_id"), ["user_id"], unique=False)

    op.create_table(
        "user_settings",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("category", sa.String(length=100), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "category"),
    )
    op.create_table(
        "verdicts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("mail_id", sa.Uuid(), nullable=False),
        sa.Column("msg_key", sa.LargeBinary(), nullable=False),
        sa.Column("from_addr", sa.LargeBinary(), nullable=True),
        sa.Column("is_spam", sa.Boolean(), nullable=False),
        sa.Column("model_used", sa.String(length=255), nullable=True),
        sa.Column("reasoning", sa.LargeBinary(), nullable=True),
        sa.Column(
            "source",
            sa.Enum("ai", "rule", "user_feedback", name="verdictsource", native_enum=False),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("verdicts", schema=None) as batch_op:
        batch_op.create_index("idx_verdict_msg_key", ["account_id", "msg_key"], unique=False)
        batch_op.create_index(batch_op.f("ix_verdicts_mail_id"), ["mail_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_verdicts_user_id"), ["user_id"], unique=False)
        batch_op.create_index(
            "uq_verdict_ai_account_msg_key",
            ["account_id", "msg_key"],
            unique=True,
            postgresql_where=sa.text("source = 'ai'"),
        )

    op.create_table(
        "webhook_deliveries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.LargeBinary(), nullable=False),
        sa.Column("name_hash", sa.LargeBinary(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("msg_key", sa.LargeBinary(), nullable=False),
        sa.Column("message_id", sa.Uuid(), nullable=True),
        sa.Column("origin", sa.Text(), nullable=False),
        sa.Column("config", sa.LargeBinary(), nullable=False),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("generation", sa.Integer(), server_default="0", nullable=False),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("priority", sa.Integer(), server_default="100", nullable=False),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("claimed_by", sa.Text(), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.LargeBinary(), nullable=True),
        sa.Column("error_class", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "error_class IS NULL OR error_class ~ '^[a-z0-9_]{1,40}$'",
            name="ck_webhook_deliveries_error_class",
        ),
        sa.CheckConstraint("origin IN ('live', 'backfill')", name="ck_webhook_deliveries_origin"),
        sa.CheckConstraint(
            "status IN ('pending', 'claimed', 'done', 'skipped', 'failed')",
            name="ck_webhook_deliveries_status",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("webhook_deliveries", schema=None) as batch_op:
        batch_op.create_index(
            "ix_webhook_deliveries_claim",
            ["user_id", "priority", "next_attempt_at"],
            unique=False,
            postgresql_where=sa.text("status = 'pending'"),
        )
        batch_op.create_index(
            batch_op.f("ix_webhook_deliveries_user_id"), ["user_id"], unique=False
        )
        batch_op.create_index(
            "uq_webhook_deliveries_mail", ["name_hash", "account_id", "msg_key"], unique=True
        )

    op.create_table(
        "assistant_attachments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("chat_id", sa.Uuid(), nullable=False),
        sa.Column("filename", sa.LargeBinary(), nullable=False),
        sa.Column("content_type", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["chat_id"], ["assistant_chats.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.CheckConstraint(
            "content_type = '' OR "
            "content_type ~ '^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$'",
            name="ck_assistant_attachments_content_type",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("assistant_attachments", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_assistant_attachments_chat_id"), ["chat_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_assistant_attachments_user_id"), ["user_id"], unique=False
        )

    op.create_table(
        "assistant_items",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("chat_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("state", sa.Text(), nullable=True),
        sa.Column("fallback_text", sa.LargeBinary(), nullable=True),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.Column("internal", sa.LargeBinary(), nullable=False),
        sa.Column("refs", sa.ARRAY(sa.LargeBinary()), nullable=False),
        sa.Column("client_id", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "client_id ~ '^[A-Za-z0-9_-]{1,64}$'", name="ck_assistant_items_client_id"
        ),
        sa.ForeignKeyConstraint(["chat_id"], ["assistant_chats.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("chat_id", "client_id", name="uq_assistant_items_chat_client_id"),
        sa.UniqueConstraint("chat_id", "seq", name="uq_assistant_items_chat_seq"),
    )
    with op.batch_alter_table("assistant_items", schema=None) as batch_op:
        batch_op.create_index(
            "ix_assistant_items_chat_version", ["chat_id", "version"], unique=False
        )
        batch_op.create_index(
            "ix_assistant_items_refs", ["refs"], unique=False, postgresql_using="gin"
        )
        batch_op.create_index(
            "ix_assistant_items_open_expiry",
            ["expires_at"],
            unique=False,
            postgresql_where=sa.text("state = 'open' AND expires_at IS NOT NULL"),
        )
        batch_op.create_index(batch_op.f("ix_assistant_items_user_id"), ["user_id"], unique=False)

    op.create_table(
        "assistant_model_messages",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("chat_id", sa.Uuid(), nullable=False),
        sa.Column("epoch", sa.Integer(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["chat_id"], ["assistant_chats.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "chat_id", "epoch", "seq", name="uq_assistant_model_messages_chat_epoch_seq"
        ),
    )
    with op.batch_alter_table("assistant_model_messages", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_assistant_model_messages_user_id"), ["user_id"], unique=False
        )

    op.create_table(
        "assistant_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("chat_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), server_default="message", nullable=False),
        sa.Column("status", sa.Text(), server_default="queued", nullable=False),
        sa.Column("steps", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("step_budget", sa.Integer(), nullable=False),
        sa.Column("stop_requested", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("exempt", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("timezone", sa.LargeBinary(), nullable=True),
        sa.Column("pending", sa.LargeBinary(), nullable=False),
        sa.Column("error", sa.LargeBinary(), nullable=True),
        sa.Column("error_class", sa.Text(), nullable=True),
        sa.Column("claimed_by", sa.Text(), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "error_class IS NULL OR error_class ~ '^[a-z0-9_]{1,40}$'",
            name="ck_assistant_runs_error_class",
        ),
        sa.CheckConstraint("kind IN ('message', 'compact')", name="ck_assistant_runs_kind"),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'waiting', 'done', 'stopped', 'failed')",
            name="ck_assistant_runs_status",
        ),
        sa.ForeignKeyConstraint(["chat_id"], ["assistant_chats.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("assistant_runs", schema=None) as batch_op:
        batch_op.create_index(
            "ix_assistant_runs_status_lease", ["status", "lease_until"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_assistant_runs_user_id"), ["user_id"], unique=False)
        batch_op.create_index(
            "uq_assistant_runs_active_chat",
            ["chat_id"],
            unique=True,
            postgresql_where=sa.text("status IN ('queued', 'running', 'waiting')"),
        )

    op.create_table(
        "assistant_secrets",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("chat_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.LargeBinary(), nullable=False),
        sa.Column("name_hash", sa.LargeBinary(), nullable=False),
        sa.Column("value", sa.LargeBinary(), nullable=True),
        sa.Column("state", sa.Text(), server_default="set", nullable=False),
        sa.Column("used_for", sa.LargeBinary(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "state IN ('set', 'used', 'expired', 'removed', 'refused')",
            name="ck_assistant_secrets_state",
        ),
        sa.ForeignKeyConstraint(["chat_id"], ["assistant_chats.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("chat_id", "name_hash", name="uq_assistant_secrets_chat_name"),
    )
    with op.batch_alter_table("assistant_secrets", schema=None) as batch_op:
        batch_op.create_index(
            "ix_assistant_secrets_expiry",
            ["expires_at"],
            unique=False,
            postgresql_where=sa.text("value IS NOT NULL"),
        )
        batch_op.create_index(batch_op.f("ix_assistant_secrets_user_id"), ["user_id"], unique=False)

    op.create_table(
        "glacier_attachments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("glacier_message_id", sa.Uuid(), nullable=False),
        sa.Column("source_attachment_id", sa.Uuid(), nullable=True),
        sa.Column("filename", sa.LargeBinary(), nullable=True),
        sa.Column("content_type", sa.Text(), nullable=True),
        sa.Column("content_id", sa.LargeBinary(), nullable=True),
        sa.Column("is_inline", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=True),
        sa.Column("data", sa.LargeBinary(), nullable=True),
        sa.Column("data_digest", sa.LargeBinary(), nullable=True),
        sa.ForeignKeyConstraint(
            ["glacier_message_id"], ["glacier_messages.id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "content_type = '' OR "
            "content_type ~ '^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$'",
            name="ck_glacier_attachments_content_type",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("glacier_attachments", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_glacier_attachments_glacier_message_id"),
            ["glacier_message_id"],
            unique=False,
        )

    op.create_table(
        "device_approvals",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("sign_in_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("label", sa.LargeBinary(), nullable=True),
        sa.Column("is_visit", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("digits", sa.Text(), nullable=False),
        sa.Column("copy", sa.Text(), nullable=False),
        sa.Column("secret", sa.LargeBinary(), nullable=False),
        sa.Column("is_classic", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("state", sa.Text(), server_default="waiting", nullable=False),
        sa.Column("wrong_digits", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("digits ~ '^[0-9]{2}$'", name="ck_device_approvals_digits"),
        sa.CheckConstraint("kind IN ('phone', 'browser')", name="ck_device_approvals_kind"),
        sa.CheckConstraint(
            "state IN ('waiting', 'approved', 'refused')", name="ck_device_approvals_state"
        ),
        sa.ForeignKeyConstraint(["sign_in_id"], ["sign_ins.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("device_approvals", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_device_approvals_user_id"), ["user_id"], unique=False)

    op.create_table(
        "provider_agreements",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("address", sa.Text(), nullable=False),
        sa.Column("answer", sa.LargeBinary(), nullable=False),
        sa.Column(
            "answered_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "address"),
    )
    op.create_table(
        "openers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("label", sa.LargeBinary(), nullable=True),
        sa.Column("public", sa.LargeBinary(), nullable=False),
        sa.Column("sealed", sa.LargeBinary(), nullable=False),
        sa.Column("tag", sa.LargeBinary(), nullable=False),
        sa.Column("sign_in_id", sa.Uuid(), nullable=True),
        sa.Column("held_secret", sa.LargeBinary(), nullable=True),
        sa.Column("proven_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(kind = 'custody') = (held_secret IS NOT NULL)", name="ck_openers_held_secret"
        ),
        sa.CheckConstraint(
            "kind IN ('phone', 'browser', 'mail_key', 'agent', 'custody')", name="ck_openers_kind"
        ),
        sa.ForeignKeyConstraint(["sign_in_id"], ["sign_ins.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("openers", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_openers_user_id"), ["user_id"], unique=False)

    op.create_table(
        "order_files",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=True),
        sa.Column("filename", sa.LargeBinary(), nullable=False),
        sa.Column("content_type", sa.Text(), server_default="", nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("content_digest", sa.LargeBinary(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("last_error", sa.LargeBinary(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'attached', 'failed')", name="ck_order_files_status"
        ),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.CheckConstraint(
            "content_type = '' OR "
            "content_type ~ '^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$'",
            name="ck_order_files_content_type",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("order_files", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_order_files_order_id"), ["order_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_order_files_user_id"), ["user_id"], unique=False)

    op.create_table(
        "order_mails",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("msg_key", sa.LargeBinary(), nullable=False),
        sa.Column("message_id", sa.Uuid(), nullable=True),
        sa.Column("thread_id", sa.Uuid(), nullable=True),
        sa.Column("snapshot", sa.LargeBinary(), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attached_by", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "attached_by IN ('ai', 'thread', 'user')", name="ck_order_mails_attached_by"
        ),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("account_id", "msg_key", name="uq_order_mails_account_msg_key"),
    )
    with op.batch_alter_table("order_mails", schema=None) as batch_op:
        batch_op.create_index(
            "idx_order_mails_account_thread", ["account_id", "thread_id"], unique=False
        )
        batch_op.create_index(
            "idx_order_mails_order_received", ["order_id", "received_at"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_order_mails_user_id"), ["user_id"], unique=False)

    op.create_table(
        "pending_send_attachments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("pending_send_id", sa.Uuid(), nullable=False),
        sa.Column("meta", sa.LargeBinary(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(["pending_send_id"], ["pending_sends.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("pending_send_attachments", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_pending_send_attachments_pending_send_id"),
            ["pending_send_id"],
            unique=False,
        )

    op.create_table(
        "push_subscriptions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("sign_in_id", sa.Uuid(), nullable=True),
        sa.Column("opener_id", sa.Uuid(), nullable=True),
        sa.Column("transport", sa.Text(), server_default="webpush", nullable=False),
        sa.Column("endpoint", sa.LargeBinary(), nullable=True),
        sa.Column("endpoint_hash", sa.LargeBinary(), nullable=True),
        sa.Column("p256dh", sa.LargeBinary(), nullable=True),
        sa.Column("auth", sa.LargeBinary(), nullable=True),
        sa.Column("installation_id", sa.Uuid(), nullable=True),
        sa.Column("relay_url", sa.Text(), nullable=True),
        sa.Column("encrypted_relay_ticket", sa.LargeBinary(), nullable=True),
        sa.Column("content_key", sa.LargeBinary(), nullable=True),
        sa.Column(
            "muted_channels", sa.ARRAY(sa.Text()), server_default=sa.text("'{}'"), nullable=False
        ),
        sa.Column("label", sa.LargeBinary(), nullable=True),
        sa.Column("alert_folder_ids", sa.ARRAY(sa.Uuid()), nullable=True),
        sa.Column(
            "reminders_enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column(
            "invitations_enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("time_zone", sa.LargeBinary(), nullable=True),
        sa.Column("time_zone_changed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("read_sync", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "transport <> 'native' OR (installation_id IS NOT NULL AND relay_url IS NOT NULL AND encrypted_relay_ticket IS NOT NULL AND content_key IS NOT NULL)",
            name="ck_push_subscriptions_native_fields",
        ),
        sa.CheckConstraint(
            "transport <> 'webpush' OR (endpoint IS NOT NULL AND endpoint_hash IS NOT NULL AND p256dh IS NOT NULL AND auth IS NOT NULL)",
            name="ck_push_subscriptions_webpush_fields",
        ),
        sa.CheckConstraint(
            "transport IN ('webpush', 'native')", name="ck_push_subscriptions_transport"
        ),
        sa.ForeignKeyConstraint(["opener_id"], ["openers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["sign_in_id"], ["sign_ins.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("endpoint_hash"),
    )
    with op.batch_alter_table("push_subscriptions", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_push_subscriptions_opener_id"), ["opener_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_push_subscriptions_sign_in_id"), ["sign_in_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_push_subscriptions_user_id"), ["user_id"], unique=False
        )
        batch_op.create_index(
            "uq_push_subscriptions_installation_id",
            ["installation_id"],
            unique=True,
            postgresql_where=sa.text("installation_id IS NOT NULL"),
        )

    op.create_table(
        "unified_view_folders",
        sa.Column("view_id", sa.Uuid(), nullable=False),
        sa.Column("folder_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["view_id"], ["unified_views.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("view_id", "folder_id"),
    )
    with op.batch_alter_table("unified_view_folders", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_unified_view_folders_folder_id"), ["folder_id"], unique=False
        )

    op.create_table(
        "device_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("opener_id", sa.Uuid(), nullable=True),
        sa.Column("access_subject", sa.Text(), nullable=True),
        sa.Column("token_hash", sa.LargeBinary(), nullable=False),
        sa.Column("tag", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["opener_id"], ["openers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
    )
    with op.batch_alter_table("device_sessions", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_device_sessions_opener_id"), ["opener_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_device_sessions_user_id"), ["user_id"], unique=False)

    op.create_table(
        "order_documents",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=True),
        sa.Column("msg_key", sa.LargeBinary(), nullable=True),
        sa.Column("attachment_id", sa.Uuid(), nullable=True),
        sa.Column("file_id", sa.Uuid(), nullable=True),
        sa.Column("filename", sa.LargeBinary(), nullable=False),
        sa.Column("content_type", sa.Text(), server_default="", nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=True),
        sa.Column("content_digest", sa.LargeBinary(), nullable=True),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column("method", sa.Text(), nullable=False),
        sa.Column("text", sa.LargeBinary(), nullable=True),
        sa.Column("text_chars_total", sa.Integer(), server_default="0", nullable=False),
        sa.Column("barcodes", sa.LargeBinary(), nullable=True),
        sa.Column("extractor_version", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "extracted_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "method IN ('text_layer', 'ocr', 'pkpass', 'ics', 'xml', 'html', 'image', 'none', 'failed')",
            name="ck_order_documents_method",
        ),
        sa.CheckConstraint("source IN ('mail', 'file')", name="ck_order_documents_source"),
        sa.ForeignKeyConstraint(["file_id"], ["order_files.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.CheckConstraint(
            "content_type = '' OR "
            "content_type ~ '^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$'",
            name="ck_order_documents_content_type",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("order_documents", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_order_documents_order_id"), ["order_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_order_documents_user_id"), ["user_id"], unique=False)
        batch_op.create_index(
            "uq_order_documents_file",
            ["file_id"],
            unique=True,
            postgresql_where=sa.text("source = 'file'"),
        )
        batch_op.create_index(
            "uq_order_documents_mail",
            ["account_id", "msg_key", "attachment_id"],
            unique=True,
            postgresql_where=sa.text("source = 'mail'"),
        )

    op.create_table(
        "order_facts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("value_hash", sa.LargeBinary(), nullable=True),
        sa.Column("document_id", sa.Uuid(), nullable=True),
        sa.Column("barcode_index", sa.Integer(), nullable=True),
        sa.Column("date_value", sa.Date(), nullable=True),
        sa.Column("position", sa.Integer(), server_default="0", nullable=False),
        sa.Column("source", sa.Text(), server_default="ai", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('order_number', 'booking_code', 'ticket_number', 'invoice_number', 'tracking_number', 'date', 'time', 'amount', 'place', 'seat', 'person', 'code', 'link', 'other')",
            name="ck_order_facts_kind",
        ),
        sa.CheckConstraint("source IN ('ai', 'code', 'user')", name="ck_order_facts_source"),
        sa.ForeignKeyConstraint(["document_id"], ["order_documents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("order_facts", schema=None) as batch_op:
        batch_op.create_index(
            "idx_order_facts_order_position", ["order_id", "position"], unique=False
        )
        batch_op.create_index("idx_order_facts_value", ["user_id", "value_hash"], unique=False)
        batch_op.create_index(batch_op.f("ix_order_facts_user_id"), ["user_id"], unique=False)
        batch_op.create_index(
            "uq_order_facts_order_code",
            ["order_id", "document_id", "barcode_index"],
            unique=True,
            postgresql_where=sa.text("document_id IS NOT NULL"),
        )
        batch_op.create_index(
            "uq_order_facts_order_value",
            ["order_id", "value_hash"],
            unique=True,
            postgresql_where=sa.text("value_hash IS NOT NULL"),
        )


def downgrade() -> None:
    """Drop the tables."""
    with op.batch_alter_table("order_facts", schema=None) as batch_op:
        batch_op.drop_index(
            "uq_order_facts_order_value", postgresql_where=sa.text("value_hash IS NOT NULL")
        )
        batch_op.drop_index(
            "uq_order_facts_order_code", postgresql_where=sa.text("document_id IS NOT NULL")
        )
        batch_op.drop_index(batch_op.f("ix_order_facts_user_id"))
        batch_op.drop_index("idx_order_facts_value")
        batch_op.drop_index("idx_order_facts_order_position")

    op.drop_table("order_facts")
    with op.batch_alter_table("order_documents", schema=None) as batch_op:
        batch_op.drop_index("uq_order_documents_mail", postgresql_where=sa.text("source = 'mail'"))
        batch_op.drop_index("uq_order_documents_file", postgresql_where=sa.text("source = 'file'"))
        batch_op.drop_index(batch_op.f("ix_order_documents_user_id"))
        batch_op.drop_index(batch_op.f("ix_order_documents_order_id"))

    op.drop_table("order_documents")
    with op.batch_alter_table("device_sessions", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_device_sessions_user_id"))
        batch_op.drop_index(batch_op.f("ix_device_sessions_opener_id"))

    op.drop_table("device_sessions")
    with op.batch_alter_table("unified_view_folders", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_unified_view_folders_folder_id"))

    op.drop_table("unified_view_folders")
    with op.batch_alter_table("push_subscriptions", schema=None) as batch_op:
        batch_op.drop_index(
            "uq_push_subscriptions_installation_id",
            postgresql_where=sa.text("installation_id IS NOT NULL"),
        )
        batch_op.drop_index(batch_op.f("ix_push_subscriptions_user_id"))
        batch_op.drop_index(batch_op.f("ix_push_subscriptions_sign_in_id"))

    op.drop_table("push_subscriptions")
    with op.batch_alter_table("pending_send_attachments", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_pending_send_attachments_pending_send_id"))

    op.drop_table("pending_send_attachments")
    with op.batch_alter_table("order_mails", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_order_mails_user_id"))
        batch_op.drop_index("idx_order_mails_order_received")
        batch_op.drop_index("idx_order_mails_account_thread")

    op.drop_table("order_mails")
    with op.batch_alter_table("order_files", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_order_files_user_id"))
        batch_op.drop_index(batch_op.f("ix_order_files_order_id"))

    op.drop_table("order_files")
    with op.batch_alter_table("openers", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_openers_user_id"))

    op.drop_table("openers")
    op.drop_table("provider_agreements")
    with op.batch_alter_table("device_approvals", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_device_approvals_user_id"))

    op.drop_table("device_approvals")
    with op.batch_alter_table("glacier_attachments", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_glacier_attachments_glacier_message_id"))

    op.drop_table("glacier_attachments")
    with op.batch_alter_table("assistant_secrets", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_assistant_secrets_user_id"))
        batch_op.drop_index(
            "ix_assistant_secrets_expiry", postgresql_where=sa.text("value IS NOT NULL")
        )

    op.drop_table("assistant_secrets")
    with op.batch_alter_table("assistant_runs", schema=None) as batch_op:
        batch_op.drop_index(
            "uq_assistant_runs_active_chat",
            postgresql_where=sa.text("status IN ('queued', 'running', 'waiting')"),
        )
        batch_op.drop_index(batch_op.f("ix_assistant_runs_user_id"))
        batch_op.drop_index("ix_assistant_runs_status_lease")

    op.drop_table("assistant_runs")
    with op.batch_alter_table("assistant_model_messages", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_assistant_model_messages_user_id"))

    op.drop_table("assistant_model_messages")
    with op.batch_alter_table("assistant_items", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_assistant_items_user_id"))
        batch_op.drop_index(
            "ix_assistant_items_open_expiry",
            postgresql_where=sa.text("state = 'open' AND expires_at IS NOT NULL"),
        )
        batch_op.drop_index("ix_assistant_items_chat_version")

    op.drop_table("assistant_items")
    with op.batch_alter_table("assistant_attachments", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_assistant_attachments_user_id"))
        batch_op.drop_index(batch_op.f("ix_assistant_attachments_chat_id"))

    op.drop_table("assistant_attachments")
    with op.batch_alter_table("webhook_deliveries", schema=None) as batch_op:
        batch_op.drop_index("uq_webhook_deliveries_mail")
        batch_op.drop_index(batch_op.f("ix_webhook_deliveries_user_id"))
        batch_op.drop_index(
            "ix_webhook_deliveries_claim", postgresql_where=sa.text("status = 'pending'")
        )

    op.drop_table("webhook_deliveries")
    with op.batch_alter_table("verdicts", schema=None) as batch_op:
        batch_op.drop_index(
            "uq_verdict_ai_account_msg_key", postgresql_where=sa.text("source = 'ai'")
        )
        batch_op.drop_index(batch_op.f("ix_verdicts_user_id"))
        batch_op.drop_index(batch_op.f("ix_verdicts_mail_id"))
        batch_op.drop_index("idx_verdict_msg_key")

    op.drop_table("verdicts")
    op.drop_table("user_settings")
    with op.batch_alter_table("user_identities", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_user_identities_user_id"))

    op.drop_table("user_identities")
    with op.batch_alter_table("unlock_history", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_unlock_history_user_id"))

    op.drop_table("unlock_history")
    with op.batch_alter_table("unified_views", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_unified_views_user_id"))

    op.drop_table("unified_views")
    with op.batch_alter_table("sign_ins", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_sign_ins_user_id"))

    op.drop_table("sign_ins")
    with op.batch_alter_table("secrets", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_secrets_user_id"))

    op.drop_table("secrets")
    with op.batch_alter_table("retention_entries", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_retention_entries_user_id"))
        batch_op.drop_index(batch_op.f("ix_retention_entries_account_id"))

    op.drop_table("retention_entries")
    with op.batch_alter_table("pipeline_runs", schema=None) as batch_op:
        batch_op.drop_index("uq_pipeline_run")
        batch_op.drop_index(batch_op.f("ix_pipeline_runs_user_id"))
        batch_op.drop_index(batch_op.f("ix_pipeline_runs_sweep_id"))
        batch_op.drop_index("idx_pipeline_run_lease")
        batch_op.drop_index("idx_pipeline_run_failed")
        batch_op.drop_index("idx_pipeline_run_claim")

    op.drop_table("pipeline_runs")
    with op.batch_alter_table("pipeline_revisions", schema=None) as batch_op:
        batch_op.drop_index("ix_pipeline_revisions_user_revision")
        batch_op.drop_index(batch_op.f("ix_pipeline_revisions_user_id"))

    op.drop_table("pipeline_revisions")
    with op.batch_alter_table("pipeline_folder_state", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_pipeline_folder_state_user_id"))
        batch_op.drop_index(batch_op.f("ix_pipeline_folder_state_account_id"))

    op.drop_table("pipeline_folder_state")
    with op.batch_alter_table("person_keys", schema=None) as batch_op:
        batch_op.drop_index("uq_person_keys_key_id", postgresql_where=sa.text("key_id IS NOT NULL"))
        batch_op.drop_index(
            "uq_person_keys_current", postgresql_where=sa.text("retired_at IS NULL")
        )
        batch_op.drop_index(batch_op.f("ix_person_keys_user_id"))

    op.drop_table("person_keys")
    with op.batch_alter_table("pending_sends", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_pending_sends_user_id"))
        batch_op.drop_index(
            "idx_pending_sends_due", postgresql_where=sa.text("cancelled_at IS NULL")
        )

    op.drop_table("pending_sends")
    with op.batch_alter_table("outbox_submissions", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_outbox_submissions_user_id"))

    op.drop_table("outbox_submissions")
    with op.batch_alter_table("orders", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_orders_user_id"))
        batch_op.drop_index("ix_orders_list", postgresql_where=sa.text("written_at IS NOT NULL"))

    op.drop_table("orders")
    with op.batch_alter_table("order_jobs", schema=None) as batch_op:
        batch_op.drop_index(
            "uq_order_jobs_write", postgresql_where=sa.text("kind = 'write' AND status = 'pending'")
        )
        batch_op.drop_index("uq_order_jobs_mail", postgresql_where=sa.text("kind = 'mail'"))
        batch_op.drop_index("uq_order_jobs_file", postgresql_where=sa.text("kind = 'file'"))
        batch_op.drop_index(batch_op.f("ix_order_jobs_user_id"))
        batch_op.drop_index("ix_order_jobs_claim", postgresql_where=sa.text("status = 'pending'"))

    op.drop_table("order_jobs")
    with op.batch_alter_table("message_embeddings", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_message_embeddings_user_id"))
        batch_op.drop_index(batch_op.f("ix_message_embeddings_message_id"))
        batch_op.drop_index("ix_message_embeddings_claim")

    op.drop_table("message_embeddings")
    with op.batch_alter_table("message_action_submissions", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_message_action_submissions_user_id"))

    op.drop_table("message_action_submissions")
    with op.batch_alter_table("mail_tags", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_mail_tags_user_id"))
        batch_op.drop_index(batch_op.f("ix_mail_tags_mail_id"))

    op.drop_table("mail_tags")
    with op.batch_alter_table("llm_usage", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_llm_usage_user_id"))
        batch_op.drop_index(batch_op.f("ix_llm_usage_created_at"))

    op.drop_table("llm_usage")
    with op.batch_alter_table("journal_cursors", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_journal_cursors_user_id"))

    op.drop_table("journal_cursors")
    op.drop_table("invitation_set_aside")
    with op.batch_alter_table("image_exceptions", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_image_exceptions_user_id"))
        batch_op.drop_index(batch_op.f("ix_image_exceptions_account_id"))

    op.drop_table("image_exceptions")
    with op.batch_alter_table("glacier_messages", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_glacier_messages_user_id"))
        batch_op.drop_index(
            "idx_glacier_messages_state", postgresql_where=sa.text("state <> 'glaciered'")
        )
        batch_op.drop_index(
            "idx_glacier_messages_message_id",
            postgresql_where=sa.text("message_id_hash IS NOT NULL"),
        )
        batch_op.drop_index(
            "idx_glacier_messages_folder_received",
            postgresql_where=sa.text("visible_at IS NOT NULL"),
        )
        batch_op.drop_index(
            "idx_glacier_messages_account_thread",
            postgresql_where=sa.text("visible_at IS NOT NULL"),
        )

    op.drop_table("glacier_messages")
    op.execute("DROP FUNCTION announce_archive_change()")
    with op.batch_alter_table("folder_prefs", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_folder_prefs_user_id"))
        batch_op.drop_index(batch_op.f("ix_folder_prefs_account_id"))

    op.drop_table("folder_prefs")
    with op.batch_alter_table("dav_account_owners", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_dav_account_owners_user_id"))

    op.drop_table("dav_account_owners")
    with op.batch_alter_table("calendar_replies", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_calendar_replies_user_id"))
        batch_op.drop_index("idx_calendar_replies_object")

    op.drop_table("calendar_replies")
    with op.batch_alter_table("calendar_prefs", schema=None) as batch_op:
        batch_op.drop_index("uq_calendar_prefs_intake", postgresql_where=sa.text("intake"))
        batch_op.drop_index(batch_op.f("ix_calendar_prefs_user_id"))
        batch_op.drop_index(batch_op.f("ix_calendar_prefs_identity_id"))

    op.drop_table("calendar_prefs")
    op.drop_table("calendar_links_revision")
    with op.batch_alter_table("calendar_intake", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_calendar_intake_user_id"))
        batch_op.drop_index(batch_op.f("ix_calendar_intake_object_id"))
        batch_op.drop_index("idx_calendar_intake_uid")

    op.drop_table("calendar_intake")
    with op.batch_alter_table("calendar_event_sources", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_calendar_event_sources_user_id"))

    op.drop_table("calendar_event_sources")
    with op.batch_alter_table("identities", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_identities_user_id"))
        batch_op.drop_index(batch_op.f("ix_identities_account_id"))

    op.drop_table("identities")
    op.drop_table("assistant_notes")
    with op.batch_alter_table("assistant_chats", schema=None) as batch_op:
        batch_op.drop_index("ix_assistant_chats_user_updated")
        batch_op.drop_index(batch_op.f("ix_assistant_chats_user_id"))

    op.drop_table("assistant_chats")
    with op.batch_alter_table("alerts", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_alerts_user_id"))
        batch_op.drop_index(
            "idx_alerts_unresolved_mail",
            postgresql_where=sa.text("kind = 'mail' AND dismissed_at IS NULL"),
        )
        batch_op.drop_index("idx_alerts_due", postgresql_where=sa.text("delivered_at IS NULL"))

    op.drop_table("alerts")
    with op.batch_alter_table("account_prefs", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_account_prefs_user_id"))

    op.drop_table("account_prefs")
    with op.batch_alter_table("account_owners", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_account_owners_user_id"))

    op.drop_table("account_owners")
    with op.batch_alter_table("access_key_events", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_access_key_events_user_id"))
        batch_op.drop_index("ix_access_key_events_subject_at")

    op.drop_table("access_key_events")
    op.drop_table("vapid_keypair")
    op.drop_table("users")
    op.drop_table("usage_export_state")
    op.drop_table("settings")
    op.drop_table("queue_state")
    op.drop_table("provider_credentials")
    op.drop_table("circuit_breakers")
