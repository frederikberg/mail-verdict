"""
SQLAlchemy ORM models for MailVerdict database.

PostIMAP-owned tables: accounts, folders, messages, attachments, sync_state,
  outbox, outbox_attachments, postimap_info, sync_notifications, dav_accounts,
  dav_collections, dav_objects, dav_notifications
  (created by PostIMAP's own migrations; mapped here as a projection of the
  consumer contract -- see postimap/contract.py for the version this
  projection is built against)

MailVerdict-owned tables: users, user_identities, access_key_events, sign_ins, account_owners,
  dav_account_owners, user_settings, verdicts, mail_tags, settings, image_exceptions,
  account_prefs, folder_prefs, queue_state, circuit_breakers, message_embeddings,
  identities, calendar_prefs, calendar_intake, calendar_replies,
  calendar_links_revision, calendar_event_sources, invitation_set_aside, pending_sends,
  pending_send_attachments, alerts,
  push_subscriptions, vapid_keypair, orders, order_mails, order_facts, order_documents, order_files,
  order_jobs, llm_usage, usage_export_state
  (created by Alembic, fully managed by MailVerdict)

Owned tables never carry a foreign key onto a PostIMAP-owned table: the
consumer database role has no REFERENCES grant on those tables, and
PostIMAP's retention purge must be able to delete expunged messages without
cascading away verdict history. See alembic/versions for the baseline
migration and its rationale.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime, timezone
from typing import Any

from pgvector.sqlalchemy import HALFVEC
from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    FetchedValue,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from mail_verdict.seal.types import BlindIndex, ContentDigest, Sealed, blind_of


class Base(DeclarativeBase):
    """Base class for all ORM models."""


def _utcnow() -> datetime:
    """Return current UTC timestamp."""
    return datetime.now(timezone.utc)


def _value_enum(enum_cls: type[enum.Enum]) -> Enum:
    """
    Build a SQLAlchemy Enum column type that persists a member's `.value`.

    SQLAlchemy's default is to persist the member's `.name` instead, which
    would silently desync from any raw SQL written against the value string
    directly (e.g. the verdicts partial unique index's `source = 'ai'`
    predicate).
    """
    return Enum(enum_cls, native_enum=False, values_callable=lambda cls: [e.value for e in cls])


# The vectors are stored as 16-bit `halfvec` (half the size of `vector`,
# and its HNSW index half as large) and compared at that precision.
# 1536 is text-embedding-3-small's native size; every
# embedding provider is asked to truncate to this via its API's own
# dimensions parameter, so the column never has to know which model
# produced a given row's vector -- see message_embeddings.model for that.
EMBEDDING_DIMENSIONS = 1536

# --- Enums ---


class VerdictSource(enum.Enum):
    """Source of a verdict decision."""

    AI = "ai"
    RULE = "rule"
    USER_FEEDBACK = "user_feedback"


class TagSource(enum.Enum):
    """Source of a mail tag."""

    ENRICHMENT = "enrichment"
    RULE = "rule"
    USER = "user"
    SPAM = "spam"
    IMAP = "imap"


class ImageExceptionType(enum.Enum):
    """Type of image loading exception."""

    SENDER = "sender"
    DOMAIN = "domain"


# --- PostIMAP-owned tables (mapped, not created by Alembic) ---


class Account(Base):
    """IMAP/SMTP account -- PostIMAP-owned table.

    imap_password/smtp_password are consumer-writable but only ever in the
    contract's plaintext format (a 0x00 prefix byte); PostIMAP re-encrypts
    them itself. See postimap/actions.py for the write helpers.
    """

    __tablename__ = "accounts"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    imap_host: Mapped[str] = mapped_column(Text, nullable=False)
    imap_port: Mapped[int] = mapped_column(Integer, nullable=False, default=993)
    imap_user: Mapped[str] = mapped_column(Text, nullable=False)
    imap_password: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    smtp_host: Mapped[str | None] = mapped_column(Text, nullable=True)
    smtp_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    smtp_user: Mapped[str | None] = mapped_column(Text, nullable=True)
    smtp_password: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # PostIMAP owns the lifecycle state, its error and the negotiated
    # capabilities, and grants none of them to a consumer. See the note on
    # Outbox.status: a nullable column with no default of any kind is still
    # named in an ORM insert, so every one of them needs FetchedValue().
    state: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=FetchedValue(),
    )
    state_error: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue(),
    )
    capabilities: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, nullable=True, server_default=FetchedValue(),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )


class Folder(Base):
    """IMAP folder -- PostIMAP-owned table.

    account_id and imap_name are insert-only (see postimap/actions.py's
    create_folder() -- id carries no INSERT grant on this table, so that
    helper issues a Core INSERT naming only the granted columns and reads
    the id back via RETURNING rather than letting an ORM-constructed row
    send its own client-side id). deleted_at is the one UPDATE surface,
    for deletion. Everything else is PostIMAP's own sync bookkeeping.
    """

    __tablename__ = "folders"

    # id/total_count/unread_count/initial_sync_done carry no INSERT grant on
    # this table -- server_default=FetchedValue() keeps a value here for
    # ORM convenience without ever sending it explicitly, the same guard
    # next_retry_at uses below on Outbox.
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, server_default=FetchedValue())
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    imap_name: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    separator: Mapped[str | None] = mapped_column(String(1), nullable=True)
    mailbox_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    special_use: Mapped[str | None] = mapped_column(Text, nullable=True)
    uidvalidity: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    uidnext: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    highestmodseq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=FetchedValue(),
    )
    unread_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=FetchedValue(),
    )
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    sync_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    initial_sync_done: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=FetchedValue(),
    )
    # How many messages the folder held when its first sync began, so
    # total_count has a denominator while that sync runs. NULL until it
    # starts; set with initial_sync_done false means this is the folder
    # being worked on right now, and only one folder per account ever is.
    backfill_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # idle_requested is the one thing here MailVerdict may write: asking
    # PostIMAP to hold an IMAP connection open for this folder so changes
    # arrive in seconds rather than on the sync interval. idle_status is
    # PostIMAP's answer (off / watching / unsupported / failed).
    idle_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=FetchedValue(),
    )
    idle_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Mirrors the server's own subscription answer. A server that tracks no
    # subscription state reports every mailbox as subscribed, so this means
    # visible, never "the user chose this one" -- do not hide folders on it.
    subscribed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )


class Message(Base):
    """Mirrored email message -- PostIMAP-owned table.

    There is no INSERT grant on this table: a message row exists because it
    exists on the IMAP server, and only PostIMAP's own sync engine creates
    one. MailVerdict never originates mail by inserting into messages --
    to send or draft, insert into outbox instead; the copy appears here
    once it syncs back.

    imap_uid is nullable: NULL means an optimistic folder move is pending
    (surfaced in the API as pending_sync). expunged_at is a soft-delete
    tombstone, distinct from the is_deleted \\Deleted flag -- see
    postimap/actions.py for the move/expunge helpers that are the only
    place these columns are written from MailVerdict.
    """

    __tablename__ = "messages"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    folder_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    imap_uid: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    thread_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    message_id: Mapped[str | None] = mapped_column(
        Sealed("message.message_id", blind="message_id_hash"), nullable=True,
    )
    message_id_hash: Mapped[bytes | None] = mapped_column(
        BlindIndex("message.message_id"), nullable=True, default=blind_of("message_id"),
    )
    subject: Mapped[str | None] = mapped_column(Sealed("message.subject"), nullable=True)
    from_addr: Mapped[str | None] = mapped_column(Sealed("message.from_addr"), nullable=True)
    to_addrs: Mapped[list[Any] | None] = mapped_column(
        Sealed("message.to_addrs", "json"), nullable=True,
    )
    cc_addrs: Mapped[list[Any] | None] = mapped_column(
        Sealed("message.cc_addrs", "json"), nullable=True,
    )
    bcc_addrs: Mapped[list[Any] | None] = mapped_column(
        Sealed("message.bcc_addrs", "json"), nullable=True,
    )
    reply_to: Mapped[str | None] = mapped_column(Sealed("message.reply_to"), nullable=True)
    in_reply_to: Mapped[str | None] = mapped_column(Sealed("message.in_reply_to"), nullable=True)
    msg_references: Mapped[list[str] | None] = mapped_column(
        "references", Sealed("message.references", "json"), nullable=True,
    )
    body_text: Mapped[str | None] = mapped_column(Sealed("message.body_text"), nullable=True)
    body_html: Mapped[str | None] = mapped_column(Sealed("message.body_html"), nullable=True)
    raw_headers: Mapped[dict[str, Any] | None] = mapped_column(
        Sealed("message.raw_headers", "json"), nullable=True,
    )
    raw_source: Mapped[bytes | None] = mapped_column(
        Sealed("message.raw_source", "bytes"), nullable=True,
    )
    raw_source_digest: Mapped[bytes | None] = mapped_column(
        ContentDigest("message.raw_source"), nullable=True, default=blind_of("raw_source"),
    )
    is_truncated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    received_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    modseq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    is_seen: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_flagged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_answered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_draft: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    keywords: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default="{}",
    )
    expunged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    search_vector: Mapped[Any] = mapped_column(TSVECTOR, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )

    __table_args__ = (
        Index("idx_messages_folder_uid", "folder_id", "imap_uid"),
        Index("idx_messages_message_id_hash", "account_id", "message_id_hash"),
        Index(
            "idx_messages_folder_received",
            "folder_id",
            received_at.desc(),
            postgresql_using="btree",
        ),
        Index("idx_messages_search_vector", "search_vector", postgresql_using="gin"),
        Index("idx_messages_account_id", "account_id"),
        Index("idx_messages_thread_id", "account_id", "thread_id"),
    )


class SyncState(Base):
    """Per-account sync health -- PostIMAP-owned table, read-only."""

    __tablename__ = "sync_state"

    account_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    last_full_sync: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    last_incr_sync: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    sync_tier: Mapped[str | None] = mapped_column(Text, nullable=True)
    folders_synced: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    folders_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    messages_synced: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )


class Attachment(Base):
    """Email attachment -- PostIMAP-owned table, read-only."""

    __tablename__ = "attachments"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    message_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    filename: Mapped[str | None] = mapped_column(Sealed("attachment.filename"), nullable=True)
    content_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_id: Mapped[str | None] = mapped_column(Sealed("attachment.content_id"), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    data: Mapped[bytes | None] = mapped_column(
        Sealed("attachment.data", "bytes", compress=False), nullable=True,
    )
    data_digest: Mapped[bytes | None] = mapped_column(
        ContentDigest("attachment.data"), nullable=True, default=blind_of("data"),
    )

    __table_args__ = (Index("idx_attachments_message_id", "message_id"),)


class Outbox(Base):
    """Send/draft composition queue -- PostIMAP-owned table.

    account_id/kind/from_addr/to_addrs/cc_addrs/bcc_addrs/subject/body_text/
    body_html/in_reply_to/references/max_attempts/replaces_message_id are
    insert-only from the consumer side; everything else (status, error,
    attempts, sent_message_id, sent_at) is PostIMAP-managed. See
    postimap/actions.py for the insert helper and the contract's outbox
    worked examples.
    """

    __tablename__ = "outbox"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    from_addr: Mapped[str | None] = mapped_column(Text, nullable=True)
    to_addrs: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    cc_addrs: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    bcc_addrs: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    subject: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    in_reply_to: Mapped[str | None] = mapped_column(Text, nullable=True)
    msg_references: Mapped[list[str] | None] = mapped_column(
        "references", ARRAY(Text), nullable=True,
    )
    # kind='append' columns (glacier restore) are deliberately NOT
    # mapped here. SQLAlchemy's insert-returning optimization appends
    # every FetchedValue/server-default column of a mapped class to the
    # INSERT's own RETURNING clause regardless of whether that INSERT's
    # column list names it -- so mapping them on this class at all would
    # make every ordinary send/draft insert_outbox() call fail outright
    # against a PostIMAP that does not yet have these columns, not merely
    # make restore unavailable. postimap/actions.py's
    # insert_outbox_append() issues its own Core INSERT naming exactly
    # these four columns instead, which is also the only call site: it
    # is only ever reached once postimap.contract.supports_message_append()
    # has confirmed they exist.
    # The message this row supersedes -- see postimap/actions.py's
    # insert_outbox(). References messages(id) with ON DELETE SET NULL on
    # PostIMAP's side; this projection carries no FK of its own, consistent
    # with every other column here.
    replaces_message_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    # server_default=FetchedValue() tells SQLAlchemy this column is entirely
    # PostIMAP-managed: never send it explicitly on INSERT (the real column
    # is NOT NULL with its own server-side default) and never try to fetch
    # it back automatically -- this projection has no DDL of its own for a
    # table Alembic doesn't create.
    #
    # A Python-side default would be sent on every INSERT, which matters more
    # than it looks: the table carries a table-level INSERT grant, so a value
    # written here is accepted rather than refused. A status PostIMAP does not
    # treat as claimable means the row is never picked up and the mail never
    # goes out, with nothing reporting an error.
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=FetchedValue(),
    )
    error: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue(),
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=FetchedValue(),
    )
    # Insertable by the consumer, per the contract -- unlike the two above.
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue(),
    )
    sent_message_id: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue(),
    )
    sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue(),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )

    __table_args__ = (Index("idx_outbox_account_id", "account_id"),)


class OutboxAttachment(Base):
    """Attachment for an outbox row -- PostIMAP-owned table, insert/select only."""

    __tablename__ = "outbox_attachments"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    outbox_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    filename: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    # Insert-only, like every other column here. Set, the attachment is
    # embedded inline (Content-Disposition: inline, a Content-ID header
    # carrying this value) instead of offered as a download, and a
    # matching cid:<content_id> reference in body_html resolves to it --
    # the mechanism the compose editor's own inline images use. NULL
    # composes an ordinary attachment, exactly as before this column had
    # a use.
    content_id: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (Index("idx_outbox_attachments_outbox_id", "outbox_id"),)


class PostimapInfo(Base):
    """Single-row contract version/service version handshake, read-only."""

    __tablename__ = "postimap_info"

    singleton: Mapped[bool] = mapped_column(Boolean, primary_key=True, default=True)
    contract_version: Mapped[int] = mapped_column(Integer, nullable=False)
    service_version: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )


class SyncNotification(Base):
    """Durable record of a write that never reached the server -- PostIMAP-owned table.

    One row per operation that gives up permanently, never per retry --
    including a send that never left. acknowledged_at is the only column a
    consumer writes; everything else is PostIMAP's account of what it
    attempted and why it gave up. reverted_at is set once PostIMAP has
    re-read the affected row from the server and put the mirror right for
    that one operation; NULL does not mean "in progress" -- it can also mean
    there was nothing to revert (a failed folder create or delete).
    """

    __tablename__ = "sync_notifications"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    folder_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    outbox_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    reverted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )

    __table_args__ = (
        Index(
            "idx_notifications_unacknowledged", "account_id", created_at.desc(),
            postgresql_where=acknowledged_at.is_(None),
        ),
    )


class DavAccount(Base):
    """A CalDAV/CardDAV server credential -- PostIMAP-owned table.

    Mirrors accounts: name/url/username/password are insert-only,
    name/password/is_active are update-only, everything else is
    PostIMAP's own discovery and sync bookkeeping. password follows the
    same 0x00-prefixed plaintext contract format as Account's IMAP/SMTP
    credentials -- see postimap/actions.py.
    """

    __tablename__ = "dav_accounts"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    username: Mapped[str] = mapped_column(Text, nullable=False)
    password: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default=FetchedValue())
    state_error: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue(),
    )
    principal_url: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue(),
    )
    calendar_home_url: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue(),
    )
    addressbook_home_url: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue(),
    )
    last_polled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue(),
    )
    error_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=FetchedValue(),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )


class DavCollection(Base):
    """One calendar or address book -- PostIMAP-owned table.

    id/account_id/kind/slug are insert-only, display_name/color/description
    are the server's own properties (insert and update, sent onward with
    PROPPATCH -- unlike folders.display_name, this is not a local label).
    deleted_at is the one other update surface, for deletion. Everything
    else -- href, supported_components, read_only, sync_tier/sync_token/
    ctag, initial_sync_done/backfill_total/total_count, sync_error -- is
    PostIMAP's own sync bookkeeping.
    """

    __tablename__ = "dav_collections"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    href: Mapped[str | None] = mapped_column(Text, nullable=True, server_default=FetchedValue())
    slug: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    color: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    supported_components: Mapped[list[str] | None] = mapped_column(
        ARRAY(Text), nullable=True, server_default=FetchedValue(),
    )
    read_only: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=FetchedValue(),
    )
    sync_tier: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue(),
    )
    sync_token: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue(),
    )
    ctag: Mapped[str | None] = mapped_column(Text, nullable=True, server_default=FetchedValue())
    initial_sync_done: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=FetchedValue(),
    )
    backfill_total: Mapped[int | None] = mapped_column(
        Integer, nullable=True, server_default=FetchedValue(),
    )
    total_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=FetchedValue(),
    )
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue(),
    )
    last_full_reconcile_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue(),
    )
    sync_error: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue(),
    )
    # Update-only (deleting a collection), not insert-granted -- like every
    # other column here that create_collection() never sets, this needs
    # FetchedValue() or the ORM insert sends it explicitly as NULL and the
    # missing grant turns that into "permission denied" (a plain nullable
    # column with no default of any kind is still named in an ORM insert).
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue(),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )

    __table_args__ = (Index("idx_dav_collections_account", "account_id"),)

    @property
    def supports_vevent(self) -> bool:
        """Whether this collection's own component set can hold an event at
        all -- a to-do-only calendar (Nextcloud's task lists are the common
        case) reports `supported_components = ['VTODO']` and never produces
        one. Fails open (True) when the set is missing or empty, since an
        absent or unrecognised value must never hide a real calendar."""
        if not self.supported_components:
            return True
        return "VEVENT" in self.supported_components


class DavObject(Base):
    """One event, task, journal entry or contact -- PostIMAP-owned table.

    id/account_id/collection_id/data are insert-only; collection_id and
    data are also the two update surfaces (changing collection_id is a
    move, see postimap/actions.py's move_object()), plus deleted_at for
    deletion. Every parsed column (uid, component, summary, dtstart, ...)
    is PostIMAP's own reading of `data` and carries no grant at all --
    never named on an insert or update from this application. etag NULL
    means a create or move is pending, the same idiom as
    Message.imap_uid.
    """

    __tablename__ = "dav_objects"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    collection_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    href: Mapped[str | None] = mapped_column(Text, nullable=True, server_default=FetchedValue())
    etag: Mapped[str | None] = mapped_column(Text, nullable=True, server_default=FetchedValue())
    kind: Mapped[str] = mapped_column(Text, nullable=False, server_default=FetchedValue())
    data: Mapped[str] = mapped_column(Text, nullable=False)
    uid: Mapped[str | None] = mapped_column(Text, nullable=True, server_default=FetchedValue())
    component: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue(),
    )
    summary: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue(),
    )
    dtstart: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue(),
    )
    dtend: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue(),
    )
    dtstart_tz: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue(),
    )
    all_day: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=FetchedValue(),
    )
    is_recurring: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=FetchedValue(),
    )
    has_exceptions: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=FetchedValue(),
    )
    status: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue(),
    )
    sequence: Mapped[int | None] = mapped_column(
        Integer, nullable=True, server_default=FetchedValue(),
    )
    organizer: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue(),
    )
    attendees: Mapped[list[Any] | None] = mapped_column(
        JSONB, nullable=True, server_default=FetchedValue(),
    )
    emails: Mapped[list[str] | None] = mapped_column(
        ARRAY(Text), nullable=True, server_default=FetchedValue(),
    )
    last_modified: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue(),
    )
    size_bytes: Mapped[int | None] = mapped_column(
        Integer, nullable=True, server_default=FetchedValue(),
    )
    # Update-only (deleting an object), not insert-granted -- see
    # DavCollection.deleted_at's comment for why this needs FetchedValue().
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue(),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )

    __table_args__ = (
        Index("idx_dav_objects_account_uid", "account_id", "uid"),
        Index("idx_dav_objects_collection_dtstart", "collection_id", "dtstart"),
        Index("idx_dav_objects_emails", "emails", postgresql_using="gin"),
    )


class DavNotification(Base):
    """The DAV counterpart of SyncNotification -- PostIMAP-owned table,
    its own table rather than a widened sync_notifications (that table's
    account_id is NOT NULL and references accounts). acknowledged_at is
    the only consumer-writable column.
    """

    __tablename__ = "dav_notifications"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    collection_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    object_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    reverted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )

    __table_args__ = (
        Index(
            "idx_dav_notifications_unacknowledged", "account_id", created_at.desc(),
            postgresql_where=acknowledged_at.is_(None),
        ),
    )


# --- MailVerdict-owned tables (created by Alembic) ---
#
# None of these carry a ForeignKey onto a PostIMAP-owned table: the
# postimap_app role grants SELECT/INSERT/UPDATE only, never REFERENCES, and
# retention purge of expunged messages must not cascade-delete verdict
# history. Every *_id column below is a plain UUID column, joined explicitly
# in queries rather than via an ORM relationship.


class User(Base):
    """A person (or a machine acting as one) using this instance.

    Identified by user_identities, never by email: one user may sign in under
    several token subjects. OWNER_USER_ID (auth/principal.py) is the row the
    0050 migration created and handed every pre-existing account; it is
    always an enabled admin. `disabled` refuses every request a user makes.
    """

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    email: Mapped[str | None] = mapped_column(Text, nullable=True)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False, default="user", server_default="user")
    disabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Whether the assistant answers this user at all, and the tokens a month
    # of their chats may spend; NULL takes
    # assistant.default_monthly_allowance_tokens.
    assistant_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true"),
    )
    assistant_monthly_allowance_tokens: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True,
    )
    # The person's own Anthropic key, encrypted (assistant/own_key.py): with
    # one, their chats are billed to it and the allowance does not apply.
    assistant_api_key_encrypted: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True,
    )

    __table_args__ = (CheckConstraint("role IN ('admin', 'user')", name="ck_users_role"),)


class UserIdentity(Base):
    """One token subject (`sub` claim), the user it signs in as, and what it
    may do there.

    `access` is `full` (everything its user may do) or `scoped` (exactly
    `scopes`, see auth/grants.py); the two write limits narrow where a scoped
    subject may write -- None means every collection. `label` is the name an
    access key is listed under.
    """

    __tablename__ = "user_identities"

    subject: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    label: Mapped[str | None] = mapped_column(Text, nullable=True)
    access: Mapped[str] = mapped_column(Text, nullable=False, default="full", server_default="full")
    scopes: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default="{}",
    )
    calendar_write_ids: Mapped[list[uuid.UUID] | None] = mapped_column(
        ARRAY(Uuid), nullable=True,
    )
    addressbook_write_ids: Mapped[list[uuid.UUID] | None] = mapped_column(
        ARRAY(Uuid), nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint("access IN ('full', 'scoped')", name="ck_user_identities_access"),
        CheckConstraint(
            "access = 'scoped' OR (scopes = '{}' AND calendar_write_ids IS NULL "
            "AND addressbook_write_ids IS NULL)",
            name="ck_user_identities_full_has_no_grant",
        ),
        Index("ix_user_identities_user_id", "user_id"),
    )


class AccessKeyEvent(Base):
    """One entry of an access key's audit trail: it was created, changed,
    revoked, or refused something. `subject` names no foreign key, so the
    history of a removed key stays; the row goes with its user."""

    __tablename__ = "access_key_events"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    detail: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}",
    )
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "kind IN ('created', 'changed', 'revoked', 'refused')",
            name="ck_access_key_events_kind",
        ),
        Index("ix_access_key_events_subject_at", "subject", "at"),
        Index("ix_access_key_events_user_id", "user_id"),
    )


class SignIn(Base):
    """One signed-in phone, browser or machine client, and whether it may
    still be used (auth/sign_ins.py).

    `handle` is what tells it apart from the same user's other sign-ins:
    the identity provider's session id for a phone, the user id for a
    person's browsers, the token subject for a machine client. A row is
    revoked, never deleted, so the handle stays refused when it comes back.
    """

    __tablename__ = "sign_ins"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    handle: Mapped[str] = mapped_column(Text, nullable=False)
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str | None] = mapped_column(Text, nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("kind IN ('phone', 'browser', 'machine')", name="ck_sign_ins_kind"),
        UniqueConstraint("kind", "handle", name="uq_sign_ins_kind_handle"),
        Index("ix_sign_ins_user_id", "user_id"),
    )


class AccountOwner(Base):
    """Which user owns a mail account. account_id has no foreign key onto
    PostIMAP's accounts (see the module docstring); the row is written in
    the same transaction as the account itself (api/accounts.py)."""

    __tablename__ = "account_owners"

    account_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)

    __table_args__ = (Index("ix_account_owners_user_id", "user_id"),)


class DavAccountOwner(Base):
    """Which user owns a CalDAV/CardDAV account -- AccountOwner's twin."""

    __tablename__ = "dav_account_owners"

    dav_account_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)

    __table_args__ = (Index("ix_dav_account_owners_user_id", "user_id"),)


class UserSetting(Base):
    """One user's own values of one settings category -- the per-user
    counterpart of Setting, holding only the keys a user may set."""

    __tablename__ = "user_settings"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    category: Mapped[str] = mapped_column(String(100), primary_key=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
    )


class AccountPrefs(Base):
    """Per-account MailVerdict preferences (not in PostIMAP)."""

    __tablename__ = "account_prefs"

    account_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    emoji: Mapped[str | None] = mapped_column(String(10), nullable=True)
    spam_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    folder_order: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    # NULL is off (the default) -- the retention sweep (retention/sweep.py)
    # only ever considers an account with this set. Not a settings-category
    # value: it varies per account the same way spam_enabled does.
    trash_retention_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The same retention, independently configurable, for the account's
    # spam (Junk) folder -- deliberately a second column rather than one
    # setting applied to both roles, since the two periods a person
    # actually wants for Trash and Junk need not agree.
    junk_retention_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Whether this account's mail feeds the orders/tickets register
    # (see pipeline/stages/orders.py). Every enabled account feeds one
    # combined register -- candidates are never filtered by account.
    orders_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # The per-account switch for the glacier (see glacier/ for the
    # module). False is the default and the only state in which the
    # glacier is neither shown nor offered as a target.
    glacier_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # The synthetic folder id used everywhere a real folder_id is used
    # (glacier_messages.folder_id, folder membership, unified views).
    # Assigned once on first enable and never reused; kept across a
    # disable so folder prefs and unified-view membership survive a
    # re-enable rather than being silently orphaned and recreated.
    glacier_folder_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True, unique=True)
    # NULL means the automatic sweep (glacier/sweep.py) is off for this
    # account -- the switch alone, with no days set, gives a glacier that
    # can still be moved into by hand. Age is judged against the
    # message's own received_at, never the time spent sitting archived.
    glacier_auto_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Why the sweep's last tick considering this account skipped it, or
    # NULL once a tick actually proceeds -- some of these guards never
    # self-clear on their own (an unacknowledged sync failure sits there
    # until someone acknowledges it), so without a durable record of the
    # reason there is nothing to explain why nothing is happening.
    glacier_sweep_last_refusal: Mapped[str | None] = mapped_column(Text, nullable=True)


class GlacierMessage(Base):
    """A message that has left the mail server for good and lives on only
    here -- MailVerdict-owned, created by Alembic, no foreign key onto
    anything PostIMAP owns (see docs/architecture.md).

    Column-compatible with Message: every column of that table exists
    here with the same name and type (asserted by
    tests/unit/test_glacier_columns.py, derived from the model so a
    column added to Message can never silently drop out of this union),
    which is what makes every read that must span both tables a
    mechanical union rather than a maintained parallel query.

    Semantics that differ from a live row:
      - id: this row's own identity, never a messages.id.
      - folder_id: the account's glacier_folder_id -- a real column, so
        every existing Message.folder_id.in_(scope) filter keeps working
        unchanged for a glacier id.
      - imap_uid: always NULL. The summary builders must compute
        pending_sync=False for a glacier row rather than reading this the
        way they do for a live message, where NULL means a move pending.
      - expunged_at: always NULL, so every "expunged_at IS NULL" filter
        elsewhere in the codebase passes a glacier row unchanged.
      - is_truncated / is_deleted: always false -- a truncated message is
        never eligible to enter the glacier in the first place.
      - search_vector: a generated column replicating PostIMAP's own
        definition verbatim (see the migration), so ranking behaves
        identically to a live message's.
      - created_at: copied from the live row at copy time, not the time
        the glacier row itself was inserted -- the API renders this as
        the message's own creation time, consistent with a live row.

    raw_source and the parsed body_text/body_html/attachment rows are
    both kept, doubling roughly the stored size, so a read never has to
    parse MIME to render a list row or a reading pane -- this codebase's
    architecture rule is zero IMAP/SMTP code, which a MIME parser on the
    read path would violate, and parsing on every read would make every
    list page pay for it. raw_source alone is authoritative for restore
    and for the .eml download.
    """

    __tablename__ = "glacier_messages"

    # --- Group A: every Message column, same name, same type ---
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    folder_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    imap_uid: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    thread_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    message_id: Mapped[str | None] = mapped_column(
        Sealed("message.message_id", blind="message_id_hash"), nullable=True,
    )
    message_id_hash: Mapped[bytes | None] = mapped_column(
        BlindIndex("message.message_id"), nullable=True, default=blind_of("message_id"),
    )
    subject: Mapped[str | None] = mapped_column(Sealed("message.subject"), nullable=True)
    from_addr: Mapped[str | None] = mapped_column(Sealed("message.from_addr"), nullable=True)
    to_addrs: Mapped[list[Any] | None] = mapped_column(
        Sealed("message.to_addrs", "json"), nullable=True,
    )
    cc_addrs: Mapped[list[Any] | None] = mapped_column(
        Sealed("message.cc_addrs", "json"), nullable=True,
    )
    bcc_addrs: Mapped[list[Any] | None] = mapped_column(
        Sealed("message.bcc_addrs", "json"), nullable=True,
    )
    reply_to: Mapped[str | None] = mapped_column(Sealed("message.reply_to"), nullable=True)
    in_reply_to: Mapped[str | None] = mapped_column(Sealed("message.in_reply_to"), nullable=True)
    msg_references: Mapped[list[str] | None] = mapped_column(
        "references", Sealed("message.references", "json"), nullable=True,
    )
    body_text: Mapped[str | None] = mapped_column(Sealed("message.body_text"), nullable=True)
    body_html: Mapped[str | None] = mapped_column(Sealed("message.body_html"), nullable=True)
    raw_headers: Mapped[dict[str, Any] | None] = mapped_column(
        Sealed("message.raw_headers", "json"), nullable=True,
    )
    raw_source: Mapped[bytes | None] = mapped_column(
        Sealed("message.raw_source", "bytes"), nullable=True,
    )
    raw_source_digest: Mapped[bytes | None] = mapped_column(
        ContentDigest("message.raw_source"), nullable=True, default=blind_of("raw_source"),
    )
    is_truncated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    received_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    modseq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    is_seen: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_flagged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_answered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_draft: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    keywords: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, server_default="{}")
    expunged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    search_vector: Mapped[Any] = mapped_column(TSVECTOR, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )

    # --- Group B: glacier's own columns ---
    # The durable identity (database/msg_key.py) -- the dedup gate, and
    # what makes every step in glacier/operations.py idempotent.
    msg_key: Mapped[str] = mapped_column(Text, nullable=False)
    # sha256 of the stored, sealed raw_source as recorded at copy time: it
    # tells whether this row's bytes changed since, not what they say
    # (raw_source_digest does). The verify step
    # (glacier/operations.py) re-reads both sides fresh rather than
    # trusting this alone -- see that module's own warning about the
    # comparison that looks correct and proves nothing.
    content_sha256: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    attachment_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # The messages.id the copy came from -- a join hint for re-resolution
    # after a UIDVALIDITY change (glacier/operations.py), never a key:
    # ids are never reused, so a stale value can only ever point at
    # nothing, never at a different message.
    origin_message_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    # The folder the message was copied out of -- the default restore
    # target if the operator picks no other.
    origin_folder_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    # What to show as provenance ("was in Archive"), and the restore
    # target by name if origin_folder_id no longer resolves to a folder.
    origin_imap_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    origin_imap_uid: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # copied -> verified -> removing -> glaciered is the ordinary path;
    # restoring, expunge_failed and restore_failed are the failure and
    # restore states. See glacier/operations.py for every transition.
    state: Mapped[str] = mapped_column(Text, nullable=False, default="copied")
    # NULL means invisible to every listing -- set the instant the live
    # row's expunge is requested, in the same transaction, so a message
    # is never in neither list nor in both at once.
    visible_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    glaciered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    expunge_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    restore_outbox_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    restore_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    # Set on a confirmed restore -- from then on this row is a tombstone:
    # its envelope and msg_key survive so a stale glacier id (or a later
    # re-glaciering of the same message) can resolve against it, but its
    # bulk (raw_source, body_*, raw_headers, attachment rows) is cleared,
    # since the server holds the message again.
    restored_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    glacier_created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    glacier_updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
    )

    __table_args__ = (
        UniqueConstraint("account_id", "msg_key", name="uq_glacier_messages_account_msg_key"),
        Index(
            "idx_glacier_messages_folder_received",
            "folder_id",
            received_at.desc(),
            postgresql_where=visible_at.is_not(None),
        ),
        Index(
            "idx_glacier_messages_account_thread",
            "account_id",
            "thread_id",
            postgresql_where=visible_at.is_not(None),
        ),
        Index(
            "idx_glacier_messages_account_received", "account_id", "received_at",
            postgresql_where=visible_at.is_not(None),
        ),
        Index("idx_glacier_messages_search_vector", "search_vector", postgresql_using="gin"),
        Index(
            "idx_glacier_messages_state", "state",
            postgresql_where=state != "glaciered",
        ),
    )


class GlacierAttachment(Base):
    """An attachment on a glaciered message -- mirrors Attachment, plus
    source_attachment_id, which the verify step (glacier/operations.py)
    joins on to compare the stored copy against the live attachment it
    came from."""

    __tablename__ = "glacier_attachments"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    glacier_message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("glacier_messages.id", ondelete="CASCADE"), nullable=False,
    )
    source_attachment_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    filename: Mapped[str | None] = mapped_column(Sealed("attachment.filename"), nullable=True)
    content_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_id: Mapped[str | None] = mapped_column(Sealed("attachment.content_id"), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    data: Mapped[bytes | None] = mapped_column(
        Sealed("attachment.data", "bytes", compress=False), nullable=True,
    )
    data_digest: Mapped[bytes | None] = mapped_column(
        ContentDigest("attachment.data"), nullable=True, default=blind_of("data"),
    )

    __table_args__ = (Index("idx_glacier_attachments_message_id", "glacier_message_id"),)


class RetentionEntry(Base):
    """When a message was first observed sitting in a retention-tracked
    folder -- Trash or Junk, named by `role` -- the clock the retention
    sweep (retention/sweep.py) ages against for that role. Retention
    means time IN the folder, not the message's own age, and no
    "moved to Trash/Junk at" timestamp exists anywhere in the mirror to
    read that from, so the sweep creates this one itself, per account
    and role independently configured: the first tick that sees a
    message sitting in a retention-configured account's Trash or Junk
    without a row here stamps one at that moment.

    One table for both roles rather than a second, parallel copy of the
    same mechanism -- they would agree the day they were written and
    drift apart the first time only one of them was fixed. `message_id`
    alone is the primary key, not `(message_id, role)`: a message is in
    exactly one folder at a time, so at most one role's sweep can ever
    stamp a fresh row for it in a given tick. A message that transitions
    folder role directly (rescued from Junk and moved straight to Trash,
    say) briefly still carries its old role's row -- that role's own
    stamp step sees the existing `message_id` and skips it, the other
    role's own cleanup step (the one whose folder the message just left)
    drops the stale row on the same tick, and the next tick's stamp
    claims it cleanly under the new role. One tick of delay in that
    direction, never a collision and never an early deletion -- see the
    sweep's own stamping query for the exact mechanics.

    No foreign key onto messages, consistent with every other
    MailVerdict-owned table -- and message_id is not a durable identifier
    across a UIDVALIDITY resync besides. A resync while a message sits in
    a tracked folder orphans this row, and the next tick re-stamps it as
    newly arrived: the clock restarts rather than carrying over, which
    delays deletion rather than causing an early one -- the direction
    retention is designed to fail toward.

    Deleted by the same sweep the moment the message it names is no
    longer observed sitting in that role's folder -- moved elsewhere, or
    expunged -- so a message that leaves and later returns gets a fresh
    clock, never resuming the old one.
    """

    __tablename__ = "retention_entries"

    message_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    entered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )

    __table_args__ = (
        # The sweep's own claim query drives from account_prefs (a
        # handful of rows with retention set) into this table.
        Index("idx_retention_entries_account_id", "account_id"),
    )


class FolderPrefs(Base):
    """Per-folder MailVerdict UI preferences (not in PostIMAP)."""

    __tablename__ = "folder_prefs"

    folder_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    is_visible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    special_use_override: Mapped[str | None] = mapped_column(Text, nullable=True)
    # NULL leaves the folder's role to decide whether its mail is classified
    # and embedded; false takes the folder out of both, whatever its role
    # (Gmail's label folders hold copies of mail that also sits in the
    # inbox). True records a choice to keep the role's default and never
    # widens it -- a trash or archive folder stays out either way.
    pipeline_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


class UnifiedView(Base):
    """A merged mail view across folders of any account. Which folders it
    shows is unified_view_folders; one folder may belong to several views."""

    __tablename__ = "unified_views"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    emoji: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Sidebar order, ascending.
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "user_id", "name", name="uq_unified_views_user_name",
            postgresql_nulls_not_distinct=True,
        ),
        Index("ix_unified_views_user_id", "user_id"),
    )


class UnifiedViewFolder(Base):
    """One folder's membership in one unified view. folder_id has no
    foreign key onto PostIMAP's folders (see docs/architecture.md); a
    membership naming a deleted folder simply never joins."""

    __tablename__ = "unified_view_folders"

    view_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("unified_views.id", ondelete="CASCADE"), primary_key=True,
    )
    folder_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)

    __table_args__ = (Index("idx_unified_view_folders_folder_id", "folder_id"),)


class Setting(Base):
    """Application setting stored as JSONB by category."""

    __tablename__ = "settings"

    category: Mapped[str] = mapped_column(String(100), primary_key=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
    )


class ProviderCredential(Base):
    """Encrypted AI provider API key, one row per provider.

    encrypted_key is AES-256-GCM ciphertext (core/encryption.py) -- never
    plaintext at rest, and never read back out through the API. Settings
    writes go through settings/credentials.py, the only code that decrypts
    a row.
    """

    __tablename__ = "provider_credentials"

    provider: Mapped[str] = mapped_column(String(50), primary_key=True)
    encrypted_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
    )


class Verdict(Base):
    """Spam/ham verdict for an email.

    msg_key is the durable identity (see database/msg_key.py): the
    Message-ID header when present, otherwise a content hash. The partial
    unique index on (account_id, msg_key, coalesce(from_addr, '')) for AI
    verdicts is the never-reclassify gate: it survives PostIMAP's retention
    purge (which deletes the message row but not this one) and a
    UIDVALIDITY resync (which assigns a new message UUID but keeps the same
    key). from_addr is included so that a message forging the Message-ID of
    one already verdicted cannot bypass classification. "Current verdict"
    for a mail_id is the latest row by created_at -- user_feedback inserts
    additional rows rather than overwriting.
    """

    __tablename__ = "verdicts"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    mail_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    message_id_hdr: Mapped[str | None] = mapped_column(
        Sealed("verdict.message_id_hdr", keyed_by="person"), nullable=True,
    )
    msg_key: Mapped[str] = mapped_column(Text, nullable=False)
    from_addr: Mapped[str | None] = mapped_column(
        Sealed("verdict.from_addr", keyed_by="person", blind="from_hash"), nullable=True,
    )
    from_hash: Mapped[bytes | None] = mapped_column(
        BlindIndex("verdict.from_addr", keyed_by="person"), nullable=True,
        default=blind_of("from_addr"),
    )
    is_spam: Mapped[bool] = mapped_column(Boolean, nullable=False)
    model_used: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reasoning: Mapped[str | None] = mapped_column(
        Sealed("verdict.reasoning", keyed_by="person"), nullable=True,
    )
    source: Mapped[VerdictSource] = mapped_column(
        _value_enum(VerdictSource), nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (
        Index("idx_verdict_mail_id", "mail_id"),
        Index("idx_verdict_account_id", "account_id"),
    )


class MailTag(Base):
    """Tag applied to an email from various sources."""

    __tablename__ = "mail_tags"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    mail_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    tag_name: Mapped[str] = mapped_column(String(255), nullable=False)
    source: Mapped[TagSource] = mapped_column(
        _value_enum(TagSource), nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (
        UniqueConstraint("mail_id", "tag_name", name="uq_mail_tag"),
        Index("idx_mail_tag_mail_id", "mail_id"),
    )


class ImageException(Base):
    """Per-account exception for remote image loading (sender or domain allowlist)."""

    __tablename__ = "image_exceptions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    exception_type: Mapped[ImageExceptionType] = mapped_column(
        _value_enum(ImageExceptionType), nullable=False,
    )
    value: Mapped[str] = mapped_column(String(512), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (
        UniqueConstraint(
            "account_id", "exception_type", "value", name="uq_image_exception",
        ),
        Index("idx_image_exception_account", "account_id"),
    )


class Identity(Base):
    """An address a mail account may send as -- an alias.

    outbox.from_addr (PostIMAP-owned) is a free-form string with no notion
    of which addresses an account legitimately owns; api/identities.py's
    resolve_send_from_addr() is what compose and the MCP send tool
    consult before writing it. Deleting a row here has no effect on mail
    already sent: from_addr is copied onto the outbox row at insert time,
    never referenced by id.

    At most one identity per account is the default -- enforced by the
    partial unique index uq_identities_default (account_id) WHERE
    is_default, created in the migration since SQLAlchemy's
    UniqueConstraint cannot express a WHERE clause. Addresses are unique
    within an account case-insensitively (uq_identities_account_email, a
    functional index on lower(email), for the same reason).
    """

    __tablename__ = "identities"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    email: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (Index("idx_identities_account_id", "account_id"),)


class CalendarPrefs(Base):
    """One row per calendar (dav_collections.id, not FK'd -- PostIMAP-owned):
    the identity invitations addressed to it are attributed to and replied
    from, whether it is the one that receives new invitations
    automatically, visibility, and a per-user colour override distinct
    from the collection's own server-side colour.

    At most one calendar per identity has intake=true, enforced by the
    partial unique index uq_calendar_prefs_intake (identity_id) WHERE
    intake, the same shape as Identity.is_default.
    """

    __tablename__ = "calendar_prefs"

    collection_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    identity_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    intake: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_visible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Whether this calendar is offered at all -- the sidebar list, the
    # event editor's Calendar picker -- distinct from is_visible, which
    # only decides whether an *offered* calendar's events are drawn right
    # now. Disabling one calendar leaves every other calendar's own
    # is_visible untouched.
    #
    # NULL means nobody has decided, which is not the same as off: a row
    # written for an unrelated reason (a colour override, a per-view
    # checkbox) must not silently answer this question. Carrying no
    # default of any kind is what keeps it NULL, since a `default=` is
    # sent on every insert. calendar/prefs.py resolves NULL, and is the
    # only place that does.
    is_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    color_override: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Two nullable columns for two different questions -- whether a
    # reminder default exists at all, and how long before the start it
    # falls -- resolved together by exactly one function,
    # resolve_default_reminder() in calendar/prefs.py, and nowhere else.
    # NULL means inherit the global setting, the same NULL-means-nobody-
    # decided pattern is_enabled above already carries; unlike is_enabled,
    # these never had a NOT NULL DEFAULT to begin with, so there is no
    # earlier migration to undo. reminders_enabled cannot reuse an integer
    # sentinel for "off" -- 0 is a legitimate at-start-time reminder.
    default_reminder_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reminders_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # "Reminders from this calendar": whether its events remind the person
    # at all, on every device -- not whether new events start with a
    # default reminder, which is reminders_enabled above. NULL means nobody
    # decided; calendar/prefs.py's calendar_notifies() resolves it, and is
    # the only place that does.
    notify_reminders: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    __table_args__ = (Index("idx_calendar_prefs_identity", "identity_id"),)


class CalendarIntake(Base):
    """The durable record of one invitation email processed -- the
    never-classify-twice gate's calendar counterpart (see msg_key.py and
    docs/architecture.md). Unique on (account_id, msg_key): every intake
    branch writes this row first, so a redelivered or resynced message is
    a no-op. account_id is the mail account (accounts.id, not FK'd);
    dav_account_id/collection_id/object_id name where the event ended up,
    when it did.
    """

    __tablename__ = "calendar_intake"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    msg_key: Mapped[str] = mapped_column(Text, nullable=False)
    ical_uid: Mapped[str] = mapped_column(Text, nullable=False)
    method: Mapped[str] = mapped_column(Text, nullable=False)
    sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    recurrence_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    dav_account_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    collection_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    object_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # When this row's own mail stops waiting by its time (intake.py's
    # invitation_ends_at()); NULL when it waits by something else, or was
    # never worked out.
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
    )

    __table_args__ = (
        UniqueConstraint("account_id", "msg_key", name="uq_calendar_intake_account_msg_key"),
        Index("idx_calendar_intake_object", "object_id"),
    )


class CalendarReply(Base):
    """One RSVP attempt -- insert-only, never updated in place, so calling
    respond() again after a failed send simply adds a fresh row. The
    latest row for (object_id, recurrence_id, identity_id) is what
    own_reply reports: outbox_status is read live by joining outbox_id at
    response time, never copied here, since it changes as PostIMAP
    processes the send.

    identity_id is nullable and ON DELETE SET NULL, not CASCADE: deleting
    an identity un-links its replies the same way it un-links
    calendar_prefs, rather than destroying the RSVP history this table
    exists to keep.
    """

    __tablename__ = "calendar_replies"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    object_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    recurrence_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    identity_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    partstat: Mapped[str] = mapped_column(Text, nullable=False)
    outbox_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (
        Index(
            "idx_calendar_replies_object",
            "object_id", "recurrence_id", "identity_id", created_at.desc(),
        ),
    )


class CalendarEventSource(Base):
    """The mail an event was made from by hand ("New event from this
    mail"), one per event. Keyed like calendar_intake on the mail's durable
    (account_id, msg_key), because a message's id does not survive a folder
    resync; object_id is the dav_objects row and account_id the mail
    account, neither FK'd. A link whose mail is gone reads as no source.
    """

    __tablename__ = "calendar_event_sources"

    object_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    msg_key: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )


class InvitationSetAside(Base):
    """One open invitation item a person set aside ("Not now"): it leaves
    their count of what waits for them and stays answerable. `item` is
    `event:<object id>` for an answer owed on an event, or
    `mail:<account id>:<msg_key>` for an invitation mail (a change, a
    cancellation, or one that reached no calendar); neither part is FK'd.
    """

    __tablename__ = "invitation_set_aside"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    item: Mapped[str] = mapped_column(Text, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )


class CalendarLinksRevision(Base):
    """Per-user optimistic-concurrency counter for PUT /api/calendar/links,
    the same base_revision idea GET/PUT /api/pipeline uses -- see api/calendars.py.
    """

    __tablename__ = "calendar_links_revision"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class QueueState(Base):
    """Operator-controlled lifecycle for one named work queue (queue/manager.py).

    Concurrency and pause/resume are changed through the queue API and take
    effect on the running supervisor immediately; this row is what makes
    that survive a restart rather than resetting to a hardcoded default.
    Domain-agnostic on purpose -- see queue/work_queue.py's module
    docstring for why this table has no knowledge of what it queues.

    No claim-batch-size column: every registered worker claims one row at
    a time (queue/worker_loop.py's heartbeat_while only ever extends the
    lease of the row it currently wraps, so a batch claimed under one
    shared lease would leave every other row in it unprotected -- see
    embeddings/worker.py's own history for what that costs in duplicated
    provider calls). A per-queue knob controlling something no queue would
    be able to use safely is worse than no knob.
    """

    __tablename__ = "queue_state"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    state: Mapped[str] = mapped_column(Text, nullable=False, default="running")
    concurrency: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
    )


class CircuitBreakerState(Base):
    """Named health gate (queue/circuit.py), independent of any one queue --
    a provider's circuit breaker can be shared across every queue that
    calls it, which is the whole point of keying it by an arbitrary name
    rather than by queue.
    """

    __tablename__ = "circuit_breakers"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    state: Mapped[str] = mapped_column(Text, nullable=False, default="closed")
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
    )


class MessageEmbedding(Base):
    """One vector per (account_id, msg_key, model) -- the semantic search
    corpus and, via its status/attempts/lease columns, the work queue that
    fills it (queue/work_queue.py).

    Keyed on msg_key rather than message_id: a UIDVALIDITY resync replaces
    every messages.id in a folder, which would silently orphan a row keyed
    on it. message_id is kept only as a join hint, re-resolved at read
    time. model is part of the identity rather than a separate "current
    model" column, so a re-encode after a model change is an ordinary
    insert under a new key rather than an update racing the old rows --
    coverage for the new model starts at zero and rises, it never mixes
    two vector spaces under one key.
    """

    __tablename__ = "message_embeddings"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    msg_key: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    content_level: Mapped[str] = mapped_column(Text, nullable=False, default="full")
    source_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    embedding: Mapped[list[float] | None] = mapped_column(
        HALFVEC(EMBEDDING_DIMENSIONS), nullable=True,
    )
    # The message's received_at, copied once when the row is enqueued. It is
    # read from the message's Date header and never changes, which is what
    # lets a time window be applied
    # inside the vector index scan rather than by joining every candidate
    # back to its message. NULL when the message has no Date header.
    received_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # How often the reconciler put this row back in the queue after it
    # failed; at the configured limit the next failure makes it 'skipped'.
    retry_rounds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0",
    )
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    claimed_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
    )

    __table_args__ = (
        UniqueConstraint(
            "account_id", "msg_key", "model", name="uq_message_embeddings_account_msgkey_model",
        ),
        Index("ix_message_embeddings_account", "account_id", "model"),
        # The exact scan joins a time window's messages to their vectors by
        # the live join hint; without this the planner hashes the whole table.
        Index("ix_message_embeddings_message_id", "message_id"),
    )


class PipelineRun(Base):
    """One message's journey through the pipeline -- also the queue row
    claimed by queue/work_queue.py's generic engine, and the durable
    record that the journey happened at all.

    `dedup_key` is what makes "exactly one live run per message, ever"
    hold: live mail always dedups to the literal string 'live', so a
    second insert attempt for the same (account_id, msg_key) is absorbed
    by `uq_pipeline_run` rather than producing a duplicate journey. A
    sweep (not built by this revision) would dedup to its own id instead.

    `from_addr` mirrors the same column on Verdict and for the same
    reason: `uq_pipeline_run` is a database-level unique index on
    `(account_id, msg_key, dedup_key, coalesce(from_addr, ''))`, not
    representable as a plain SQLAlchemy UniqueConstraint (see
    0008_pipeline_run_from_addr) and so not declared in __table_args__
    below, the same way Verdict's own coalesce-based index is not.
    Without the sender in the run's own dedup key, a message forging the
    Message-ID of one already run would collapse into that run before
    `classify` ever got to check the verdict table's sender-scoped
    index -- the protection that index exists for would never be reached.
    """

    __tablename__ = "pipeline_runs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    msg_key: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    sweep_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    dedup_key: Mapped[str] = mapped_column(Text, nullable=False)
    from_addr: Mapped[str | None] = mapped_column(
        Sealed("run.from_addr", keyed_by="person", blind="from_hash"), nullable=True,
    )
    from_hash: Mapped[bytes | None] = mapped_column(
        BlindIndex("run.from_addr", keyed_by="person"), nullable=True,
        default=blind_of("from_addr"),
    )
    origin: Mapped[str] = mapped_column(Text, nullable=False)
    apply: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    skip_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    claimed_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    pipeline_rev: Mapped[int | None] = mapped_column(Integer, nullable=True)
    halted_at_stage: Mapped[str | None] = mapped_column(Text, nullable=True)
    failed_stage: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    trace: Mapped[list[Any] | None] = mapped_column(
        Sealed("run.trace", "json", keyed_by="person"), nullable=True,
    )
    model_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow,
        onupdate=_utcnow, server_default=func.now(),
    )

    __table_args__ = (
        # The real uniqueness constraint is a coalesce-expression unique
        # index created directly in the migration (see the class
        # docstring); SQLAlchemy's UniqueConstraint cannot express it, so
        # it is intentionally absent here.
        Index("idx_pipeline_run_claim", "priority", "next_attempt_at"),
        Index("idx_pipeline_run_lease", "lease_expires_at"),
        Index("idx_pipeline_run_failed", "account_id", "finished_at"),
        Index("idx_pipeline_run_sweep", "sweep_id"),
    )


class PipelineRevision(Base):
    """One revision of the pipeline definition -- append-only, current
    definition is `max(revision)`. See pipeline/revisions.py.
    """

    __tablename__ = "pipeline_revisions"

    revision: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    document: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)

    __table_args__ = (Index("ix_pipeline_revisions_user_revision", "user_id", "revision"),)


class PipelineFolderState(Base):
    """MailVerdict's own watermark, per folder: when its first full sync
    completed. `folders.initial_sync_done` is a boolean with no timestamp,
    which is why this needs to be a column of our own -- reconciliation
    has to tell "arrived while disconnected" (must be enqueued) from
    "historical" (must never be), and only a timestamp can do that. See
    pipeline/enqueue.py.
    """

    __tablename__ = "pipeline_folder_state"

    folder_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    backfill_completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )


class PendingSend(Base):
    """A send held for its undo window before it becomes a real outbox row.

    Not the outbox -- inserting there is PostIMAP's own signal to send,
    with no consumer-writable hold, so a send with a nonzero undo window
    is composed and staged here instead. The periodic worker in
    outbox/pending.py moves a row into outbox once send_after passes with
    cancelled_at still NULL, in the same transaction that deletes it from
    here, so a row is never both live in outbox and still cancellable.
    Column set mirrors postimap.actions.insert_outbox()'s own arguments,
    since that is what a due row is eventually passed to.
    """

    __tablename__ = "pending_sends"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    from_addr: Mapped[str | None] = mapped_column(Text, nullable=True)
    to_addrs: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    cc_addrs: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    bcc_addrs: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    subject: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    in_reply_to: Mapped[str | None] = mapped_column(Text, nullable=True)
    msg_references: Mapped[list[str] | None] = mapped_column(
        "references", ARRAY(Text), nullable=True,
    )
    replaces_message_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    send_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Set the moment Undo is pressed; NULL is the only state the worker's
    # claim query picks up. A row is deleted once it turns into a real
    # outbox insert, so this never needs a third "sent" state of its own.
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )

    __table_args__ = (
        Index("idx_pending_sends_due", "send_after", postgresql_where=cancelled_at.is_(None)),
    )


class PendingSendAttachment(Base):
    """An attachment for a PendingSend, moved into outbox_attachments
    (content_id included) once the send itself moves into outbox."""

    __tablename__ = "pending_send_attachments"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    pending_send_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pending_sends.id", ondelete="CASCADE"), nullable=False,
    )
    filename: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    content_id: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index("idx_pending_send_attachments_pending_send_id", "pending_send_id"),
    )


class OutboxSubmission(Base):
    """One accepted POST /outbox, keyed by the caller's own idempotency key.

    A repeat of the same request -- a double press, a retry after a lost
    response, a composer that failed to close -- finds its key here and is
    answered with the row the first one created instead of creating a
    second. target_id is that row's id, the one the caller was handed
    either way: a staged send keeps its id when it moves into outbox (see
    outbox/pending.py), so this never needs updating. No foreign key, like
    every owned table -- the target sits in pending_sends or in PostIMAP's
    outbox depending on when it is asked.
    """

    __tablename__ = "outbox_submissions"

    idempotency_key: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)


class MessageActionSubmission(Base):
    """One keyed POST .../action or .../bulk-action, and what it answered.

    A client retrying an action after a lost response -- a timeout on a
    flaky network, a reload that replays what it had queued -- repeats the
    key, and is answered with `response` instead of acting a second time.
    A row with `response` still NULL is a claim: the first request is still
    running, or died before finishing (see mail_actions/submissions.py).
    `fingerprint` is a digest of the request itself, so a key reused for a
    different request is refused rather than answered with the wrong
    result. `claim_token` names the request holding an unfinished claim and
    `heartbeat_at` shows it is still running. Pruned after
    config.mail_actions.submission_retention_hours.
    """

    __tablename__ = "message_action_submissions"

    idempotency_key: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    response: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claim_token: Mapped[uuid.UUID] = mapped_column(nullable=False)
    heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)


class Alert(Base):
    """Something meant to interrupt the reader on their device -- new mail,
    a calendar reminder, or a message stuck on its way out (kind
    "outbox_stalled", see outbox/stalled.py) -- and, once delivered_at is stamped, the durable
    record that it did. One row is both, before and after: this table is
    the queue a dispatcher claims from and the "what did I miss" list a
    bell icon reads back, with nothing else distinguishing the two states.

    dedupe_key is the entire fires-exactly-once mechanism, across restarts
    and however many dispatcher passes it takes: its unique index, not
    application logic, is what makes a second insert for the same arrival
    a no-op (`ON CONFLICT (dedupe_key) DO NOTHING`). For a mail alert it
    embeds msg_key rather than message_id -- the same reason Verdict and
    MessageEmbedding key on it instead: a UIDVALIDITY resync replaces
    every message id in a folder, and the row that must never fire twice
    has to survive that.

    account_id/message_id and object_id/recurrence_id are the two source-
    coordinate pairs a "mail" or a "reminder" row respectively carries; an
    "assistant_waiting" row carries its chat's id in object_id. None is a
    foreign key, consistent with every other MailVerdict-owned table.
    kind, title, body and url are filled in by whichever code path creates
    the row -- this table makes no assumption about
    when that happens relative to insert.

    folder_id is what "which folders alert" actually scopes -- also no
    foreign key, and NULL for a row that predates the column or for a
    "reminder" kind, which has no folder at all. A row with NULL here is
    never excluded by a folder filter; only a mail alert with a known
    folder can be.
    """

    __tablename__ = "alerts"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    deliver_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    dedupe_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    account_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    message_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    folder_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    object_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    recurrence_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    # Whose alert this is. NULL for a condition of the instance itself
    # (provider_unavailable), which only admins see.
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)

    __table_args__ = (
        Index("ix_alerts_user_id", "user_id"),
        # What the dispatcher's claim query (SELECT ... FOR UPDATE SKIP
        # LOCKED, the same shape PendingSend's idx_pending_sends_due
        # supports) scans: due, not-yet-delivered rows. A delivered row
        # never needs to be found by deliver_at again.
        Index("idx_alerts_due", "deliver_at", postgresql_where=delivered_at.is_(None)),
        # What alerts/resolve.py looks unresolved mail alerts up by.
        Index(
            "idx_alerts_unresolved_mail", "message_id",
            postgresql_where=(kind == "mail") & dismissed_at.is_(None),
        ),
    )


class PushSubscription(Base):
    """One device's push registration -- also where its own, per-device
    preferences live, since a subscription row is the only genuinely
    per-device thing a system with no login has to hang them on.

    transport is which sender reaches it. A "webpush" row is a browser:
    endpoint/p256dh/auth, as PushManager.subscribe() returned them. An
    "native" row is a phone app reached through a push relay (push/relay.py):
    relay_url, the sealed ticket that relay issued for the device, and the
    content key its notification extension decrypts with, both encrypted
    under ENCRYPTION_KEY; installation_id is what the app re-registers
    under. One CHECK per transport keeps each row carrying what its own
    sender needs. endpoint is personal; never logged.

    muted_channels opts the device out of a channel (push/channels.py);
    empty means everything, so a channel added later arrives switched on.

    alert_folder_ids NULL means "nobody has narrowed this down yet" --
    the same convention calendar_prefs uses -- resolved at delivery time
    to the folders mail actually arrives in (see
    PushSubscriptionRepository.list_for_alert), not to every folder, so a
    freshly-registered device isn't pushed its own Sent, Drafts, Trash
    and Junk.

    reminders_enabled and invitations_enabled are the device's opt-in to
    the "reminder" and "invitation" alert kinds, false until the app turns
    them on: nothing here knows a device's app version, registration never
    writes either column, and an app that predates the two kinds would show
    them as unknown system alerts. They are not channels (push/channels.py).

    time_zone is the IANA zone the device last reported;
    time_zone_changed_at is when that value last changed, which decides
    whose zone is the user's when their devices disagree
    (PushSubscriptionRepository.latest_time_zone).
    """

    __tablename__ = "push_subscriptions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    transport: Mapped[str] = mapped_column(
        Text, nullable=False, default="webpush", server_default="webpush",
    )
    endpoint: Mapped[str | None] = mapped_column(Text, nullable=True, unique=True)
    p256dh: Mapped[str | None] = mapped_column(Text, nullable=True)
    auth: Mapped[str | None] = mapped_column(Text, nullable=True)
    installation_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    relay_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    encrypted_relay_ticket: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    encrypted_content_key: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    muted_channels: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default=text("'{}'"),
    )
    label: Mapped[str | None] = mapped_column(Text, nullable=True)
    alert_folder_ids: Mapped[list[uuid.UUID] | None] = mapped_column(
        ARRAY(Uuid), nullable=True,
    )
    reminders_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false"),
    )
    invitations_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false"),
    )
    time_zone: Mapped[str | None] = mapped_column(Text, nullable=True)
    time_zone_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    # A webpush device that handles the silent `read-sync` message (the
    # Android helper-app path); a browser registers without it and is never
    # sent one, since it would show a notice for a push that raises nothing.
    read_sync: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    # The sign-in that registered (or last refreshed) the device: revoking it
    # deletes the subscription (api/sign_ins.py), so a signed-out phone stops
    # receiving its user's mail. NULL for a row written by nobody's sign-in.
    sign_in_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sign_ins.id", ondelete="CASCADE"), nullable=True,
    )

    __table_args__ = (
        Index("ix_push_subscriptions_user_id", "user_id"),
        Index("ix_push_subscriptions_sign_in_id", "sign_in_id"),
        CheckConstraint(
            "transport IN ('webpush', 'native')", name="ck_push_subscriptions_transport",
        ),
        CheckConstraint(
            "transport <> 'webpush' OR "
            "(endpoint IS NOT NULL AND p256dh IS NOT NULL AND auth IS NOT NULL)",
            name="ck_push_subscriptions_webpush_fields",
        ),
        CheckConstraint(
            "transport <> 'native' OR (installation_id IS NOT NULL AND relay_url IS NOT NULL "
            "AND encrypted_relay_ticket IS NOT NULL AND encrypted_content_key IS NOT NULL)",
            name="ck_push_subscriptions_native_fields",
        ),
        Index(
            "uq_push_subscriptions_installation_id", "installation_id", unique=True,
            postgresql_where=installation_id.is_not(None),
        ),
    )


class VapidKeypair(Base):
    """The server's single Web Push signing identity -- one row, always
    id=1 (the check constraint is what makes a second row impossible, not
    application discipline). Generated on first use rather than
    provisioned: nothing seeds this table, push/vapid.py inserts the row
    the first time a public key or a push send is asked for, so a
    self-hosted deployment gains push by upgrading rather than by editing
    a chart or setting an environment variable.

    encrypted_private_key is AES-256-GCM ciphertext in the same format
    core/encryption.py already uses for provider API keys -- one
    encryption mechanism and one key (config.security.encryption_key)
    protects both. The public key is never stored: it is cheap to
    re-derive from the private key (see push/vapid.py), and doing so
    keeps the private key the one source of truth for the pair.
    """

    __tablename__ = "vapid_keypair"

    id: Mapped[int] = mapped_column(primary_key=True)
    encrypted_private_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (CheckConstraint("id = 1", name="ck_vapid_keypair_singleton"),)


class Order(Base):
    """One purchase, ticket or booking, bundled from the mails about it --
    see pipeline/stages/orders.py and orders/worker.py.

    written_at is null until the first write call finishes; such an order
    is hidden from the list endpoint (see orders/repository.py). No
    foreign key onto a PostIMAP-owned table, per the module docstring
    above -- order_mails below carries no foreign key onto messages
    either, for the same reason: this register must survive a message
    being expunged, moved by another client, or glaciered.
    """

    __tablename__ = "orders"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    merchant: Mapped[str] = mapped_column(Text, nullable=False, default="")
    subject: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_open: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    icon: Mapped[str] = mapped_column(Text, nullable=False, default="receipt")
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    summary_preview: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # A write job is owed -- set whenever membership changes and cleared
    # once the write call's answer is stored (orders/worker.py).
    text_stale: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_favorite: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false"),
    )
    # A sealed order is invisible to the order agent: never offered as a
    # candidate, never matched by thread or number, never claiming a number.
    is_sealed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false"),
    )
    # Who decided the current is_open: the write call ('ai'), a person
    # ('user') or the automatic close ('auto'). Only 'ai' lets the write
    # call or the automatic close change it.
    open_set_by: Mapped[str] = mapped_column(
        Text, nullable=False, default="ai", server_default="ai",
    )
    # The write call's estimate of when the order is naturally over (event,
    # pickup deadline, delivery); the automatic close counts its grace
    # period from the later of this and the last mail.
    expected_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    written_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    # What the entry is: ticket (somewhere to be on a date), order (goods or
    # a one-off service handed over) or other (subscriptions, claims, cases).
    # kind_set_by follows the open_set_by pattern: a person's choice is never
    # overwritten by a rewrite.
    kind: Mapped[str] = mapped_column(
        Text, nullable=False, default="order", server_default="order",
    )
    kind_set_by: Mapped[str] = mapped_column(
        Text, nullable=False, default="ai", server_default="ai",
    )
    # The write call's date range for a ticket's trip, stay or event.
    event_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    event_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    # mail_count and the *_mail_at pair count mails only; the activity pair
    # and file_count also cover files added by hand.
    mail_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    file_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0"),
    )
    first_mail_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_mail_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_activity_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    last_activity_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)

    __table_args__ = (
        Index("ix_orders_user_id", "user_id"),
        CheckConstraint("open_set_by IN ('ai', 'user', 'auto')", name="ck_orders_open_set_by"),
        CheckConstraint("kind IN ('ticket', 'order', 'other')", name="ck_orders_kind"),
        CheckConstraint("kind_set_by IN ('ai', 'user')", name="ck_orders_kind_set_by"),
        Index(
            "ix_orders_list", last_activity_at.desc(), id.desc(),
            postgresql_where=written_at.is_not(None),
        ),
    )


class OrderMail(Base):
    """One mail attached to one order -- membership is (account_id,
    msg_key), never messages.id, so a mail moved by another client or
    resynced under a new row still belongs to the same order (see
    orders/locate.py's resolve_mails). subject/from_addr/received_at are a
    snapshot taken at attach time, so a row still renders once its mail is
    gone (see orders/locate.py's "gone" location).
    """

    __tablename__ = "order_mails"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), nullable=False,
    )
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    msg_key: Mapped[str] = mapped_column(Text, nullable=False)
    # Join hint only, re-resolved at read time via orders/locate.py --
    # never trusted as this mail's current row id.
    message_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    thread_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    subject: Mapped[str | None] = mapped_column(Text, nullable=True)
    from_addr: Mapped[str | None] = mapped_column(Text, nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attached_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "attached_by IN ('ai', 'thread', 'user')", name="ck_order_mails_attached_by",
        ),
        UniqueConstraint("account_id", "msg_key", name="uq_order_mails_account_msg_key"),
        Index("idx_order_mails_order_received", "order_id", "received_at"),
        Index("idx_order_mails_account_thread", "account_id", "thread_id"),
    )


class OrderFact(Base):
    """One typed key fact of an order. The identifier kinds (order_number,
    booking_code, ticket_number, invoice_number, tracking_number) are what
    candidate retrieval (orders/candidates.py) matches a later mail's text
    against; value_norm is set for those only. The other kinds are display
    facts a write call replaces wholesale, and 'code' facts point at one
    decoded barcode of an order document."""

    __tablename__ = "order_facts"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), nullable=False,
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    value_norm: Mapped[str | None] = mapped_column(Text, nullable=True)
    # tracking_number only; orders/carriers.py builds the link at read time.
    carrier: Mapped[str | None] = mapped_column(Text, nullable=True)
    # kind 'code' only: barcode_index is the entry's "index" inside the
    # document's barcodes array.
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("order_documents.id", ondelete="CASCADE"), nullable=True,
    )
    barcode_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    date_value: Mapped[date | None] = mapped_column(Date, nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    source: Mapped[str] = mapped_column(Text, nullable=False, default="ai", server_default="ai")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "kind IN ('order_number', 'booking_code', 'ticket_number', 'invoice_number', "
            "'tracking_number', 'date', 'time', 'amount', 'place', 'seat', 'person', 'code', "
            "'link', 'other')",
            name="ck_order_facts_kind",
        ),
        CheckConstraint("source IN ('ai', 'code', 'user')", name="ck_order_facts_source"),
        Index(
            "uq_order_facts_order_value_norm", "order_id", "value_norm", unique=True,
            postgresql_where=text("value_norm IS NOT NULL"),
        ),
        Index(
            "uq_order_facts_order_code", "order_id", "document_id", "barcode_index", unique=True,
            postgresql_where=text("document_id IS NOT NULL"),
        ),
        Index("idx_order_facts_value_norm", "value_norm"),
        Index("idx_order_facts_order_position", "order_id", "position"),
    )


class OrderDocument(Base):
    """One document of an order -- an attachment of one of its mails, or a
    file added by hand -- with the text and barcodes read out of it.

    Mail documents are keyed (account_id, msg_key, attachment_id), never by
    a PostIMAP row, for the reason order_mails is; attachment_id is a join
    hint only. text is the already-budgeted text a prompt sees, so storage
    is bounded per row; the document's bytes are never stored here (a mail
    attachment's stay in PostIMAP, a file's in order_files).
    """

    __tablename__ = "order_documents"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), nullable=False,
    )
    source: Mapped[str] = mapped_column(Text, nullable=False)
    account_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    msg_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    attachment_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    file_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("order_files.id", ondelete="CASCADE"), nullable=True,
    )
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    content_type: Mapped[str] = mapped_column(Text, nullable=False, default="")
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sha256: Mapped[str | None] = mapped_column(Text, nullable=True)
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    method: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    text_chars_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # [{"index", "format", "text", "bytes_b64", "page", "bbox", "text_offset", "crop_b64"}]
    barcodes: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=sql_text("'[]'::jsonb"),
    )
    extractor_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    extracted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint("source IN ('mail', 'file')", name="ck_order_documents_source"),
        CheckConstraint(
            "method IN ('text_layer', 'ocr', 'pkpass', 'ics', 'xml', 'html', 'image', "
            "'none', 'failed')",
            name="ck_order_documents_method",
        ),
        Index("idx_order_documents_order", "order_id"),
        Index(
            "uq_order_documents_mail", "account_id", "msg_key", "attachment_id", unique=True,
            postgresql_where=sql_text("source = 'mail'"),
        ),
        Index(
            "uq_order_documents_file", "file_id", unique=True,
            postgresql_where=sql_text("source = 'file'"),
        ),
    )


class OrderFile(Base):
    """The bytes of a file added to the orders register by hand. order_id is
    null until the file job has decided where it belongs. Never selected in
    bulk: name the columns, and read data only in the download route and the
    extractor."""

    __tablename__ = "order_files"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), nullable=True,
    )
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    content_type: Mapped[str] = mapped_column(Text, nullable=False, default="")
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="pending", server_default="pending",
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    # Who added the file. A file with no entry yet belongs to its uploader
    # alone; once placed, it sits in an entry of the same user.
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'attached', 'failed')", name="ck_order_files_status",
        ),
        Index("idx_order_files_order", "order_id"),
        Index("ix_order_files_user_id", "user_id"),
    )


class OrderJob(Base):
    """The orders queue's own work table -- one row per mail to decide, or
    per order text to (re)write. See orders/worker.py.

    kind = 'mail': account_id/msg_key/message_id name what to decide.
    kind = 'write': order_id names what to (re)write; no foreign key, the
    same reasoning as order_mails/order_facts above -- a write job
    must still exist and fail cleanly if its order is deleted mid-flight.
    kind = 'file': file_id names the order_files row to place.

    Never deleted while the account exists: rows are also the durable
    "was this mail ever processed" record (uq_order_jobs_mail is the
    never-twice gate, see orders/worker.py's module docstring).
    """

    __tablename__ = "order_jobs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    account_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    msg_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    message_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    order_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    file_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    origin: Mapped[str] = mapped_column(Text, nullable=False)
    filter_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    outcome: Mapped[str | None] = mapped_column(Text, nullable=True)
    decision: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The ten columns queue/work_queue.py's WorkQueue requires.
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    claimed_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint("kind IN ('mail', 'write', 'file')", name="ck_order_jobs_kind"),
        CheckConstraint(
            "origin IN ('live', 'thread', 'catchup', 'manual', 'upload')",
            name="ck_order_jobs_origin",
        ),
        CheckConstraint(
            "status IN ('pending', 'claimed', 'done', 'skipped', 'failed')",
            name="ck_order_jobs_status",
        ),
        CheckConstraint(
            "outcome IS NULL OR outcome IN "
            "('attached', 'created', 'none', 'skipped', 'detached', 'written')",
            name="ck_order_jobs_outcome",
        ),
        CheckConstraint(
            "kind <> 'mail' OR (account_id IS NOT NULL AND msg_key IS NOT NULL)",
            name="ck_order_jobs_mail_fields",
        ),
        CheckConstraint(
            "kind <> 'write' OR order_id IS NOT NULL", name="ck_order_jobs_write_fields",
        ),
        CheckConstraint(
            "kind <> 'file' OR file_id IS NOT NULL", name="ck_order_jobs_file_fields",
        ),
        Index(
            "uq_order_jobs_file", "file_id", unique=True, postgresql_where=text("kind = 'file'"),
        ),
        Index(
            "uq_order_jobs_mail", "account_id", "msg_key", unique=True,
            postgresql_where=text("kind = 'mail'"),
        ),
        Index(
            "uq_order_jobs_write", "order_id", unique=True,
            postgresql_where=text("kind = 'write' AND status = 'pending'"),
        ),
        Index(
            "ix_order_jobs_claim", "priority", "next_attempt_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )


class Secret(Base):
    """A named, write-only secret -- an auth token a rule's webhook action
    references by name (webhooks/spec.py's `{{secret:NAME}}`).

    encrypted_value is AES-256-GCM ciphertext (core/encryption.py), the
    same scheme as provider_credentials. Only settings/secret_store.py
    decrypts a row, and only for the delivery worker; the API lists names
    and never returns a value.
    """

    __tablename__ = "secrets"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    encrypted_value: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow,
        server_default=func.now(),
    )


class WebhookDelivery(Base):
    """The webhook queue's work table -- one row per (webhook name, mail),
    and the durable record of whether that mail was ever delivered. See
    webhooks/worker.py.

    uq_webhook_deliveries_mail is the never-twice gate: a row in any
    status, `failed` included, stops the rule from enqueueing the same
    mail for the same webhook again, so a resync or a repeated backfill
    never re-sends. A failed row is re-queued only by an explicit retry.

    `config` is the webhook's destination as the rule declared it when the
    row was created (url, method, header templates, received_at_param);
    header templates hold `{{secret:NAME}}` references, never values,
    which are resolved when the request is made. No foreign key onto
    anything, consistent with every other MailVerdict-owned table.

    generation counts manual retries; it is part of the failure alert's
    dedupe key so a retry that fails again alerts again.
    """

    __tablename__ = "webhook_deliveries"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    msg_key: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    origin: Mapped[str] = mapped_column(Text, nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The ten columns queue/work_queue.py's WorkQueue requires.
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    claimed_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "origin IN ('live', 'backfill')", name="ck_webhook_deliveries_origin",
        ),
        CheckConstraint(
            "status IN ('pending', 'claimed', 'done', 'skipped', 'failed')",
            name="ck_webhook_deliveries_status",
        ),
        Index(
            "uq_webhook_deliveries_mail", "name", "account_id", "msg_key", unique=True,
        ),
        Index(
            "ix_webhook_deliveries_claim", "priority", "next_attempt_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )


class LlmUsage(Base):
    """One paid model response and the tokens it was billed for -- written
    by usage/recorder.py as each response arrives, retries included, and
    pushed to Elasticsearch by usage/export.py.

    `provider` is who bills the call (usage/tokens.py's provider_label),
    not the provider setting: a "custom" server at Infomaniak is
    `infomaniak`. `input_tokens` includes the cached subsets
    `cache_read_tokens` and `cache_write_tokens`.
    """

    __tablename__ = "llm_usage"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    # Who the call was made for, where an account was in hand; NULL for a
    # call made for nobody in particular.
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)

    __table_args__ = (
        Index("ix_llm_usage_created_at", "created_at"),
        Index("ix_llm_usage_user_id", "user_id"),
    )


class UsageExportState(Base):
    """Where usage/export.py stands, one row per destination: the last
    llm_usage id delivered, and the outcome of the last pass for
    GET /api/settings/providers to report."""

    __tablename__ = "usage_export_state"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    last_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    last_success_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Correspondent(Base):
    """An address an account has exchanged mail with, harvested from its
    mirrored mail by correspondents/index.py: how many messages went to it
    and came from it, and when last. The counts rank suggestions; they are
    not exact, since a message seen in two folders is counted in both."""

    __tablename__ = "correspondents"

    account_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    address: Mapped[str] = mapped_column(Text, primary_key=True)
    display_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    received_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_received_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )


class CorrespondentCursor(Base):
    """How far correspondents/index.py has read one folder: the highest
    UID harvested, valid for the UIDVALIDITY it was read under."""

    __tablename__ = "correspondent_cursors"

    folder_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    uidvalidity: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_uid: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (Index("idx_correspondent_cursors_account", "account_id"),)


# --- The assistant ---------------------------------------------------------
#
# A chat is a user's own; everything under it hangs off the chat row and goes
# with it (ON DELETE CASCADE). None of these tables has a foreign key onto a
# PostIMAP table: an item names mail, events and contacts by id inside its
# JSON, and a target that is gone is shown as gone.


class AssistantChat(Base):
    """One conversation with the assistant.

    `version` counts every insert and change of an item of this chat; an item
    carries the value it was last written at, so a client that holds version
    N asks for what changed since. `next_seq` numbers items in transcript
    order. `context_epoch` is which stretch of assistant_model_messages the
    model currently reads: summarising earlier messages starts a new epoch
    and never rewrites an old one.
    """

    __tablename__ = "assistant_chats"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    # 'auto' until the person renames the chat; an automatic title never
    # replaces one a person set.
    title_source: Mapped[str] = mapped_column(
        Text, nullable=False, default="auto", server_default="auto",
    )
    starter_kind: Mapped[str] = mapped_column(Text, nullable=False)
    # What the chat was opened from (api/assistant_schemas.py ChatStarter).
    starter: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"),
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, default="idle", server_default="idle")
    preview: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    version: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0"),
    )
    next_seq: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1"),
    )
    context_epoch: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0"),
    )
    # Input tokens of the newest model call: how full the model's view is.
    context_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('idle', 'running', 'waiting', 'failed')", name="ck_assistant_chats_status",
        ),
        CheckConstraint(
            "title_source IN ('auto', 'user')", name="ck_assistant_chats_title_source",
        ),
        Index("ix_assistant_chats_user_updated", "user_id", "updated_at"),
    )


class AssistantItem(Base):
    """One thing in a chat's transcript, as every client draws it.

    `payload` holds the fields of its kind exactly as the API returns them
    (api/assistant_schemas.py); `internal` holds what only the server reads
    -- the tool call an open confirmation would carry out, what an undo
    needs, the raw call for the technical details -- and is never returned
    by a route that returns items. `state` repeats the payload's own state
    for the queries that look for open items.
    """

    __tablename__ = "assistant_items"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    chat_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assistant_chats.id", ondelete="CASCADE"), nullable=False,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    state: Mapped[str | None] = mapped_column(Text, nullable=True)
    fallback_text: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"),
    )
    internal: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"),
    )
    # The id a client gave the message it sent, so a repeated request
    # answers with the first one's item instead of a second message.
    client_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (
        UniqueConstraint("chat_id", "seq", name="uq_assistant_items_chat_seq"),
        UniqueConstraint("chat_id", "client_id", name="uq_assistant_items_chat_client_id"),
        Index("ix_assistant_items_chat_version", "chat_id", "version"),
        Index(
            "ix_assistant_items_open_expiry", "expires_at",
            postgresql_where=text("state = 'open' AND expires_at IS NOT NULL"),
        ),
    )


class AssistantRun(Base):
    """One piece of work the assistant does in a chat: from a message of
    the person's (or a request to summarise) until the model is done. The
    row is also the queue entry a worker claims, with a lease so a run cut
    short by a restart is picked up again.

    `pending` holds the open model turn while the run waits for a person:
    the results of the tool calls already made, kept until every call of
    that turn has one.
    """

    __tablename__ = "assistant_runs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    chat_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assistant_chats.id", ondelete="CASCADE"), nullable=False,
    )
    kind: Mapped[str] = mapped_column(
        Text, nullable=False, default="message", server_default="message",
    )
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="queued", server_default="queued",
    )
    steps: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    # Steps allowed before the run pauses and asks; raised by "Continue".
    step_budget: Mapped[int] = mapped_column(Integer, nullable=False)
    stop_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false"),
    )
    # A setup run is not counted against its user's allowance.
    exempt: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false"),
    )
    timezone: Mapped[str | None] = mapped_column(Text, nullable=True)
    pending: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"),
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    claimed_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("kind IN ('message', 'compact')", name="ck_assistant_runs_kind"),
        CheckConstraint(
            "status IN ('queued', 'running', 'waiting', 'done', 'stopped', 'failed')",
            name="ck_assistant_runs_status",
        ),
        # One run at a time per chat.
        Index(
            "uq_assistant_runs_active_chat", "chat_id", unique=True,
            postgresql_where=text("status IN ('queued', 'running', 'waiting')"),
        ),
        Index("ix_assistant_runs_status_lease", "status", "lease_until"),
    )


class AssistantModelMessage(Base):
    """The conversation as the model reads it: one provider message per row,
    its content blocks stored exactly as they were sent or received and
    replayed unchanged. Append-only. The transcript a person reads is
    assistant_items; this is never returned by the API.
    """

    __tablename__ = "assistant_model_messages"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    chat_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assistant_chats.id", ondelete="CASCADE"), nullable=False,
    )
    epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[Any] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (
        UniqueConstraint(
            "chat_id", "epoch", "seq", name="uq_assistant_model_messages_chat_epoch_seq",
        ),
    )


class AssistantSecret(Base):
    """A value a person typed into a key field of a chat, encrypted like a
    provider key (core/encryption.py). Read only by assistant/secrets.py,
    which hands it to the code that creates or tests an account and to
    nothing else. `encrypted_value` is NULL once the secret is used up,
    expired or removed; the row stays so the chat can say what became of it.
    """

    __tablename__ = "assistant_secrets"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    chat_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assistant_chats.id", ondelete="CASCADE"), nullable=False,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_value: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    state: Mapped[str] = mapped_column(Text, nullable=False, default="set", server_default="set")
    # The account the value went into, as its display name.
    used_for: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("chat_id", "name", name="uq_assistant_secrets_chat_name"),
        CheckConstraint(
            "state IN ('set', 'used', 'expired', 'removed', 'refused')",
            name="ck_assistant_secrets_state",
        ),
        Index(
            "ix_assistant_secrets_expiry", "expires_at",
            postgresql_where=text("encrypted_value IS NOT NULL"),
        ),
    )


class AssistantAttachment(Base):
    """An image or document a person attached to a chat message. `data` is
    read only by the download route and by the code that builds the model's
    input; a list query never names it."""

    __tablename__ = "assistant_attachments"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    chat_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assistant_chats.id", ondelete="CASCADE"), nullable=False,
    )
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    content_type: Mapped[str] = mapped_column(Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )

    __table_args__ = (Index("ix_assistant_attachments_chat", "chat_id"),)


class AssistantNotes(Base):
    """What the assistant keeps in mind about one person, as a page they can
    read and edit. One row per user: `body` is what the person wrote,
    `assistant_body` the lines the assistant added itself."""

    __tablename__ = "assistant_notes"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    body: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    assistant_body: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default="",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now(),
    )
