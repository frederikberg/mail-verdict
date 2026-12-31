"""
The tables as SQLAlchemy sees them.

Two kinds live here:

- PostIMAP's tables, mirrored so that they can be queried. Its own schema
  creates them, its consumer contract says which columns may be written, and
  `postimap/classification.json` classifies their columns. A column PostIMAP
  writes carries `server_default=FetchedValue()`, so that an insert never
  names it.
- The tables this server owns, created by Alembic. They carry no foreign key
  onto a PostIMAP table.

Every column holding something a person would recognise as theirs is sealed
(`seal/types.py`): with the mail account's key where the sync service reads
it too, with the person's own key everywhere else. A column that stays
readable says why, in words that person can be shown (`readable(...)`), and
`seal/classify.py` fails any column that says neither.

Every owned table holding a person's rows has `user_id` with a foreign key
onto `users` that deletes with it, so removing a person removes their rows;
rows of a removed mail account are deleted by `account_id`.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime, timezone
from functools import partial
from typing import Any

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
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, validates
from sqlalchemy.orm.properties import MappedColumn
from sqlalchemy.types import TypeEngine

from mail_verdict.database.envelope import (
    HasChatHeadline,
    HasConnection,
    HasDavConnection,
    HasDavEnvelope,
    HasDraft,
    HasEnvelope,
    HasFactContent,
    HasFileMeta,
    HasHeadline,
    HasSnapshot,
    item_refs,
)
from mail_verdict.seal.classify import instance_key, readable, wrapped
from mail_verdict.seal.types import (
    BlindIndex,
    BlindSet,
    ContentDigest,
    HashBytes,
    Sealed,
    blind_of,
    blind_of_folded,
    blind_set_of,
)


class Base(DeclarativeBase):
    """Base class for all ORM models."""


def _utcnow() -> datetime:
    """Return current UTC timestamp."""
    return datetime.now(timezone.utc)


def _value_enum(enum_cls: type[enum.Enum]) -> Enum:
    """A column type that stores an enum member's `.value`."""
    return Enum(enum_cls, native_enum=False, values_callable=lambda cls: [e.value for e in cls])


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


# ---------------------------------------------------------------------------
# PostIMAP's tables
# ---------------------------------------------------------------------------


class KeyHolder(Base):
    """One row per person whose keys open accounts: which version of their key is the current one.

    PostIMAP's table."""

    __tablename__ = "key_holders"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    key_id: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )


class AccountKey(Base):
    """The keys of one mail, calendar or contacts account, each locked with its person's key.

    PostIMAP's table."""

    __tablename__ = "account_keys"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    dav_account_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    key_id: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    wrap_id: Mapped[str] = mapped_column(Text, nullable=False)
    wrapped: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    retired_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    resealed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )


class Account(HasConnection, Base):
    """One mailbox.

    PostIMAP's table."""

    __tablename__ = "accounts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    key_holder_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    name: Mapped[str] = mapped_column(Sealed("account.name"), nullable=False)
    connection: Mapped[Any] = mapped_column(Sealed("account.connection", "json"), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default=FetchedValue())
    state_error: Mapped[str | None] = mapped_column(
        Sealed("account.state_error"), nullable=True, server_default=FetchedValue()
    )
    state_error_class: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    capabilities: Mapped[Any | None] = mapped_column(
        Sealed("account.capabilities", "json"), nullable=True, server_default=FetchedValue()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )


class Folder(Base):
    """One folder of a mailbox.

    PostIMAP's table."""

    __tablename__ = "folders"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, server_default=FetchedValue())
    account_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    imap_name: Mapped[str] = mapped_column(
        Sealed("folder.imap_name", blind="imap_name_hash"), nullable=False
    )
    imap_name_hash: Mapped[bytes] = mapped_column(
        BlindIndex("folder.imap_name"), nullable=False, default=blind_of("imap_name")
    )
    display_name: Mapped[str | None] = mapped_column(Sealed("folder.display_name"), nullable=True)
    separator: Mapped[str | None] = mapped_column(
        String(1), nullable=True, server_default=FetchedValue()
    )
    mailbox_id: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    special_use: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    uidvalidity: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, server_default=FetchedValue()
    )
    uidnext: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, server_default=FetchedValue()
    )
    highestmodseq: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, server_default=FetchedValue()
    )
    total_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=FetchedValue())
    unread_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=FetchedValue()
    )
    subscribed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=FetchedValue())
    idle_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=FetchedValue()
    )
    idle_status: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    initial_sync_done: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=FetchedValue()
    )
    backfill_total: Mapped[int | None] = mapped_column(
        Integer, nullable=True, server_default=FetchedValue()
    )
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    sync_error: Mapped[str | None] = mapped_column(
        Sealed("folder.sync_error"), nullable=True, server_default=FetchedValue()
    )
    sync_error_class: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )


class Message(HasEnvelope, Base):
    """One message of a mailbox.

    PostIMAP's table."""

    __tablename__ = "messages"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, server_default=FetchedValue())
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, nullable=False, server_default=FetchedValue()
    )
    folder_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, nullable=False, server_default=FetchedValue()
    )
    imap_uid: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, server_default=FetchedValue()
    )
    thread_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, nullable=False, server_default=FetchedValue()
    )
    msg_key: Mapped[bytes] = mapped_column(
        HashBytes("message.msg_key"), nullable=False, server_default=FetchedValue()
    )
    message_id: Mapped[str | None] = mapped_column(
        Sealed("message.message_id", blind="message_id_hash"),
        nullable=True,
        server_default=FetchedValue(),
    )
    message_id_hash: Mapped[bytes | None] = mapped_column(
        BlindIndex("message.message_id"), nullable=True, default=blind_of("message_id")
    )
    in_reply_to: Mapped[str | None] = mapped_column(
        Sealed("message.in_reply_to"), nullable=True, server_default=FetchedValue()
    )
    msg_references: Mapped[Any | None] = mapped_column(
        "references",
        Sealed("message.references", "json"),
        nullable=True,
        server_default=FetchedValue(),
    )
    envelope: Mapped[Any] = mapped_column(
        Sealed("message.envelope", "json"), nullable=False, server_default=FetchedValue()
    )
    body_text: Mapped[str | None] = mapped_column(
        Sealed("message.body_text"), nullable=True, server_default=FetchedValue()
    )
    body_html: Mapped[str | None] = mapped_column(
        Sealed("message.body_html"), nullable=True, server_default=FetchedValue()
    )
    raw_headers: Mapped[Any | None] = mapped_column(
        Sealed("message.raw_headers", "json"), nullable=True, server_default=FetchedValue()
    )
    raw_source: Mapped[bytes | None] = mapped_column(
        Sealed("message.raw_source", "bytes"), nullable=True, server_default=FetchedValue()
    )
    raw_source_digest: Mapped[bytes | None] = mapped_column(
        ContentDigest("message.raw_source"), nullable=True, default=blind_of("raw_source")
    )
    received_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    arrived_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )
    size_bytes: Mapped[int | None] = mapped_column(
        Integer, nullable=True, server_default=FetchedValue()
    )
    modseq: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, server_default=FetchedValue()
    )
    is_truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=FetchedValue()
    )
    is_seen: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=FetchedValue())
    is_flagged: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=FetchedValue())
    is_answered: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=FetchedValue()
    )
    is_draft: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=FetchedValue())
    is_deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=FetchedValue())
    keywords: Mapped[Any | None] = mapped_column(
        Sealed("message.keywords", "json"), nullable=True, server_default=FetchedValue()
    )
    keywords_hashes: Mapped[list[bytes]] = mapped_column(
        BlindSet("message.keyword"), nullable=False, default=blind_set_of("keywords")
    )
    expunged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    removed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )


class Attachment(Base):
    """One attachment of a message.

    PostIMAP's table."""

    __tablename__ = "attachments"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, server_default=FetchedValue())
    message_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, nullable=False, server_default=FetchedValue()
    )
    filename: Mapped[str | None] = mapped_column(
        Sealed("attachment.filename"), nullable=True, server_default=FetchedValue()
    )
    content_type: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    content_id: Mapped[str | None] = mapped_column(
        Sealed("attachment.content_id"), nullable=True, server_default=FetchedValue()
    )
    is_inline: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=FetchedValue())
    size_bytes: Mapped[int | None] = mapped_column(
        Integer, nullable=True, server_default=FetchedValue()
    )
    data: Mapped[bytes | None] = mapped_column(
        Sealed("attachment.data", "bytes", compress=False),
        nullable=True,
        server_default=FetchedValue(),
    )
    data_digest: Mapped[bytes | None] = mapped_column(
        ContentDigest("attachment.data"), nullable=True, default=blind_of("data")
    )


class SyncState(Base):
    """How far the copy of one mailbox has come.

    PostIMAP's table."""

    __tablename__ = "sync_state"

    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=FetchedValue()
    )
    last_full_sync: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    last_incr_sync: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    sync_tier: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    folders_synced: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=FetchedValue()
    )
    folders_total: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=FetchedValue()
    )
    messages_synced: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=FetchedValue()
    )
    error_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=FetchedValue())
    last_error: Mapped[str | None] = mapped_column(
        Sealed("sync_state.last_error"), nullable=True, server_default=FetchedValue()
    )
    last_error_class: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )


class Outbox(HasDraft, Base):
    """Messages to send, drafts to save and messages to put back onto the server.

    PostIMAP's table."""

    __tablename__ = "outbox"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    draft: Mapped[Any | None] = mapped_column(Sealed("outbox.draft", "json"), nullable=True)
    raw_source: Mapped[bytes | None] = mapped_column(
        Sealed("message.raw_source", "bytes"), nullable=True
    )
    target_folder_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    internal_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    replaces_message_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=FetchedValue())
    error: Mapped[str | None] = mapped_column(
        Sealed("outbox.error"), nullable=True, server_default=FetchedValue()
    )
    error_class: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=FetchedValue())
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    next_retry_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )
    sent_message_id: Mapped[str | None] = mapped_column(
        Sealed("message.message_id"), nullable=True, server_default=FetchedValue()
    )
    sent_msg_key: Mapped[bytes | None] = mapped_column(
        HashBytes("message.msg_key"), nullable=True, server_default=FetchedValue()
    )
    sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    cleared_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )


class OutboxAttachment(HasFileMeta, Base):
    """Files of a message to send.

    PostIMAP's table."""

    __tablename__ = "outbox_attachments"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    outbox_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    meta: Mapped[Any] = mapped_column(Sealed("outbox_attachment.meta", "json"), nullable=False)
    data: Mapped[bytes] = mapped_column(
        Sealed("attachment.data", "bytes", compress=False), nullable=False
    )


class SyncNotification(Base):
    """Changes the mail server refused for good.

    PostIMAP's table."""

    __tablename__ = "sync_notifications"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, server_default=FetchedValue())
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, nullable=False, server_default=FetchedValue()
    )
    action: Mapped[str] = mapped_column(Text, nullable=False, server_default=FetchedValue())
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, nullable=True, server_default=FetchedValue()
    )
    folder_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, nullable=True, server_default=FetchedValue()
    )
    outbox_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, nullable=True, server_default=FetchedValue()
    )
    error: Mapped[str | None] = mapped_column(
        Sealed("sync_notification.error"), nullable=True, server_default=FetchedValue()
    )
    error_class: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    detail: Mapped[Any | None] = mapped_column(
        Sealed("sync_notification.detail", "json"), nullable=True, server_default=FetchedValue()
    )
    acknowledged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    reverted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )


class PostimapInfo(Base):
    """The version of this schema and of the running service.

    PostIMAP's table."""

    __tablename__ = "postimap_info"

    singleton: Mapped[bool] = mapped_column(
        Boolean, primary_key=True, server_default=FetchedValue()
    )
    contract_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=FetchedValue()
    )
    service_version: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=FetchedValue()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )


class DavAccount(HasDavConnection, Base):
    """One calendar and contacts account.

    PostIMAP's table."""

    __tablename__ = "dav_accounts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    key_holder_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    name: Mapped[str] = mapped_column(Sealed("dav_account.name"), nullable=False)
    connection: Mapped[Any] = mapped_column(
        Sealed("dav_account.connection", "json"), nullable=False
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default=FetchedValue())
    state_error: Mapped[str | None] = mapped_column(
        Sealed("dav_account.state_error"), nullable=True, server_default=FetchedValue()
    )
    state_error_class: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    error_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=FetchedValue())
    discovered: Mapped[Any | None] = mapped_column(
        Sealed("dav_account.discovered", "json"), nullable=True, server_default=FetchedValue()
    )
    has_calendars: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=FetchedValue()
    )
    has_addressbooks: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=FetchedValue()
    )
    last_polled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    waiting_since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )


class DavCollection(Base):
    """One calendar or address book.

    PostIMAP's table."""

    __tablename__ = "dav_collections"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    href: Mapped[str | None] = mapped_column(
        Sealed("dav_collection.href", blind="href_hash"),
        nullable=True,
        server_default=FetchedValue(),
    )
    href_hash: Mapped[bytes | None] = mapped_column(
        BlindIndex("dav_collection.href"), nullable=True, server_default=FetchedValue()
    )
    slug: Mapped[str] = mapped_column(Sealed("dav_collection.slug"), nullable=False)
    display_name: Mapped[str | None] = mapped_column(
        Sealed("dav_collection.display_name"), nullable=True
    )
    color: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str | None] = mapped_column(
        Sealed("dav_collection.description"), nullable=True
    )
    supported_components: Mapped[list[str] | None] = mapped_column(
        ARRAY(Text), nullable=True, server_default=FetchedValue()
    )
    read_only: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=FetchedValue())
    sync_tier: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    sync_token: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    ctag: Mapped[str | None] = mapped_column(Text, nullable=True, server_default=FetchedValue())
    initial_sync_done: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=FetchedValue()
    )
    backfill_total: Mapped[int | None] = mapped_column(
        Integer, nullable=True, server_default=FetchedValue()
    )
    total_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=FetchedValue())
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    last_full_reconcile_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    sync_error: Mapped[str | None] = mapped_column(
        Sealed("dav_collection.sync_error"), nullable=True, server_default=FetchedValue()
    )
    sync_error_class: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )

    @property
    def supports_vevent(self) -> bool:
        """Whether it can hold an event at all: a to-do-only calendar
        (Nextcloud's task lists) reports `['VTODO']`. True when the server
        names nothing, so that a real calendar is never hidden."""
        return not self.supported_components or "VEVENT" in self.supported_components


class DavObject(HasDavEnvelope, Base):
    """One event, task, journal entry or contact.

    PostIMAP's table."""

    __tablename__ = "dav_objects"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    collection_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False, server_default=FetchedValue())
    href: Mapped[str | None] = mapped_column(
        Sealed("dav_object.href", blind="href_hash"), nullable=True, server_default=FetchedValue()
    )
    href_hash: Mapped[bytes | None] = mapped_column(
        BlindIndex("dav_object.href"), nullable=True, server_default=FetchedValue()
    )
    etag: Mapped[str | None] = mapped_column(Text, nullable=True, server_default=FetchedValue())
    data: Mapped[str] = mapped_column(Sealed("dav_object.data"), nullable=False)
    data_digest: Mapped[bytes] = mapped_column(
        ContentDigest("dav_object.data"), nullable=False, default=blind_of("data")
    )
    uid_hash: Mapped[bytes | None] = mapped_column(
        HashBytes("dav_object.uid"), nullable=True, server_default=FetchedValue()
    )
    envelope: Mapped[Any | None] = mapped_column(
        Sealed("dav_object.envelope", "json"), nullable=True, server_default=FetchedValue()
    )
    component: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    dtstart: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    dtend: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    all_day: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=FetchedValue())
    is_recurring: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=FetchedValue()
    )
    has_exceptions: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=FetchedValue()
    )
    is_group: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=FetchedValue())
    status: Mapped[str | None] = mapped_column(Text, nullable=True, server_default=FetchedValue())
    sequence: Mapped[int | None] = mapped_column(
        Integer, nullable=True, server_default=FetchedValue()
    )
    last_modified: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    size_bytes: Mapped[int | None] = mapped_column(
        Integer, nullable=True, server_default=FetchedValue()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )


class DavNotification(Base):
    """Changes the calendar and contacts server refused for good.

    PostIMAP's table."""

    __tablename__ = "dav_notifications"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, server_default=FetchedValue())
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, nullable=False, server_default=FetchedValue()
    )
    action: Mapped[str] = mapped_column(Text, nullable=False, server_default=FetchedValue())
    collection_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, nullable=True, server_default=FetchedValue()
    )
    object_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, nullable=True, server_default=FetchedValue()
    )
    error: Mapped[str | None] = mapped_column(
        Sealed("dav_notification.error"), nullable=True, server_default=FetchedValue()
    )
    error_class: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    detail: Mapped[Any | None] = mapped_column(
        Sealed("dav_notification.detail", "json"), nullable=True, server_default=FetchedValue()
    )
    acknowledged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    reverted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )


class SignInProbe(Base):
    """A test of a server address and password before an account is created.

    PostIMAP's table."""

    __tablename__ = "sign_in_probes"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    key_holder_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    key_id: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    wrap_id: Mapped[str] = mapped_column(Text, nullable=False)
    wrapped: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    request: Mapped[Any | None] = mapped_column(Sealed("probe.request", "json"), nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=FetchedValue())
    imap_result: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    imap_error: Mapped[str | None] = mapped_column(
        Sealed("probe.error"), nullable=True, server_default=FetchedValue()
    )
    imap_error_class: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    smtp_result: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    smtp_error: Mapped[str | None] = mapped_column(
        Sealed("probe.error"), nullable=True, server_default=FetchedValue()
    )
    smtp_error_class: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    dav_result: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    dav_error: Mapped[str | None] = mapped_column(
        Sealed("probe.error"), nullable=True, server_default=FetchedValue()
    )
    dav_error_class: Mapped[str | None] = mapped_column(
        Text, nullable=True, server_default=FetchedValue()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )


class JournalLine(Base):
    """One line per change, saying that something changed and never what.

    PostIMAP's table."""

    __tablename__ = "journal"

    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True, server_default=FetchedValue())
    xid: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=FetchedValue())
    tag: Mapped[int] = mapped_column(Integer, nullable=False, server_default=FetchedValue())
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, nullable=False, server_default=FetchedValue()
    )
    type: Mapped[str] = mapped_column(Text, nullable=False, server_default=FetchedValue())
    op: Mapped[str] = mapped_column(Text, nullable=False, server_default=FetchedValue())
    row_id: Mapped[str] = mapped_column(Text, nullable=False, server_default=FetchedValue())
    container_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, nullable=True, server_default=FetchedValue()
    )
    old_container_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, nullable=True, server_default=FetchedValue()
    )
    msg_key: Mapped[bytes | None] = mapped_column(
        HashBytes("message.msg_key"), nullable=True, server_default=FetchedValue()
    )
    changed: Mapped[list[str] | None] = mapped_column(
        ARRAY(Text), nullable=True, server_default=FetchedValue()
    )
    origin: Mapped[str] = mapped_column(Text, nullable=False, server_default=FetchedValue())
    replay: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=FetchedValue())


class JournalFloor(Base):
    """How far the journal of one account has been cleared of old lines.

    PostIMAP's table."""

    __tablename__ = "journal_floors"

    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=FetchedValue()
    )
    xid: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=FetchedValue())
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=FetchedValue())


# ---------------------------------------------------------------------------
# Owned tables
# ---------------------------------------------------------------------------

_ID = "A random id. It names the row and says nothing about what is in it."
_WHOSE = "Whose row this is."
_ACCOUNT = "Which mail account it belongs to."
_MESSAGE = "Which message it is about. The id names a row, nothing in it."
_FOLDER = "Which folder it is about. The id names a row, nothing in it."
_CREATED = "When the row was written."
_UPDATED = "When the row last changed."
_MSG_KEY = "message.msg_key"
_MODEL = "Which AI model was used."

# Sealed with the person's own key: what only this server reads.
_mine = partial(Sealed, keyed_by="person")
_mine_hash = partial(BlindIndex, keyed_by="person")


def _col(
    kind: TypeEngine[Any] | type[TypeEngine[Any]], reason: str, **options: Any
) -> MappedColumn[Any]:
    """A column stored as it is, with why it has to be. A plain default is the
    database's too, so that an INSERT written as SQL need not repeat it."""
    default = options.get("default")
    if isinstance(default, (bool, int, str)):
        options.setdefault(
            "server_default", str(default).lower() if isinstance(default, bool) else str(default)
        )
    return mapped_column(kind, info=readable(reason), **options)


def _id() -> MappedColumn[Any]:
    return _col(Uuid, _ID, primary_key=True, default=uuid.uuid4)


def _owner(*, primary_key: bool = False) -> MappedColumn[Any]:
    """The person a row belongs to; the row goes when the person is removed."""
    return mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        primary_key=primary_key,
        index=not primary_key,
        info=readable(_WHOSE),
    )


def _account(**options: Any) -> MappedColumn[Any]:
    return _col(Uuid, _ACCOUNT, **{"nullable": False, **options})


def _msg_key(**options: Any) -> MappedColumn[Any]:
    """The message's durable key, as the sync service computed it."""
    return mapped_column(HashBytes(_MSG_KEY), **{"nullable": False, **options})


def _created() -> MappedColumn[Any]:
    return _col(
        DateTime(timezone=True),
        _CREATED,
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )


def _updated() -> MappedColumn[Any]:
    return _col(
        DateTime(timezone=True),
        _UPDATED,
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
    )


def _when(reason: str, **options: Any) -> MappedColumn[Any]:
    return _col(DateTime(timezone=True), reason, **{"nullable": True, **options})


def _flag(reason: str, default: bool) -> MappedColumn[Any]:
    return _col(
        Boolean,
        reason,
        nullable=False,
        default=default,
        server_default=text("true" if default else "false"),
    )


def _error_class_check(table: str, column: str = "error_class") -> CheckConstraint:
    """An error class is a short code, never a sentence: the text is sealed."""
    return CheckConstraint(
        f"{column} IS NULL OR {column} ~ '^[a-z0-9_]{{1,40}}$'", name=f"ck_{table}_{column}"
    )


def _file_type(table: str) -> CheckConstraint:
    """A kind of file is a media type without parameters, never a text a
    sender wrote. PostIMAP keeps the same form in `attachments`."""
    return CheckConstraint(
        "content_type = '' OR "
        "content_type ~ '^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$'",
        name=f"ck_{table}_content_type",
    )


class _Queue:
    """What `queue/work_queue.py` needs on a table whose rows are work."""

    status: Mapped[str] = _col(
        Text,
        "Whether the work is waiting, claimed, done, skipped or given up.",
        nullable=False,
        default="pending",
    )
    priority: Mapped[int] = _col(Integer, "Which work is done first.", nullable=False, default=100)
    next_attempt_at: Mapped[datetime] = _col(
        DateTime(timezone=True),
        "When it is tried next.",
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )
    attempts: Mapped[int] = _col(Integer, "How often it was tried.", nullable=False, default=0)
    claimed_by: Mapped[str | None] = _col(
        Text, "Which worker process has it: a name the server makes up at start.", nullable=True
    )
    claimed_at: Mapped[datetime | None] = _when("When a worker took it.")
    lease_expires_at: Mapped[datetime | None] = _when(
        "Until when that worker may keep it before another takes over."
    )
    last_error: Mapped[str | None] = mapped_column(_mine("queue.last_error"), nullable=True)
    error_class: Mapped[str | None] = _col(
        Text,
        "The kind of failure, as a short code, so that whoever runs the server can see "
        "what is wrong without reading the error text.",
        nullable=True,
    )
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


# --- people, sign-in, keys ---------------------------------------------------


class User(Base):
    """A person (or a machine acting as one) using this instance."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = _id()
    email: Mapped[str | None] = _col(
        Text,
        "The address the person signs in with. Whoever runs the server manages people by it.",
        nullable=True,
    )
    display_name: Mapped[str] = _col(
        Text,
        "The person's name, as the sign-in service reports it. Whoever runs the server "
        "manages people by it.",
        nullable=False,
    )
    role: Mapped[str] = _col(
        Text,
        "Whether the person may manage this server.",
        nullable=False,
        default="user",
        server_default="user",
    )
    disabled: Mapped[bool] = _flag("Whether the person may sign in.", False)
    content_version: Mapped[int] = _col(
        Integer,
        "Which format this person's stored content has. A new release brings it up to "
        "date the next time the person is unlocked.",
        nullable=False,
    )
    created_at: Mapped[datetime] = _created()
    last_seen_at: Mapped[datetime | None] = _when("When the person last used the server.")
    last_open_at: Mapped[datetime | None] = _when(
        "When the person's mail was last open on the server, to the minute. After an outage "
        "their devices say from it since when they are catching up."
    )
    parked_for: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        info=readable(
            "Set on a mailbox its person set aside when they started over: whose it is now."
        ),
    )
    parked_at: Mapped[datetime | None] = _when("When the mailbox was set aside.")
    parked_account_ids: Mapped[list[uuid.UUID] | None] = _col(
        ARRAY(Uuid),
        "Which mail and calendar accounts were in use when the mailbox was set aside, by id. "
        "They are switched on again when it is brought back.",
        nullable=True,
    )
    asked_to_open_at: Mapped[datetime | None] = _when(
        "When the person was asked by a notification to open the app, because the server is "
        "waiting for one of their devices. Empty once it has their keys again."
    )
    assistant_enabled: Mapped[bool] = _flag("Whether the person may use the assistant.", True)
    assistant_monthly_allowance_tokens: Mapped[int | None] = _col(
        BigInteger, "How much the person's assistant may use per month.", nullable=True
    )
    # Left out of a loaded row: people are managed by somebody without their keys.
    assistant_api_key: Mapped[str | None] = mapped_column(
        _mine("user.assistant_api_key"), nullable=True, deferred=True, deferred_raiseload=True
    )

    __table_args__ = (CheckConstraint("role IN ('admin', 'user')", name="ck_users_role"),)


class UserIdentity(Base):
    """One token subject (`sub` claim), the user it signs in as, and what it
    may do there."""

    __tablename__ = "user_identities"

    subject: Mapped[str] = _col(
        Text, "The id the sign-in service gives a person or an access key.", primary_key=True
    )
    user_id: Mapped[uuid.UUID] = _owner()
    label: Mapped[str | None] = mapped_column(_mine("user_identity.label"), nullable=True)
    access: Mapped[str] = _col(
        Text,
        "Whether it reaches everything of the person or only what was granted.",
        nullable=False,
        default="full",
        server_default="full",
    )
    scopes: Mapped[list[str]] = _col(
        ARRAY(Text),
        "What an access key may do: read or write calendars, contacts.",
        nullable=False,
        default=list,
        server_default="{}",
    )
    calendar_write_ids: Mapped[list[uuid.UUID] | None] = _col(
        ARRAY(Uuid), "Which calendars an access key may write, by id.", nullable=True
    )
    addressbook_write_ids: Mapped[list[uuid.UUID] | None] = _col(
        ARRAY(Uuid), "Which address books an access key may write, by id.", nullable=True
    )
    created_at: Mapped[datetime] = _created()

    __table_args__ = (
        CheckConstraint("access IN ('full', 'scoped')", name="ck_user_identities_access"),
        CheckConstraint(
            "access = 'scoped' OR (scopes = '{}' AND calendar_write_ids IS NULL "
            "AND addressbook_write_ids IS NULL)",
            name="ck_user_identities_full_has_no_grant",
        ),
    )


class AccessKeyEvent(Base):
    """One entry of an access key's audit trail: it was created, changed,
    revoked, or refused something. `subject` names no foreign key, so the
    history of a removed key stays; the row goes with its user."""

    __tablename__ = "access_key_events"

    id: Mapped[uuid.UUID] = _id()
    subject: Mapped[str] = _col(Text, "Which access key, by its id.", nullable=False)
    user_id: Mapped[uuid.UUID] = _owner()
    kind: Mapped[str] = _col(
        Text, "Whether the key was created, changed, revoked or refused something.", nullable=False
    )
    actor_user_id: Mapped[uuid.UUID | None] = _col(Uuid, "Who did it.", nullable=True)
    detail: Mapped[dict[str, Any] | None] = mapped_column(
        _mine("access_key_event.detail", "json"), nullable=True
    )
    at: Mapped[datetime] = _created()

    __table_args__ = (
        CheckConstraint(
            "kind IN ('created', 'changed', 'revoked', 'refused')", name="ck_access_key_events_kind"
        ),
        Index("ix_access_key_events_subject_at", "subject", "at"),
    )


class SignIn(Base):
    """One signed-in phone, browser or machine client, and whether it may
    still be used. A row is revoked, never deleted while its user exists:
    deleting it would let the same phone or key back in."""

    __tablename__ = "sign_ins"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    kind: Mapped[str] = _col(Text, "Phone, browser or machine.", nullable=False)
    handle: Mapped[str] = _col(
        Text, "The id the sign-in service gives this session.", nullable=False
    )
    subject: Mapped[str] = _col(
        Text, "The id the sign-in service gives the person or access key.", nullable=False
    )
    name: Mapped[str | None] = mapped_column(_mine("sign_in.name"), nullable=True)
    first_seen_at: Mapped[datetime] = _created()
    last_seen_at: Mapped[datetime] = _col(
        DateTime(timezone=True),
        "When it was last used.",
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )
    revoked_at: Mapped[datetime | None] = _when("When it was signed out for good.")

    __table_args__ = (
        CheckConstraint("kind IN ('phone', 'browser', 'machine')", name="ck_sign_ins_kind"),
        UniqueConstraint("kind", "handle", name="uq_sign_ins_kind_handle"),
    )


class PersonKey(Base):
    """A key of one person, encrypted with the person's key: the `seal` key
    encrypts what only this server reads and is named by `key_id` in every
    value; the `lookup` key makes hashes and is never replaced. Changing all
    locks retires the seal key and adds a new one; rows are re-sealed in the
    background, and the retired row is deleted when no value names it."""

    __tablename__ = "person_keys"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    purpose: Mapped[str] = _col(
        Text,
        "Whether the key encrypts content or makes the fingerprints used for look-ups.",
        nullable=False,
    )
    key_id: Mapped[bytes | None] = _col(
        LargeBinary,
        "A random name every encrypted value carries, saying which key opens it.",
        nullable=True,
    )
    wrap_id: Mapped[str] = _col(
        Text,
        "The name under which the key was locked; built from ids.",
        nullable=False,
        unique=True,
    )
    wrapped: Mapped[bytes] = mapped_column(
        LargeBinary,
        nullable=False,
        info=wrapped("The key itself, encrypted with the person's key."),
    )
    retired_at: Mapped[datetime | None] = _when("When a newer key took over for new content.")
    created_at: Mapped[datetime] = _created()

    __table_args__ = (
        CheckConstraint("purpose IN ('seal', 'lookup')", name="ck_person_keys_purpose"),
        CheckConstraint(
            "(purpose = 'seal') = (key_id IS NOT NULL AND octet_length(key_id) = 8)",
            name="ck_person_keys_key_id",
        ),
        CheckConstraint("purpose = 'seal' OR retired_at IS NULL", name="ck_person_keys_retired"),
        Index(
            "uq_person_keys_current",
            "user_id",
            "purpose",
            unique=True,
            postgresql_where=text("retired_at IS NULL"),
        ),
        Index(
            "uq_person_keys_key_id",
            "key_id",
            unique=True,
            postgresql_where=text("key_id IS NOT NULL"),
        ),
    )


class Opener(Base):
    """One way in for a person: a phone, a browser, the Mail Key, an agent's
    key, or the custody opener the server keeps for somebody who has not set
    up a device yet. `public`, `sealed` and `tag` are the entry the key service
    made and gets back unchanged: it refuses one that was altered or inserted
    in the database. Which version of the person's key it goes with is
    PostIMAP's `key_holders` row of the person."""

    __tablename__ = "openers"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    kind: Mapped[str] = _col(
        Text, "Phone, browser, Mail Key, agent, or kept by the server.", nullable=False
    )
    label: Mapped[str | None] = mapped_column(_mine("opener.label"), nullable=True)
    public: Mapped[bytes] = _col(
        LargeBinary,
        "The public half of its key pair, to which the person's key is encrypted anew "
        "whenever that key changes.",
        nullable=False,
    )
    sealed: Mapped[bytes] = mapped_column(
        LargeBinary,
        nullable=False,
        info=wrapped(
            "The person's key, encrypted to this way in. It opens only with the secret the "
            "device, the Mail Key or the agent holds."
        ),
    )
    tag: Mapped[bytes] = _col(
        LargeBinary,
        "A check value made with the person's key, so that a way in inserted or changed in "
        "the database is refused.",
        nullable=False,
    )
    sign_in_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sign_ins.id", ondelete="SET NULL"),
        nullable=True,
        info=readable("Which signed-in device it is."),
    )
    held_secret: Mapped[bytes | None] = mapped_column(
        LargeBinary,
        nullable=True,
        info=instance_key(
            "The secret of a custody opener. While it exists, whoever runs the server can open "
            "this person's mail; it is removed once the person has two ways in of their own."
        ),
    )
    proven_at: Mapped[datetime | None] = _when("When it last showed that it still opens.")
    last_used_at: Mapped[datetime | None] = _when("When it was last used.")
    expires_at: Mapped[datetime | None] = _when("When a visit on a borrowed computer ends.")
    created_at: Mapped[datetime] = _created()

    __table_args__ = (
        CheckConstraint(
            "kind IN ('phone', 'browser', 'mail_key', 'agent', 'custody')", name="ck_openers_kind"
        ),
        CheckConstraint(
            "(kind = 'custody') = (held_secret IS NOT NULL)", name="ck_openers_held_secret"
        ),
    )


class DeviceSession(Base):
    """What a device or an agent presents with every request beside its
    sign-in, issued when its way in showed its secret. It ends with its opener.
    An agent key that cannot unlock is a session without one."""

    __tablename__ = "device_sessions"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    opener_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("openers.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
        info=readable("Which way in it belongs to."),
    )
    access_subject: Mapped[str | None] = _col(
        Text,
        "Which access key an agent's session goes with, by the id the sign-in service gives "
        "it. It works with that sign-in only.",
        nullable=True,
    )
    token_hash: Mapped[bytes] = _col(
        LargeBinary,
        "A fingerprint of the random token the device holds. The token cannot be "
        "worked out from it.",
        nullable=False,
        unique=True,
    )
    tag: Mapped[bytes] = _col(
        LargeBinary,
        "A check value made with the person's key, so that a session inserted in "
        "the database is refused.",
        nullable=False,
    )
    created_at: Mapped[datetime] = _created()
    last_seen_at: Mapped[datetime | None] = _when("When it was last used.")
    expires_at: Mapped[datetime | None] = _when("When a visit on a borrowed computer ends.")
    ended_at: Mapped[datetime | None] = _when("When it was signed out.")


class DeviceApproval(Base):
    """A new device waiting for one that is already set up to let it in. The
    row is removed once it was decided or has expired."""

    __tablename__ = "device_approvals"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    sign_in_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sign_ins.id", ondelete="CASCADE"),
        nullable=True,
        info=readable("Which signed-in device asks."),
    )
    kind: Mapped[str] = _col(Text, "Phone or browser.", nullable=False)
    label: Mapped[bytes | None] = mapped_column(
        LargeBinary,
        nullable=True,
        info=instance_key(
            "What the new device calls itself. The person may be locked when it asks, so "
            "their own key cannot seal it."
        ),
    )
    is_visit: Mapped[bool] = _flag(
        "Whether it is a borrowed computer that is let in only for this visit.", False
    )
    digits: Mapped[str] = _col(
        Text,
        "The two digits the new device shows, which the person types on the other one. They "
        "tell two waiting devices apart and open nothing.",
        nullable=False,
    )
    copy: Mapped[str] = _col(
        Text, "Which running copy of the key service the secret was sealed to.", nullable=False
    )
    secret: Mapped[bytes] = mapped_column(
        LargeBinary,
        nullable=False,
        info=wrapped(
            "The secret the new device made for itself, encrypted to a key that exists only in "
            "the memory of the key service."
        ),
    )
    is_classic: Mapped[bool] = _flag(
        "Whether the secret was sealed in the form for phones without post-quantum "
        "encryption.",
        False,
    )
    state: Mapped[str] = _col(
        Text,
        "Whether it waits, was let in or was refused.",
        nullable=False,
        default="waiting",
        server_default="waiting",
    )
    wrong_digits: Mapped[int] = _col(
        Integer,
        "How often other digits were typed; it is refused after a few.",
        nullable=False,
        default=0,
        server_default="0",
    )
    created_at: Mapped[datetime] = _created()
    expires_at: Mapped[datetime] = _col(
        DateTime(timezone=True), "Until when it can be decided.", nullable=False
    )

    __table_args__ = (
        CheckConstraint("kind IN ('phone', 'browser')", name="ck_device_approvals_kind"),
        CheckConstraint(
            "state IN ('waiting', 'approved', 'refused')", name="ck_device_approvals_state"
        ),
        CheckConstraint("digits ~ '^[0-9]{2}$'", name="ck_device_approvals_digits"),
    )


class ProviderAgreement(Base):
    """What a person said when they were asked whether their mail may be sent
    to an AI provider's address (settings/agreements.py). The row alone says
    that they answered; the answer is sealed and names its address, so that
    nobody can write or copy one for them in the database."""

    __tablename__ = "provider_agreements"

    user_id: Mapped[uuid.UUID] = _owner(primary_key=True)
    address: Mapped[str] = _col(
        Text,
        "The provider's address, as whoever runs the server configured it.",
        primary_key=True,
    )
    answer: Mapped[dict[str, Any]] = mapped_column(
        _mine("provider_agreement.answer", "json"), nullable=False
    )
    answered_at: Mapped[datetime] = _col(
        DateTime(timezone=True), "When the person answered.", nullable=False,
        server_default=text("now()"),
    )


class UnlockEvent(Base):
    """One time a person's keys came back to the server: after everything
    was down, when a device was set up, or as a drill. An entry stays when
    its opener is removed."""

    __tablename__ = "unlock_history"

    id: Mapped[int] = _col(BigInteger, "A running number.", primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = _owner()
    at: Mapped[datetime] = _created()
    opener_id: Mapped[uuid.UUID | None] = _col(Uuid, "Which way in did it.", nullable=True)
    opener_kind: Mapped[str] = _col(
        Text, "Phone, browser, Mail Key, agent, or kept by the server.", nullable=False
    )
    cause: Mapped[str] = _col(
        Text,
        "Why it was needed: the server had lost the keys, a device was set up, or a drill.",
        nullable=False,
    )
    locked_since: Mapped[datetime | None] = _when(
        "Since when the server had been without the keys."
    )

    __table_args__ = (
        CheckConstraint(
            "cause IN ('cold_start', 'enrolment', 'drill')", name="ck_unlock_history_cause"
        ),
    )


class AccountOwner(Base):
    """Which user owns a mail account. Written in the same transaction as
    the account itself."""

    __tablename__ = "account_owners"

    account_id: Mapped[uuid.UUID] = _account(primary_key=True)
    user_id: Mapped[uuid.UUID] = _owner()


class DavAccountOwner(Base):
    """Which user owns a CalDAV/CardDAV account -- AccountOwner's twin."""

    __tablename__ = "dav_account_owners"

    dav_account_id: Mapped[uuid.UUID] = _col(
        Uuid, "Which calendar and contacts account.", primary_key=True
    )
    user_id: Mapped[uuid.UUID] = _owner()


class JournalCursor(Base):
    """How far one reader of PostIMAP's journal has come for one account
    (mail or DAV): the position of the last line handled, and that line's
    tag."""

    __tablename__ = "journal_cursors"

    consumer: Mapped[str] = _col(
        Text,
        "Which part of the server reads: alerts, invitations, embeddings, pipeline, orders.",
        primary_key=True,
    )
    account_id: Mapped[uuid.UUID] = _col(Uuid, "Which account's changes.", primary_key=True)
    user_id: Mapped[uuid.UUID] = _owner()
    xid: Mapped[int] = _col(BigInteger, "Position of the last change handled.", nullable=False)
    seq: Mapped[int] = _col(BigInteger, "Position of the last change handled.", nullable=False)
    tag: Mapped[int | None] = _col(
        Integer,
        "A random number of that line, by which the position is recognised after the "
        "database was restored.",
        nullable=True,
    )
    updated_at: Mapped[datetime] = _updated()


# --- settings and preferences --------------------------------------------------


class UserSetting(Base):
    """One user's own values of one settings category -- the per-user
    counterpart of Setting, holding only the keys a user may set."""

    __tablename__ = "user_settings"

    user_id: Mapped[uuid.UUID] = _owner(primary_key=True)
    category: Mapped[str] = _col(
        String(100), "Which group of settings: mail, calendar, orders.", primary_key=True
    )
    data: Mapped[dict[str, Any]] = mapped_column(_mine("user_setting.data", "json"), nullable=False)
    updated_at: Mapped[datetime] = _updated()


class Setting(Base):
    """A setting of the instance, by category: what whoever runs the server
    configures for everybody. Nothing of a person's is stored here."""

    __tablename__ = "settings"

    category: Mapped[str] = _col(String(100), "Which group of settings.", primary_key=True)
    data: Mapped[dict[str, Any]] = _col(
        JSONB,
        "The operator's own configuration: models, provider addresses, queue sizes.",
        nullable=False,
        default=dict,
    )
    updated_at: Mapped[datetime] = _updated()


class ProviderCredential(Base):
    """The instance's API key for one AI provider."""

    __tablename__ = "provider_credentials"

    provider: Mapped[str] = _col(String(50), "Which AI provider.", primary_key=True)
    encrypted_key: Mapped[bytes] = mapped_column(
        LargeBinary, nullable=False, info=instance_key("The operator's API key for it.")
    )
    updated_at: Mapped[datetime] = _updated()


class AccountPrefs(Base):
    """Per-account MailVerdict preferences (not in PostIMAP)."""

    __tablename__ = "account_prefs"

    account_id: Mapped[uuid.UUID] = _account(primary_key=True)
    user_id: Mapped[uuid.UUID] = _owner()
    emoji: Mapped[str | None] = mapped_column(_mine("account_prefs.emoji"), nullable=True)
    spam_enabled: Mapped[bool] = _flag("Whether new mail is checked for spam.", False)
    folder_order: Mapped[list[Any] | None] = _col(
        JSONB, "The order the folders are shown in, as a list of folder ids.", nullable=True
    )
    trash_retention_days: Mapped[int | None] = _col(
        Integer, "After how many days the trash is emptied.", nullable=True
    )
    junk_retention_days: Mapped[int | None] = _col(
        Integer, "After how many days junk is removed.", nullable=True
    )
    orders_enabled: Mapped[bool] = _flag("Whether orders and tickets are collected.", False)
    glacier_enabled: Mapped[bool] = _flag(
        "Whether old mail may be moved off the mail server.", False
    )
    glacier_folder_id: Mapped[uuid.UUID | None] = _col(
        Uuid, "Which folder shows the mail moved off the server.", nullable=True, unique=True
    )
    glacier_auto_days: Mapped[int | None] = _col(
        Integer, "After how many days mail is moved off the server.", nullable=True
    )
    glacier_sweep_last_refusal: Mapped[str | None] = mapped_column(
        _mine("account_prefs.glacier_sweep_last_refusal"), nullable=True
    )

    # A period of nothing would empty a folder as mail arrives in it.
    __table_args__ = (
        CheckConstraint(
            "trash_retention_days >= 1", name="ck_account_prefs_trash_retention_days_min"
        ),
        CheckConstraint(
            "junk_retention_days >= 1", name="ck_account_prefs_junk_retention_days_min"
        ),
        CheckConstraint("glacier_auto_days >= 1", name="ck_account_prefs_glacier_auto_days_min"),
    )


class FolderPrefs(Base):
    """Per-folder MailVerdict UI preferences (not in PostIMAP)."""

    __tablename__ = "folder_prefs"

    folder_id: Mapped[uuid.UUID] = _col(Uuid, _FOLDER, primary_key=True)
    user_id: Mapped[uuid.UUID] = _owner()
    account_id: Mapped[uuid.UUID] = _account(index=True)
    is_visible: Mapped[bool] = _flag("Whether the folder is shown.", True)
    display_name: Mapped[str | None] = mapped_column(
        _mine("folder_prefs.display_name"), nullable=True
    )
    special_use_override: Mapped[str | None] = _col(
        Text,
        "A role the person gave the folder (inbox, archive, ...), where the mail server "
        "names none or another. Filing asks the database for it.",
        nullable=True,
    )
    pipeline_enabled: Mapped[bool | None] = _col(
        Boolean, "Whether mail in this folder is checked and filed automatically.", nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            "special_use_override IN ('inbox', 'sent', 'drafts', 'trash', 'junk', 'archive', "
            "'all', 'flagged', 'none')",
            name="ck_folder_prefs_special_use_override",
        ),
    )


class UnifiedView(Base):
    """A merged mail view across folders of any account. Which folders it
    shows is unified_view_folders; one folder may belong to several views."""

    __tablename__ = "unified_views"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    name: Mapped[str] = mapped_column(_mine("unified_view.name", blind="name_hash"), nullable=False)
    name_hash: Mapped[bytes] = mapped_column(
        _mine_hash("unified_view.name"), nullable=False, default=blind_of("name")
    )
    emoji: Mapped[str | None] = mapped_column(_mine("unified_view.emoji"), nullable=True)
    position: Mapped[int] = _col(Integer, "Where it stands in the list.", nullable=False, default=0)

    __table_args__ = (UniqueConstraint("user_id", "name_hash", name="uq_unified_views_user_name"),)


class UnifiedViewFolder(Base):
    """One folder's membership in one unified view. A membership naming a
    deleted folder simply never joins."""

    __tablename__ = "unified_view_folders"

    view_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("unified_views.id", ondelete="CASCADE"),
        primary_key=True,
        info=readable("Which view."),
    )
    folder_id: Mapped[uuid.UUID] = _col(Uuid, _FOLDER, primary_key=True, index=True)


class Identity(Base):
    """An address a mail account may send as -- an alias."""

    __tablename__ = "identities"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    account_id: Mapped[uuid.UUID] = _account(index=True)
    email: Mapped[str] = mapped_column(_mine("identity.email"), nullable=False)
    email_hash: Mapped[bytes] = mapped_column(
        _mine_hash("identity.email"), nullable=False, default=blind_of_folded("email")
    )
    display_name: Mapped[str | None] = mapped_column(_mine("identity.display_name"), nullable=True)
    is_default: Mapped[bool] = _flag("Whether new mail is written from this address.", False)
    created_at: Mapped[datetime] = _created()

    __table_args__ = (
        Index("uq_identities_account_email", "account_id", "email_hash", unique=True),
        Index(
            "uq_identities_default",
            "account_id",
            unique=True,
            postgresql_where=text("is_default"),
        ),
    )

    @validates("email")
    def _hash_email(self, _key: str, email: str) -> str:
        """Keep the hash on the address it stands for when that changes."""
        self.email_hash = email.lower()  # type: ignore[assignment]  # hashed as it is bound
        return email


class ImageException(Base):
    """A sender or domain whose remote images an account loads."""

    __tablename__ = "image_exceptions"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    account_id: Mapped[uuid.UUID] = _account(index=True)
    exception_type: Mapped[ImageExceptionType] = _col(
        _value_enum(ImageExceptionType),
        "Whether it names one sender or a whole domain.",
        nullable=False,
    )
    value: Mapped[str] = mapped_column(_mine("image_exception.value"), nullable=False)
    value_hash: Mapped[bytes] = mapped_column(
        _mine_hash("image_exception.value"), nullable=False, default=blind_of("value")
    )
    created_at: Mapped[datetime] = _created()

    __table_args__ = (
        UniqueConstraint("account_id", "exception_type", "value_hash", name="uq_image_exception"),
    )


# --- archived mail, retention ----------------------------------------------------


class GlacierMessage(HasEnvelope, Base):
    """A message that has left the mail server for good and lives on only
    here. It has every column of `messages`, the sealed ones under the same
    domains and the account's key, so a copy is made in SQL without opening
    anything and both tables can be listed as one; before the original is
    removed, the copy is opened and its digest computed again."""

    __tablename__ = "glacier_messages"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    account_id: Mapped[uuid.UUID] = _account()
    folder_id: Mapped[uuid.UUID] = _col(Uuid, "Which folder shows it.", nullable=False)
    imap_uid: Mapped[int | None] = _col(
        BigInteger, "The number the mail server gave the message in its folder.", nullable=True
    )
    thread_id: Mapped[uuid.UUID] = _col(
        Uuid, "A random id shared by the messages of one conversation.", nullable=False
    )
    msg_key: Mapped[bytes] = _msg_key()
    message_id: Mapped[str | None] = mapped_column(
        Sealed("message.message_id", blind="message_id_hash"), nullable=True
    )
    message_id_hash: Mapped[bytes | None] = mapped_column(
        BlindIndex("message.message_id"), nullable=True, default=blind_of("message_id")
    )
    in_reply_to: Mapped[str | None] = mapped_column(Sealed("message.in_reply_to"), nullable=True)
    msg_references: Mapped[list[str] | None] = mapped_column(
        "references", Sealed("message.references", "json"), nullable=True
    )
    envelope: Mapped[dict[str, Any]] = mapped_column(
        Sealed("message.envelope", "json"), nullable=False
    )
    body_text: Mapped[str | None] = mapped_column(Sealed("message.body_text"), nullable=True)
    body_html: Mapped[str | None] = mapped_column(Sealed("message.body_html"), nullable=True)
    raw_headers: Mapped[dict[str, Any] | None] = mapped_column(
        Sealed("message.raw_headers", "json"), nullable=True
    )
    raw_source: Mapped[bytes | None] = mapped_column(
        Sealed("message.raw_source", "bytes"), nullable=True
    )
    raw_source_digest: Mapped[bytes | None] = mapped_column(
        ContentDigest("message.raw_source"), nullable=True, default=blind_of("raw_source")
    )
    keywords: Mapped[list[str] | None] = mapped_column(
        Sealed("message.keywords", "json"), nullable=True
    )
    keywords_hashes: Mapped[list[bytes]] = mapped_column(
        BlindSet("message.keyword"), nullable=False, default=blind_set_of("keywords")
    )
    received_at: Mapped[datetime | None] = _when(
        "The date the sender wrote into the message, or when it arrived if there is none. "
        "Lists are sorted by it."
    )
    arrived_at: Mapped[datetime] = _col(
        DateTime(timezone=True),
        "When the message arrived at the mail server. It keeps that date when it is put back.",
        nullable=False,
        server_default=func.now(),
    )
    size_bytes: Mapped[int | None] = _col(Integer, "How large the message is.", nullable=True)
    is_truncated: Mapped[bool] = _flag(
        "Whether the message was too large to be kept in full.", False
    )
    is_seen: Mapped[bool] = _flag("Read or unread.", False)
    is_flagged: Mapped[bool] = _flag("Starred or not.", False)
    is_answered: Mapped[bool] = _flag("Whether it was replied to.", False)
    is_draft: Mapped[bool] = _flag("Whether it is a draft.", False)
    is_deleted: Mapped[bool] = _flag("Whether it is marked for deletion.", False)
    modseq: Mapped[int | None] = _col(
        BigInteger, "The mail server's change counter for the message.", nullable=True
    )
    expunged_at: Mapped[datetime | None] = _when("When the message was removed.")
    removed_at: Mapped[datetime | None] = _when(
        "Always empty: here so that both tables of messages have the same columns."
    )
    attachment_count: Mapped[int] = _col(
        Integer, "How many attachments it has.", nullable=False, default=0
    )
    origin_message_id: Mapped[uuid.UUID | None] = _col(
        Uuid, "Which row it was copied from.", nullable=True
    )
    origin_folder_id: Mapped[uuid.UUID | None] = _col(
        Uuid, "Which folder it was in on the mail server.", nullable=True
    )
    origin_imap_name: Mapped[str | None] = mapped_column(Sealed("folder.imap_name"), nullable=True)
    origin_imap_uid: Mapped[int | None] = _col(
        BigInteger, "The number the mail server had given it.", nullable=True
    )
    state: Mapped[str] = _col(
        Text,
        "How far the move off the server has come: copied, verified, removed there, "
        "being put back.",
        nullable=False,
        default="copied",
    )
    visible_at: Mapped[datetime | None] = _when("Since when it is shown from here.")
    glaciered_at: Mapped[datetime | None] = _when("When it was removed from the mail server.")
    expunge_requested_at: Mapped[datetime | None] = _when("When its removal there was asked for.")
    restore_outbox_id: Mapped[uuid.UUID | None] = _col(
        Uuid, "Which outgoing entry puts it back onto the server.", nullable=True
    )
    restore_started_at: Mapped[datetime | None] = _when("When putting it back started.")
    restored_at: Mapped[datetime | None] = _when("When it was back on the server.")
    last_error: Mapped[str | None] = mapped_column(_mine("glacier.last_error"), nullable=True)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()

    __table_args__ = (
        UniqueConstraint("account_id", "msg_key", name="uq_glacier_messages_account_msg_key"),
        CheckConstraint(
            "state IN ('copied', 'verified', 'removing', 'glaciered', 'restoring', "
            "'expunge_failed', 'restore_failed', 'restored', 'expunged')",
            name="ck_glacier_messages_state",
        ),
        Index(
            "idx_glacier_messages_account_received",
            "account_id",
            "received_at",
            postgresql_where=text("visible_at IS NOT NULL"),
        ),
        Index(
            "idx_glacier_messages_folder_received",
            "folder_id",
            text("received_at DESC"),
            postgresql_where=text("visible_at IS NOT NULL"),
        ),
        Index(
            "idx_glacier_messages_account_thread",
            "account_id",
            "thread_id",
            postgresql_where=text("visible_at IS NOT NULL"),
        ),
        Index(
            "idx_glacier_messages_message_id",
            "account_id",
            "message_id_hash",
            postgresql_where=text("message_id_hash IS NOT NULL"),
        ),
        Index("idx_glacier_messages_state", "state", postgresql_where=text("state <> 'glaciered'")),
    )


class GlacierAttachment(Base):
    """An attachment of an archived message: `attachments`' columns, plus
    the row it was copied from."""

    __tablename__ = "glacier_attachments"

    id: Mapped[uuid.UUID] = _id()
    glacier_message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("glacier_messages.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        info=readable("Which archived message it belongs to."),
    )
    source_attachment_id: Mapped[uuid.UUID | None] = _col(
        Uuid, "Which row it was copied from.", nullable=True
    )
    filename: Mapped[str | None] = mapped_column(Sealed("attachment.filename"), nullable=True)
    content_type: Mapped[str | None] = _col(
        Text,
        "The kind of file (PDF, picture, calendar invitation), so that invitations and "
        "pictures are found without opening every attachment.",
        nullable=True,
    )
    content_id: Mapped[str | None] = mapped_column(Sealed("attachment.content_id"), nullable=True)
    is_inline: Mapped[bool] = _flag(
        "Whether the file is a picture inside the text rather than an attachment to save.", False
    )
    size_bytes: Mapped[int | None] = _col(Integer, "How large the file is.", nullable=True)
    data: Mapped[bytes | None] = mapped_column(
        Sealed("attachment.data", "bytes", compress=False), nullable=True
    )
    data_digest: Mapped[bytes | None] = mapped_column(
        ContentDigest("attachment.data"), nullable=True, default=blind_of("data")
    )

    __table_args__ = (
        _file_type("glacier_attachments"),
    )


class RetentionEntry(Base):
    """When a message was first seen sitting in Trash or Junk: the clock the
    retention sweep ages against."""

    __tablename__ = "retention_entries"

    message_id: Mapped[uuid.UUID] = _col(Uuid, _MESSAGE, primary_key=True)
    user_id: Mapped[uuid.UUID] = _owner()
    account_id: Mapped[uuid.UUID] = _account(index=True)
    role: Mapped[str] = _col(Text, "Trash or junk.", nullable=False)
    entered_at: Mapped[datetime] = _col(
        DateTime(timezone=True),
        "Since when the message has been there.",
        nullable=False,
        server_default=func.now(),
    )


# --- spam verdicts, tags, the pipeline ---------------------------------------------


class Verdict(Base):
    """Spam/ham verdict for an email. One per message of an account, and the
    record that keeps a message from being judged twice."""

    __tablename__ = "verdicts"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    account_id: Mapped[uuid.UUID] = _account()
    mail_id: Mapped[uuid.UUID] = _col(Uuid, _MESSAGE, nullable=False, index=True)
    msg_key: Mapped[bytes] = _msg_key()
    from_addr: Mapped[str | None] = mapped_column(_mine("verdict.from_addr"), nullable=True)
    is_spam: Mapped[bool] = _col(
        Boolean,
        "Whether the message was judged spam. Lists and statistics ask the database for it.",
        nullable=False,
    )
    model_used: Mapped[str | None] = _col(String(255), _MODEL, nullable=True)
    reasoning: Mapped[str | None] = mapped_column(_mine("verdict.reasoning"), nullable=True)
    source: Mapped[VerdictSource] = _col(
        _value_enum(VerdictSource), "Whether the AI, a rule or the person decided.", nullable=False
    )
    created_at: Mapped[datetime] = _created()

    __table_args__ = (
        Index(
            "uq_verdict_ai_account_msg_key",
            "account_id",
            "msg_key",
            unique=True,
            postgresql_where=text("source = 'ai'"),
        ),
        Index("idx_verdict_msg_key", "account_id", "msg_key"),
    )


class MailTag(Base):
    """Tag applied to an email from various sources."""

    __tablename__ = "mail_tags"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    account_id: Mapped[uuid.UUID] = _account()
    mail_id: Mapped[uuid.UUID] = _col(Uuid, _MESSAGE, nullable=False, index=True)
    tag_name: Mapped[str] = mapped_column(
        _mine("mail_tag.tag_name", blind="tag_hash"), nullable=False
    )
    tag_hash: Mapped[bytes] = mapped_column(
        _mine_hash("mail_tag.tag_name"), nullable=False, default=blind_of("tag_name")
    )
    source: Mapped[TagSource] = _col(
        _value_enum(TagSource),
        "Whether the tag came from the AI, a rule, the person or the mail server.",
        nullable=False,
    )
    created_at: Mapped[datetime] = _created()

    __table_args__ = (UniqueConstraint("mail_id", "tag_hash", name="uq_mail_tag"),)


class MessageEmbedding(Base, _Queue):
    """One vector per message and model: what the person's search file is
    filled from without asking the provider again, and the queue that
    computes it."""

    __tablename__ = "message_embeddings"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    account_id: Mapped[uuid.UUID] = _account()
    msg_key: Mapped[bytes] = _msg_key()
    message_id: Mapped[uuid.UUID | None] = _col(Uuid, _MESSAGE, nullable=True, index=True)
    model: Mapped[str] = _col(Text, _MODEL, nullable=False)
    content_level: Mapped[str] = _col(
        Text,
        "Whether the whole text or only subject and sender went in.",
        nullable=False,
        default="full",
    )
    source_hash: Mapped[bytes | None] = mapped_column(_mine_hash("embedding.source"), nullable=True)
    embedding: Mapped[bytes | None] = mapped_column(
        _mine("embedding.vector", "bytes", compress=False), nullable=True
    )
    dimensions: Mapped[int | None] = _col(Integer, "How long the vector is.", nullable=True)
    received_at: Mapped[datetime | None] = _when("When the message arrived.")
    retry_rounds: Mapped[int] = _col(
        Integer,
        "How many rounds of attempts it has had.",
        nullable=False,
        default=0,
        server_default="0",
    )

    __table_args__ = (
        UniqueConstraint(
            "account_id", "msg_key", "model", name="uq_message_embeddings_account_msgkey_model"
        ),
        # Most rows are done: an idle worker looking for one that is not would
        # read them all.
        Index(
            "ix_message_embeddings_claim",
            "user_id",
            "priority",
            "next_attempt_at",
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "ix_message_embeddings_lease",
            "lease_expires_at",
            postgresql_where=text("status = 'claimed'"),
        ),
        _error_class_check("message_embeddings"),
        CheckConstraint(
            "status IN ('pending', 'claimed', 'done', 'failed', 'skipped')",
            name="ck_message_embeddings_status",
        ),
        CheckConstraint(
            "content_level IN ('full', 'envelope')",
            name="ck_message_embeddings_content_level",
        ),
        CheckConstraint(
            "status <> 'done' OR embedding IS NOT NULL",
            name="ck_message_embeddings_done_has_vector",
        ),
    )


class PipelineRun(Base, _Queue):
    """One message's journey through the pipeline -- also the queue row a
    worker claims, and the durable record that the journey happened."""

    __tablename__ = "pipeline_runs"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    account_id: Mapped[uuid.UUID] = _account()
    msg_key: Mapped[bytes] = _msg_key()
    message_id: Mapped[uuid.UUID | None] = _col(Uuid, _MESSAGE, nullable=True)
    folder_id: Mapped[uuid.UUID | None] = _col(
        Uuid,
        "The folder the message arrived in, or the one the run itself moved it to. Found "
        "anywhere else, somebody has filed it.",
        nullable=True,
    )
    sweep_id: Mapped[uuid.UUID | None] = _col(
        Uuid, "Which run over old mail it belongs to.", nullable=True
    )
    dedup_key: Mapped[str] = _col(
        Text,
        "Keeps one message from being run twice for the same reason; built from ids and "
        "the message's fingerprint.",
        nullable=False,
    )
    from_addr: Mapped[str | None] = mapped_column(_mine("run.from_addr"), nullable=True)
    origin: Mapped[str] = _col(
        Text, "Why it runs: new mail, a run over old mail, a test.", nullable=False
    )
    apply: Mapped[bool] = _col(
        Boolean,
        "Whether the run acts on the message or only reports what it would do.",
        nullable=False,
        default=True,
    )
    skip_reason: Mapped[str | None] = _col(
        Text, "Why it was skipped, as a short code.", nullable=True
    )
    pipeline_rev: Mapped[int | None] = _col(
        Integer, "Which version of the person's rules it ran with.", nullable=True
    )
    halted_at_stage: Mapped[str | None] = mapped_column(_mine("run.halted_at_stage"), nullable=True)
    failed_stage: Mapped[str | None] = mapped_column(_mine("run.failed_stage"), nullable=True)
    trace: Mapped[list[Any] | None] = mapped_column(_mine("run.trace", "json"), nullable=True)
    model_calls: Mapped[int] = _col(
        Integer, "How often an AI model was asked.", nullable=False, default=0
    )
    awaits_agreement: Mapped[bool] = _flag(
        "Whether the spam check was left out because the person has not agreed to the AI "
        "provider. It is made up for once they do.",
        False,
    )
    started_at: Mapped[datetime | None] = _when("When it started.")
    finished_at: Mapped[datetime | None] = _when("When it finished.")

    __table_args__ = (
        Index("uq_pipeline_run", "account_id", "msg_key", "dedup_key", unique=True),
        Index(
            "idx_pipeline_run_claim",
            "user_id",
            "priority",
            "next_attempt_at",
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "idx_pipeline_run_lease",
            "lease_expires_at",
            postgresql_where=text("status = 'claimed'"),
        ),
        Index(
            "idx_pipeline_run_failed",
            "account_id",
            "finished_at",
            postgresql_where=text("status = 'failed'"),
        ),
        Index(
            "ix_pipeline_runs_sweep_id",
            "sweep_id",
            postgresql_where=text("sweep_id IS NOT NULL"),
        ),
        CheckConstraint("origin IN ('live', 'historical')", name="ck_pipeline_run_origin"),
        CheckConstraint(
            "status IN ('pending', 'waiting', 'claimed', 'done', 'skipped', 'failed', "
            "'cancelled')",
            name="ck_pipeline_run_status",
        ),
        _error_class_check("pipeline_runs"),
        _error_class_check("pipeline_runs", "skip_reason"),
    )


class PipelineRevision(Base):
    """One revision of a person's pipeline definition: their rules.
    Append-only; the current one is that person's highest revision."""

    __tablename__ = "pipeline_revisions"

    revision: Mapped[int] = _col(
        Integer,
        "A running number over everybody's revisions.",
        primary_key=True,
        autoincrement=True,
    )
    user_id: Mapped[uuid.UUID] = _owner()
    document: Mapped[dict[str, Any]] = mapped_column(
        _mine("pipeline.document", "json"), nullable=False
    )
    note: Mapped[str | None] = mapped_column(_mine("pipeline.note"), nullable=True)
    created_at: Mapped[datetime] = _created()

    __table_args__ = (Index("ix_pipeline_revisions_user_revision", "user_id", "revision"),)


class PipelineFolderState(Base):
    """Per folder: when its first full sync completed, which separates mail
    that arrived while the server was away from mail that was always there."""

    __tablename__ = "pipeline_folder_state"

    folder_id: Mapped[uuid.UUID] = _col(Uuid, _FOLDER, primary_key=True)
    user_id: Mapped[uuid.UUID] = _owner()
    account_id: Mapped[uuid.UUID] = _account(index=True)
    backfill_completed_at: Mapped[datetime | None] = _when(
        "When the folder's first copy was complete."
    )


class Secret(Base):
    """A named value of a person's that a rule's webhook refers to by name
    (`{{secret:NAME}}`). Write-only through the API."""

    __tablename__ = "secrets"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    name: Mapped[str] = mapped_column(_mine("secret.name", blind="name_hash"), nullable=False)
    name_hash: Mapped[bytes] = mapped_column(
        _mine_hash("secret.name"), nullable=False, default=blind_of("name")
    )
    value: Mapped[str] = mapped_column(_mine("secret.value"), nullable=False)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()

    __table_args__ = (UniqueConstraint("user_id", "name_hash", name="uq_secrets_user_name"),)


class WebhookDelivery(Base, _Queue):
    """The webhook queue: one row per webhook of a person's rules and mail,
    and the durable record of whether that mail was ever delivered."""

    __tablename__ = "webhook_deliveries"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    name: Mapped[str] = mapped_column(_mine("webhook.name", blind="name_hash"), nullable=False)
    name_hash: Mapped[bytes] = mapped_column(
        _mine_hash("webhook.name"), nullable=False, default=blind_of("name")
    )
    account_id: Mapped[uuid.UUID] = _account()
    msg_key: Mapped[bytes] = _msg_key()
    message_id: Mapped[uuid.UUID | None] = _col(Uuid, _MESSAGE, nullable=True)
    origin: Mapped[str] = _col(Text, "New mail, or a run over old mail.", nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(_mine("webhook.config", "json"), nullable=False)
    http_status: Mapped[int | None] = _col(
        Integer, "The status code the receiving server answered with.", nullable=True
    )
    generation: Mapped[int] = _col(
        Integer,
        "Which version of the webhook's settings the row was made for.",
        nullable=False,
        default=0,
    )
    delivered_at: Mapped[datetime | None] = _when("When it was delivered.")

    __table_args__ = (
        CheckConstraint("origin IN ('live', 'backfill')", name="ck_webhook_deliveries_origin"),
        CheckConstraint(
            "status IN ('pending', 'claimed', 'done', 'skipped', 'failed')",
            name="ck_webhook_deliveries_status",
        ),
        Index("uq_webhook_deliveries_mail", "name_hash", "account_id", "msg_key", unique=True),
        Index(
            "ix_webhook_deliveries_claim",
            "user_id",
            "priority",
            "next_attempt_at",
            postgresql_where=text("status = 'pending'"),
        ),
        _error_class_check("webhook_deliveries"),
    )


# --- sending -----------------------------------------------------------------------


class PendingSend(HasDraft, Base):
    """A send held for its undo window before it becomes an outbox row.
    `draft` is sealed as `outbox.draft` is, so the move is a copy in SQL."""

    __tablename__ = "pending_sends"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    account_id: Mapped[uuid.UUID] = _account()
    draft: Mapped[dict[str, Any]] = mapped_column(Sealed("outbox.draft", "json"), nullable=False)
    replaces_message_id: Mapped[uuid.UUID | None] = _col(
        Uuid, "Which earlier draft it replaces.", nullable=True
    )
    send_after: Mapped[datetime] = _col(
        DateTime(timezone=True), "When the undo window ends.", nullable=False
    )
    cancelled_at: Mapped[datetime | None] = _when("When the person took it back.")
    created_at: Mapped[datetime] = _created()

    __table_args__ = (
        Index("idx_pending_sends_due", "send_after", postgresql_where=text("cancelled_at IS NULL")),
    )


class PendingSendAttachment(HasFileMeta, Base):
    """A file of a PendingSend, sealed as `outbox_attachments` is."""

    __tablename__ = "pending_send_attachments"

    id: Mapped[uuid.UUID] = _id()
    pending_send_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pending_sends.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        info=readable("Which message the file goes with."),
    )
    meta: Mapped[dict[str, Any]] = mapped_column(
        Sealed("outbox_attachment.meta", "json"), nullable=False
    )
    data: Mapped[bytes] = mapped_column(
        Sealed("attachment.data", "bytes", compress=False), nullable=False
    )


class OutboxSubmission(Base):
    """One accepted POST /outbox, keyed by the caller's own idempotency key."""

    __tablename__ = "outbox_submissions"

    idempotency_key: Mapped[uuid.UUID] = _col(
        Uuid,
        "A random id the sending device made up, so that a repeated request sends once.",
        primary_key=True,
    )
    user_id: Mapped[uuid.UUID] = _owner()
    kind: Mapped[str] = _col(Text, "A message to send or a draft.", nullable=False)
    target_id: Mapped[uuid.UUID] = _col(Uuid, "Which outgoing entry it became.", nullable=False)
    fingerprint: Mapped[bytes | None] = mapped_column(_mine_hash("outbox.request"), nullable=True)
    created_at: Mapped[datetime] = _created()


class MessageActionSubmission(Base):
    """One keyed POST .../action or .../bulk-action, and what it answered."""

    __tablename__ = "message_action_submissions"

    idempotency_key: Mapped[uuid.UUID] = _col(
        Uuid,
        "A random id the device made up, so that a repeated request acts once.",
        primary_key=True,
    )
    user_id: Mapped[uuid.UUID] = _owner()
    fingerprint: Mapped[bytes] = mapped_column(_mine_hash("action.request"), nullable=False)
    response: Mapped[dict[str, Any] | None] = mapped_column(
        _mine("action.response", "json"), nullable=True
    )
    created_at: Mapped[datetime] = _created()
    completed_at: Mapped[datetime | None] = _when("When it was done.")
    claim_token: Mapped[uuid.UUID] = _col(
        Uuid, "A random id of the request working on it.", nullable=False
    )
    heartbeat_at: Mapped[datetime] = _col(
        DateTime(timezone=True),
        "When that request last showed it is still working.",
        nullable=False,
        server_default=func.now(),
    )


# --- alerts and push ---------------------------------------------------------------


class Alert(Base):
    """Something meant to reach a person on their device -- new mail, a
    reminder, a message stuck on its way out -- and, once delivered, the
    record that it did. An alert for whoever runs the server belongs to
    nobody and carries no text: its `code` says what it is about."""

    __tablename__ = "alerts"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True, info=readable(_WHOSE)
    )
    kind: Mapped[str] = _col(
        Text,
        "What it is about: new mail, a reminder, an invitation, a failed send.",
        nullable=False,
    )
    code: Mapped[str | None] = _col(
        Text,
        "For an alert to whoever runs the server: what it concerns, as a short code such "
        "as the provider's name.",
        nullable=True,
    )
    deliver_at: Mapped[datetime] = _col(DateTime(timezone=True), "When it is due.", nullable=False)
    title: Mapped[str | None] = mapped_column(_mine("alert.title"), nullable=True)
    body: Mapped[str | None] = mapped_column(_mine("alert.body"), nullable=True)
    url: Mapped[str | None] = mapped_column(_mine("alert.url"), nullable=True)
    dedupe_key: Mapped[str] = _col(
        Text,
        "Makes an alert fire once; built from ids and the message's fingerprint.",
        nullable=False,
        unique=True,
    )
    account_id: Mapped[uuid.UUID | None] = _account(nullable=True)
    message_id: Mapped[uuid.UUID | None] = _col(Uuid, _MESSAGE, nullable=True)
    folder_id: Mapped[uuid.UUID | None] = _col(Uuid, _FOLDER, nullable=True)
    object_id: Mapped[uuid.UUID | None] = _col(
        Uuid, "Which event, chat or waiting device it is about.", nullable=True
    )
    recurrence_id: Mapped[str | None] = _col(
        Text, "Which date of a repeating event.", nullable=True
    )
    delivered_at: Mapped[datetime | None] = _when("When it was sent to the person's devices.")
    dismissed_at: Mapped[datetime | None] = _when("When it was read or dismissed.")
    created_at: Mapped[datetime] = _created()

    __table_args__ = (
        CheckConstraint("recurrence_id ~ '^[0-9TZ]{1,20}$'", name="ck_alerts_recurrence_id"),
        CheckConstraint(
            "user_id IS NOT NULL OR (title IS NULL AND body IS NULL AND url IS NULL)",
            name="ck_alerts_ownerless_has_no_text",
        ),
        CheckConstraint("code IS NULL OR code ~ '^[a-z0-9_.:-]{1,80}$'", name="ck_alerts_code"),
        CheckConstraint(
            "kind IN ('mail', 'mail_summary', 'mail_in_summary', 'reminder', 'invitation', "
            "'outbox_stalled', 'glacier_conflict', 'webhook_failed', 'provider_unavailable', "
            "'account_unowned', 'access_key_refused', 'encryption_key_missing', "
            "'assistant_waiting', 'device_approval', 'restore_lost', "
            "'calendar_refused', 'calendar_waiting')",
            name="ck_alerts_kind",
        ),
        Index("idx_alerts_due", "deliver_at", postgresql_where=text("delivered_at IS NULL")),
        Index("idx_alerts_object", "object_id", postgresql_where=text("object_id IS NOT NULL")),
        Index(
            "idx_alerts_unresolved_mail",
            "message_id",
            postgresql_where=text("kind = 'mail' AND dismissed_at IS NULL"),
        ),
    )


class PushSubscription(Base):
    """One device's push registration and its own preferences. What is
    needed to wake a device while its person is locked (its push address,
    the browser's push keys, the relay ticket) is encrypted with the instance
    key; what a notification's text is encrypted with is the person's."""

    __tablename__ = "push_subscriptions"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    sign_in_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sign_ins.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
        info=readable("Which signed-in device it is."),
    )
    # Several phones may share one sign-in. What registered goes with its own
    # way in, so a device that is removed takes nothing more.
    opener_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("openers.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
        info=readable("Which set-up device it is."),
    )
    transport: Mapped[str] = _col(
        Text,
        "Browser push or phone push.",
        nullable=False,
        default="webpush",
        server_default="webpush",
    )
    endpoint: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True, info=instance_key("The browser's push address.")
    )
    endpoint_hash: Mapped[bytes | None] = _col(
        LargeBinary,
        "A fingerprint of the browser's push address, so that one browser "
        "registers once. The address is long and random and cannot be worked out from it.",
        nullable=True,
        unique=True,
    )
    p256dh: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True, info=instance_key("The browser's push key.")
    )
    auth: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True, info=instance_key("The browser's push secret.")
    )
    installation_id: Mapped[uuid.UUID | None] = _col(
        Uuid, "A random id the phone app made up for this installation.", nullable=True
    )
    relay_url: Mapped[str | None] = _col(
        Text, "Which push relay the phone app uses.", nullable=True
    )
    encrypted_relay_ticket: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True, info=instance_key("The phone's ticket for the push relay.")
    )
    content_key: Mapped[bytes | None] = mapped_column(
        _mine("push.content_key", "bytes", compress=False), nullable=True
    )
    muted_channels: Mapped[list[str]] = _col(
        ARRAY(Text),
        "Which kinds of notification the device has switched off.",
        nullable=False,
        default=list,
        server_default=text("'{}'"),
    )
    label: Mapped[str | None] = mapped_column(_mine("push.label"), nullable=True)
    alert_folder_ids: Mapped[list[uuid.UUID] | None] = _col(
        ARRAY(Uuid),
        "For which folders the device wants new-mail notifications, by id.",
        nullable=True,
    )
    reminders_enabled: Mapped[bool] = _flag("Whether the device wants calendar reminders.", False)
    invitations_enabled: Mapped[bool] = _flag("Whether the device wants invitations.", False)
    time_zone: Mapped[str | None] = mapped_column(_mine("push.time_zone"), nullable=True)
    time_zone_changed_at: Mapped[datetime | None] = _when(
        "When the device last reported its time zone."
    )
    read_sync: Mapped[bool] = _flag(
        "Whether notifications disappear from the device once the mail is read elsewhere.", False
    )
    created_at: Mapped[datetime] = _created()
    last_seen_at: Mapped[datetime | None] = _when("When the device last registered.")
    failed_at: Mapped[datetime | None] = _when("When a push to it last failed.")

    __table_args__ = (
        CheckConstraint(
            "transport IN ('webpush', 'native')", name="ck_push_subscriptions_transport"
        ),
        CheckConstraint(
            "transport <> 'webpush' OR (endpoint IS NOT NULL AND endpoint_hash IS NOT NULL "
            "AND p256dh IS NOT NULL AND auth IS NOT NULL)",
            name="ck_push_subscriptions_webpush_fields",
        ),
        CheckConstraint(
            "transport <> 'native' OR (installation_id IS NOT NULL AND relay_url IS NOT NULL "
            "AND encrypted_relay_ticket IS NOT NULL AND content_key IS NOT NULL)",
            name="ck_push_subscriptions_native_fields",
        ),
        Index(
            "uq_push_subscriptions_installation_id",
            "installation_id",
            unique=True,
            postgresql_where=text("installation_id IS NOT NULL"),
        ),
    )


class VapidKeypair(Base):
    """The server's single Web Push signing identity -- one row, always
    id=1."""

    __tablename__ = "vapid_keypair"

    id: Mapped[int] = _col(Integer, "Always 1; it keeps the table at one row.", primary_key=True)
    encrypted_private_key: Mapped[bytes] = mapped_column(
        LargeBinary,
        nullable=False,
        info=instance_key("The key this server signs browser push messages with."),
    )
    created_at: Mapped[datetime] = _created()

    __table_args__ = (CheckConstraint("id = 1", name="ck_vapid_keypair_singleton"),)


# --- calendar ----------------------------------------------------------------------


class CalendarPrefs(Base):
    """One row per calendar: the identity its invitations are answered from,
    whether it receives new invitations, visibility, a colour of the
    person's own, and its reminders."""

    __tablename__ = "calendar_prefs"

    collection_id: Mapped[uuid.UUID] = _col(Uuid, "Which calendar.", primary_key=True)
    user_id: Mapped[uuid.UUID] = _owner()
    identity_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("identities.id", ondelete="SET NULL"), nullable=True, index=True,
        info=readable("Which of the person's addresses answers its invitations."),
    )
    intake: Mapped[bool] = _flag("Whether new invitations are put into this calendar.", False)
    is_visible: Mapped[bool] = _flag("Whether the calendar is shown.", True)
    is_enabled: Mapped[bool | None] = _col(
        Boolean, "Whether the calendar is used at all.", nullable=True
    )
    color_override: Mapped[str | None] = _col(
        Text, "A colour the person chose for it.", nullable=True
    )
    default_reminder_minutes: Mapped[int | None] = _col(
        Integer, "How long before an event the person is reminded.", nullable=True
    )
    reminders_enabled: Mapped[bool | None] = _col(
        Boolean, "Whether its events remind at all.", nullable=True
    )
    notify_reminders: Mapped[bool | None] = _col(
        Boolean, "Whether its reminders are sent to the person's devices.", nullable=True
    )

    __table_args__ = (
        Index(
            "uq_calendar_prefs_intake", "identity_id", unique=True,
            postgresql_where=text("intake"),
        ),
        CheckConstraint(
            "color_override ~ '^#[0-9A-Fa-f]{3,8}$'", name="ck_calendar_prefs_color_override"
        ),
    )


class CalendarIntake(Base):
    """The record of one invitation mail processed: what keeps a mail that
    is delivered or synced again from being imported twice."""

    __tablename__ = "calendar_intake"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    account_id: Mapped[uuid.UUID] = _account()
    msg_key: Mapped[bytes] = _msg_key()
    ical_uid: Mapped[str] = mapped_column(
        _mine("calendar.uid", blind="ical_uid_hash"), nullable=False
    )
    ical_uid_hash: Mapped[bytes] = mapped_column(
        _mine_hash("calendar.uid"), nullable=False, default=blind_of("ical_uid")
    )
    method: Mapped[str] = _col(
        Text, "Whether the mail invites, changes, cancels or answers.", nullable=False
    )
    sequence: Mapped[int | None] = _col(
        Integer, "How often the organizer has changed the event.", nullable=True
    )
    recurrence_id: Mapped[str | None] = _col(
        Text, "Which date of a repeating event it is about.", nullable=True
    )
    dav_account_id: Mapped[uuid.UUID | None] = _col(
        Uuid, "Which calendar account the event went to.", nullable=True
    )
    collection_id: Mapped[uuid.UUID | None] = _col(
        Uuid, "Which calendar the event went to.", nullable=True
    )
    object_id: Mapped[uuid.UUID | None] = _col(
        Uuid, "Which event it became.", nullable=True, index=True
    )
    status: Mapped[str] = _col(
        Text, "What came of it: imported, waiting for the person, ignored.", nullable=False
    )
    reason: Mapped[str | None] = mapped_column(_mine("calendar_intake.reason"), nullable=True)
    ends_at: Mapped[datetime | None] = _when("When the event is over.")
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()

    __table_args__ = (
        UniqueConstraint("account_id", "msg_key", name="uq_calendar_intake_account_msg_key"),
        Index("idx_calendar_intake_uid", "user_id", "ical_uid_hash"),
        CheckConstraint(
            "method IN ('REQUEST', 'REPLY', 'CANCEL', 'COUNTER')",
            name="ck_calendar_intake_method",
        ),
        CheckConstraint(
            "status IN ('imported', 'updated', 'cancelled', 'ignored_stale', 'unlinked', "
            "'failed', 'ignored', 'unauthorized', 'pending', 'pending_review')",
            name="ck_calendar_intake_status",
        ),
        CheckConstraint(
            "recurrence_id ~ '^[0-9TZ]{1,20}$'", name="ck_calendar_intake_recurrence_id"
        ),
    )


class CalendarReply(Base):
    """One answer to an invitation. Insert-only: answering again adds a row,
    and the latest one counts."""

    __tablename__ = "calendar_replies"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    object_id: Mapped[uuid.UUID] = _col(Uuid, "Which event.", nullable=False)
    recurrence_id: Mapped[str | None] = _col(
        Text, "Which date of a repeating event.", nullable=True
    )
    identity_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("identities.id", ondelete="SET NULL"), nullable=True,
        info=readable("Which of the person's addresses answered."),
    )
    partstat: Mapped[str] = _col(Text, "The answer: accepted, declined or maybe.", nullable=False)
    outbox_id: Mapped[uuid.UUID] = _col(
        Uuid, "Which outgoing entry carries the answer.", nullable=False
    )
    created_at: Mapped[datetime] = _created()

    __table_args__ = (
        Index(
            "idx_calendar_replies_object",
            "object_id",
            "recurrence_id",
            "identity_id",
            text("created_at DESC"),
        ),
        CheckConstraint(
            "partstat IN ('accepted', 'declined', 'tentative')",
            name="ck_calendar_replies_partstat",
        ),
        CheckConstraint(
            "recurrence_id ~ '^[0-9TZ]{1,20}$'", name="ck_calendar_replies_recurrence_id"
        ),
    )


class CalendarEventSource(Base):
    """The mail an event was made from by hand, one per event."""

    __tablename__ = "calendar_event_sources"

    object_id: Mapped[uuid.UUID] = _col(Uuid, "Which event.", primary_key=True)
    user_id: Mapped[uuid.UUID] = _owner()
    account_id: Mapped[uuid.UUID] = _account()
    msg_key: Mapped[bytes] = _msg_key()
    created_at: Mapped[datetime] = _created()


class InvitationSetAside(Base):
    """One open invitation a person set aside ("Not now"): it leaves their
    count of what waits and stays answerable. `item` is `event:<object id>`
    or `mail:<account id>:<msg_key in hex>`."""

    __tablename__ = "invitation_set_aside"

    user_id: Mapped[uuid.UUID] = _owner(primary_key=True)
    item: Mapped[str] = _col(
        Text,
        "Which invitation: the id of an event, or of a mail account with the "
        "fingerprint of a message.",
        primary_key=True,
    )
    created_at: Mapped[datetime] = _created()


class CalendarLinksRevision(Base):
    """Per person: a counter that keeps two devices from overwriting each
    other's calendar settings."""

    __tablename__ = "calendar_links_revision"

    user_id: Mapped[uuid.UUID] = _owner(primary_key=True)
    revision: Mapped[int] = _col(
        Integer, "How often the calendar settings were saved.", nullable=False, default=0
    )


# --- queues, providers, usage: the instance's own ------------------------------------


class QueueState(Base):
    """Operator-controlled lifecycle of one named work queue."""

    __tablename__ = "queue_state"

    name: Mapped[str] = _col(Text, "Which queue.", primary_key=True)
    state: Mapped[str] = _col(
        Text, "Whether the queue runs or was paused.", nullable=False, default="running"
    )
    concurrency: Mapped[int] = _col(
        Integer, "How many of its jobs run at once.", nullable=False, default=1
    )
    updated_at: Mapped[datetime] = _updated()

    __table_args__ = (
        CheckConstraint("concurrency >= 0", name="ck_queue_state_concurrency"),
        CheckConstraint("state IN ('running', 'paused')", name="ck_queue_state_state"),
    )


class CircuitBreakerState(Base):
    """A named health gate, such as one AI provider's, shared by every queue
    that depends on it."""

    __tablename__ = "circuit_breakers"

    name: Mapped[str] = _col(Text, "Which provider or service.", primary_key=True)
    state: Mapped[str] = _col(
        Text, "Whether it is in use or paused after failures.", nullable=False, default="closed"
    )
    reason: Mapped[str | None] = _col(
        Text, "Why it was paused, as a short code such as the HTTP status.", nullable=True
    )
    since: Mapped[datetime | None] = _when("Since when.")
    retry_after: Mapped[datetime | None] = _when("When it is tried again.")
    updated_at: Mapped[datetime] = _updated()

    __table_args__ = (
        _error_class_check("circuit_breakers", "reason"),
        CheckConstraint(
            "state IN ('closed', 'open', 'suspended')",
            name="ck_circuit_breakers_state",
        ),
    )


class LlmUsage(Base):
    """One paid model response and the tokens it was billed for. The count
    stays when its person is removed."""

    __tablename__ = "llm_usage"

    id: Mapped[int] = _col(BigInteger, "A running number.", primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = _col(
        DateTime(timezone=True), _CREATED, nullable=False, server_default=func.now(), index=True
    )
    purpose: Mapped[str] = _col(
        Text, "What the model was asked for: spam check, orders, assistant.", nullable=False
    )
    provider: Mapped[str] = _col(Text, "Which AI provider.", nullable=False)
    model: Mapped[str] = _col(Text, _MODEL, nullable=False)
    input_tokens: Mapped[int] = _col(Integer, "How much went in.", nullable=False)
    cache_read_tokens: Mapped[int] = _col(Integer, "How much of that was reused.", nullable=False)
    cache_write_tokens: Mapped[int] = _col(Integer, "How much was kept for reuse.", nullable=False)
    output_tokens: Mapped[int] = _col(Integer, "How much came out.", nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        info=readable("For whom, so that each person's use can be counted."),
    )


class UsageExportState(Base):
    """Where the export of usage counts stands, one row per destination."""

    __tablename__ = "usage_export_state"

    name: Mapped[str] = _col(Text, "Which destination.", primary_key=True)
    last_id: Mapped[int] = _col(
        BigInteger, "The last usage row delivered.", nullable=False, default=0
    )
    last_success_at: Mapped[datetime | None] = _when("When an export last worked.")
    last_error: Mapped[str | None] = _col(
        Text,
        "What the operator's own usage store answered when an export failed. Usage rows "
        "carry counts only.",
        nullable=True,
    )
    last_error_at: Mapped[datetime | None] = _when("When an export last failed.")


# --- orders and tickets --------------------------------------------------------------


class Order(HasHeadline, Base):
    """One purchase, ticket or booking of a person's, bundled from the mails
    about it. `headline` is what a list row shows: merchant, subject, status
    and the first words of the summary."""

    __tablename__ = "orders"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    headline: Mapped[dict[str, Any]] = mapped_column(
        _mine("order.headline", "json"), nullable=False
    )
    summary: Mapped[str | None] = mapped_column(_mine("order.summary"), nullable=True)
    is_open: Mapped[bool] = _flag("Whether the order is still under way.", True)
    icon: Mapped[str] = _col(
        Text,
        "Which picture stands for it: parcel, ticket, receipt.",
        nullable=False,
        default="receipt",
    )
    text_stale: Mapped[bool] = _flag("Whether its summary has to be written again.", True)
    is_favorite: Mapped[bool] = _flag("Whether the person marked it.", False)
    is_sealed: Mapped[bool] = _flag("Whether the person closed it against further mail.", False)
    open_set_by: Mapped[str] = _col(
        Text,
        "Who decided whether it is open: the AI, the person, or time.",
        nullable=False,
        default="ai",
        server_default="ai",
    )
    expected_until: Mapped[date | None] = _col(Date, "Until when it is expected.", nullable=True)
    written_at: Mapped[datetime | None] = _when("When its summary was written.")
    model: Mapped[str | None] = _col(Text, _MODEL, nullable=True)
    kind: Mapped[str] = _col(
        Text,
        "Ticket, order or other. The list is filtered by it.",
        nullable=False,
        default="order",
        server_default="order",
    )
    kind_set_by: Mapped[str] = _col(
        Text,
        "Who decided that: the AI or the person.",
        nullable=False,
        default="ai",
        server_default="ai",
    )
    event_start: Mapped[date | None] = _col(Date, "The day a ticket is for.", nullable=True)
    event_end: Mapped[date | None] = _col(Date, "The last day a ticket is for.", nullable=True)
    mail_count: Mapped[int] = _col(
        Integer, "How many mails belong to it.", nullable=False, default=0
    )
    file_count: Mapped[int] = _col(
        Integer,
        "How many files were added by hand.",
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    first_mail_at: Mapped[datetime | None] = _when("When its first mail arrived.")
    last_mail_at: Mapped[datetime | None] = _when("When its latest mail arrived.")
    first_activity_at: Mapped[datetime | None] = _when("When it began.")
    last_activity_at: Mapped[datetime | None] = _when(
        "When it last changed. The list is sorted by it."
    )
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()

    __table_args__ = (
        CheckConstraint("open_set_by IN ('ai', 'user', 'auto')", name="ck_orders_open_set_by"),
        CheckConstraint("kind IN ('ticket', 'order', 'other')", name="ck_orders_kind"),
        CheckConstraint("kind_set_by IN ('ai', 'user')", name="ck_orders_kind_set_by"),
        Index(
            "ix_orders_list",
            "user_id",
            text("last_activity_at DESC"),
            text("id DESC"),
            postgresql_where=text("written_at IS NOT NULL"),
        ),
    )


class OrderMail(HasSnapshot, Base):
    """One mail attached to one order, by the mail's durable key. `snapshot`
    is its subject and sender as they were when it was attached."""

    __tablename__ = "order_mails"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, info=readable("Which order.")
    )
    account_id: Mapped[uuid.UUID] = _account()
    msg_key: Mapped[bytes] = _msg_key()
    message_id: Mapped[uuid.UUID | None] = _col(Uuid, _MESSAGE, nullable=True)
    thread_id: Mapped[uuid.UUID | None] = _col(
        Uuid, "A random id shared by the messages of one conversation.", nullable=True
    )
    snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        _mine("order_mail.snapshot", "json"), nullable=True
    )
    received_at: Mapped[datetime] = _col(
        DateTime(timezone=True), "When the mail arrived.", nullable=False
    )
    attached_by: Mapped[str] = _col(
        Text, "Who attached it: the AI, its conversation, or the person.", nullable=False
    )
    created_at: Mapped[datetime] = _created()

    __table_args__ = (
        CheckConstraint(
            "attached_by IN ('ai', 'thread', 'user')", name="ck_order_mails_attached_by"
        ),
        UniqueConstraint("account_id", "msg_key", name="uq_order_mails_account_msg_key"),
        Index("idx_order_mails_order_received", "order_id", "received_at"),
        Index("idx_order_mails_account_thread", "account_id", "thread_id"),
    )


class OrderFact(HasFactContent, Base):
    """One typed fact of an order. `content` is its label, value and carrier.
    For the identifier kinds `value_hash` is the hash of the normalised
    value, which a later mail's numbers are matched against."""

    __tablename__ = "order_facts"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, info=readable("Which order.")
    )
    kind: Mapped[str] = _col(
        Text,
        "What kind of fact: order number, tracking number, date, amount, place, seat.",
        nullable=False,
    )
    content: Mapped[dict[str, Any]] = mapped_column(
        _mine("order_fact.content", "json"), nullable=False
    )
    value_hash: Mapped[bytes | None] = mapped_column(
        _mine_hash("order_fact.value_norm"), nullable=True
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("order_documents.id", ondelete="CASCADE"),
        nullable=True,
        info=readable("Which document it was read from."),
    )
    barcode_index: Mapped[int | None] = _col(
        Integer, "Which code of that document it is.", nullable=True
    )
    date_value: Mapped[date | None] = _col(
        Date, "The day, for a fact that is a date.", nullable=True
    )
    position: Mapped[int] = _col(
        Integer, "Where it stands in the list.", nullable=False, default=0, server_default="0"
    )
    source: Mapped[str] = _col(
        Text,
        "Who found it: the AI, a code reader, or the person.",
        nullable=False,
        default="ai",
        server_default="ai",
    )
    created_at: Mapped[datetime] = _created()

    __table_args__ = (
        CheckConstraint(
            "kind IN ('order_number', 'booking_code', 'ticket_number', 'invoice_number', "
            "'tracking_number', 'date', 'time', 'amount', 'place', 'seat', 'person', 'code', "
            "'link', 'other')",
            name="ck_order_facts_kind",
        ),
        CheckConstraint("source IN ('ai', 'code', 'user')", name="ck_order_facts_source"),
        Index(
            "uq_order_facts_order_value",
            "order_id",
            "value_hash",
            unique=True,
            postgresql_where=text("value_hash IS NOT NULL"),
        ),
        Index(
            "uq_order_facts_order_code",
            "order_id",
            "document_id",
            "barcode_index",
            unique=True,
            postgresql_where=text("document_id IS NOT NULL"),
        ),
        Index("idx_order_facts_value", "user_id", "value_hash"),
        Index("idx_order_facts_order_position", "order_id", "position"),
    )


class OrderDocument(Base):
    """One document of an order -- an attachment of one of its mails, or a
    file added by hand -- with the text and codes read out of it."""

    __tablename__ = "order_documents"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        info=readable("Which order."),
    )
    source: Mapped[str] = _col(Text, "From a mail or added by hand.", nullable=False)
    account_id: Mapped[uuid.UUID | None] = _account(nullable=True)
    msg_key: Mapped[bytes | None] = _msg_key(nullable=True)
    attachment_id: Mapped[uuid.UUID | None] = _col(Uuid, "Which attachment it is.", nullable=True)
    file_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("order_files.id", ondelete="CASCADE"),
        nullable=True,
        info=readable("Which file added by hand it is."),
    )
    filename: Mapped[str] = mapped_column(_mine("order_document.filename"), nullable=False)
    content_type: Mapped[str] = _col(
        Text, "The kind of file: PDF, picture, wallet pass.", nullable=False, default=""
    )
    size_bytes: Mapped[int | None] = _col(Integer, "How large the file is.", nullable=True)
    content_digest: Mapped[bytes | None] = mapped_column(
        ContentDigest("order_document.content", keyed_by="person"), nullable=True
    )
    page_count: Mapped[int | None] = _col(Integer, "How many pages it has.", nullable=True)
    method: Mapped[str] = _col(
        Text, "How it was read: its text, by OCR, as a wallet pass.", nullable=False
    )
    text: Mapped[str | None] = mapped_column(_mine("order_document.text"), nullable=True)
    text_chars_total: Mapped[int] = _col(
        Integer, "How long its text is.", nullable=False, default=0
    )
    barcodes: Mapped[list[dict[str, Any]] | None] = mapped_column(
        _mine("order_document.barcodes", "json"), nullable=True
    )
    extractor_version: Mapped[int] = _col(
        Integer, "Which version of the reader read it.", nullable=False, default=0
    )
    extracted_at: Mapped[datetime] = _col(
        DateTime(timezone=True),
        "When it was read.",
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )

    __table_args__ = (
        _file_type("order_documents"),
        CheckConstraint("source IN ('mail', 'file')", name="ck_order_documents_source"),
        CheckConstraint(
            "method IN ('text_layer', 'ocr', 'pkpass', 'ics', 'xml', 'html', 'image', 'none', "
            "'failed')",
            name="ck_order_documents_method",
        ),
        Index(
            "uq_order_documents_mail",
            "account_id",
            "msg_key",
            "attachment_id",
            unique=True,
            postgresql_where=sql_text("source = 'mail'"),
        ),
        Index(
            "uq_order_documents_file",
            "file_id",
            unique=True,
            postgresql_where=sql_text("source = 'file'"),
        ),
    )


class OrderFile(Base):
    """A file added to the orders register by hand. `order_id` is null until
    the file job has decided where it belongs. `data` is read only by the
    download route and the extractor; a list query never names it."""

    __tablename__ = "order_files"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    order_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
        info=readable("Which order."),
    )
    filename: Mapped[str] = mapped_column(_mine("order_file.filename"), nullable=False)
    content_type: Mapped[str] = _col(
        Text, "The kind of file: PDF, picture, wallet pass.", nullable=False, default=""
    )
    size_bytes: Mapped[int] = _col(Integer, "How large the file is.", nullable=False)
    content_digest: Mapped[bytes] = mapped_column(
        ContentDigest("order_document.content", keyed_by="person"),
        nullable=False,
        default=blind_of("data"),
    )
    data: Mapped[bytes] = mapped_column(
        _mine("order_file.data", "bytes", compress=False), nullable=False
    )
    status: Mapped[str] = _col(
        Text,
        "Whether it waits, belongs to an order or could not be read.",
        nullable=False,
        default="pending",
        server_default="pending",
    )
    last_error: Mapped[str | None] = mapped_column(_mine("order_file.last_error"), nullable=True)
    created_at: Mapped[datetime] = _created()

    __table_args__ = (
        _file_type("order_files"),
        CheckConstraint(
            "status IN ('pending', 'attached', 'failed')", name="ck_order_files_status"
        ),
    )


class OrderJob(Base, _Queue):
    """The orders queue: one row per mail to decide, per order text to
    write, or per file added."""

    __tablename__ = "order_jobs"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    kind: Mapped[str] = _col(
        Text, "A mail to decide, an order's text to write, or a file.", nullable=False
    )
    account_id: Mapped[uuid.UUID | None] = _account(nullable=True)
    msg_key: Mapped[bytes | None] = _msg_key(nullable=True)
    message_id: Mapped[uuid.UUID | None] = _col(Uuid, _MESSAGE, nullable=True)
    order_id: Mapped[uuid.UUID | None] = _col(Uuid, "Which order.", nullable=True)
    file_id: Mapped[uuid.UUID | None] = _col(Uuid, "Which file.", nullable=True)
    origin: Mapped[str] = _col(
        Text,
        "Why it runs: new mail, its conversation, a run over old mail, by hand.",
        nullable=False,
    )
    filter_reason: Mapped[str | None] = mapped_column(
        _mine("order_job.filter_reason"), nullable=True
    )
    outcome: Mapped[str | None] = _col(
        Text, "What came of it: attached, a new order, nothing.", nullable=True
    )
    decision: Mapped[dict[str, Any] | None] = mapped_column(
        _mine("order_job.decision", "json"), nullable=True
    )
    model: Mapped[str | None] = _col(Text, _MODEL, nullable=True)
    latency_ms: Mapped[int | None] = _col(Integer, "How long the model took.", nullable=True)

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
            "outcome IS NULL OR outcome IN ('attached', 'created', 'none', 'skipped', "
            "'detached', 'written')",
            name="ck_order_jobs_outcome",
        ),
        CheckConstraint(
            "kind <> 'mail' OR (account_id IS NOT NULL AND msg_key IS NOT NULL)",
            name="ck_order_jobs_mail_fields",
        ),
        CheckConstraint(
            "kind <> 'write' OR order_id IS NOT NULL", name="ck_order_jobs_write_fields"
        ),
        CheckConstraint("kind <> 'file' OR file_id IS NOT NULL", name="ck_order_jobs_file_fields"),
        Index("uq_order_jobs_file", "file_id", unique=True, postgresql_where=text("kind = 'file'")),
        Index(
            "uq_order_jobs_mail",
            "account_id",
            "msg_key",
            unique=True,
            postgresql_where=text("kind = 'mail'"),
        ),
        Index(
            "uq_order_jobs_write",
            "order_id",
            unique=True,
            postgresql_where=text("kind = 'write' AND status = 'pending'"),
        ),
        Index(
            "ix_order_jobs_claim",
            "user_id",
            "priority",
            "next_attempt_at",
            postgresql_where=text("status = 'pending'"),
        ),
        _error_class_check("order_jobs"),
    )


# --- assistant -----------------------------------------------------------------------


class AssistantChat(HasChatHeadline, Base):
    """One conversation with the assistant. `headline` is what the list of
    chats shows: title and the latest words."""

    __tablename__ = "assistant_chats"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    headline: Mapped[dict[str, Any]] = mapped_column(
        _mine("chat.headline", "json"), nullable=False, default=dict
    )
    title_source: Mapped[str] = _col(
        Text,
        "Whether the title was made up or typed by the person.",
        nullable=False,
        default="auto",
        server_default="auto",
    )
    starter_kind: Mapped[str] = _col(
        Text, "Where the chat was opened from: a mail, an event, the menu.", nullable=False
    )
    starter: Mapped[dict[str, Any] | None] = mapped_column(
        _mine("chat.starter", "json"), nullable=True
    )
    status: Mapped[str] = _col(
        Text,
        "Whether the assistant is idle, working, waiting for the person, or failed.",
        nullable=False,
        default="idle",
        server_default="idle",
    )
    version: Mapped[int] = _col(
        BigInteger,
        "A counter devices use to fetch only what is new.",
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    next_seq: Mapped[int] = _col(
        Integer,
        "The number the next entry of the chat gets.",
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    context_epoch: Mapped[int] = _col(
        Integer,
        "How often the conversation was shortened for the model.",
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    context_tokens: Mapped[int | None] = _col(
        Integer, "How long the conversation is for the model.", nullable=True
    )
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()

    __table_args__ = (
        CheckConstraint(
            "starter_kind IN ('blank', 'mail', 'rule', 'setup_mail', 'setup_dav', 'fix_account')",
            name="ck_assistant_chats_starter_kind",
        ),
        CheckConstraint(
            "status IN ('idle', 'running', 'waiting', 'failed')", name="ck_assistant_chats_status"
        ),
        CheckConstraint("title_source IN ('auto', 'user')", name="ck_assistant_chats_title_source"),
        Index("ix_assistant_chats_user_updated", "user_id", "updated_at"),
    )


def _refs_of_item(context: Any) -> list[str]:
    """What the payload of the item being inserted refers to."""
    return item_refs(context.get_current_parameters()["payload"])


class AssistantItem(Base):
    """One thing in a chat's transcript, as every client draws it. `refs`
    finds the items that name a thing which can go away (`item_refs`)."""

    __tablename__ = "assistant_items"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    chat_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assistant_chats.id", ondelete="CASCADE"),
        nullable=False,
        info=readable("Which chat."),
    )
    seq: Mapped[int] = _col(Integer, "Its place in the chat.", nullable=False)
    version: Mapped[int] = _col(
        BigInteger, "A counter devices use to fetch only what is new.", nullable=False
    )
    kind: Mapped[str] = _col(
        Text, "What it is: a message, a card to confirm, a result.", nullable=False
    )
    run_id: Mapped[uuid.UUID | None] = _col(Uuid, "Which piece of work made it.", nullable=True)
    state: Mapped[str | None] = _col(
        Text, "For a card: whether it is open, confirmed, declined or expired.", nullable=True
    )
    fallback_text: Mapped[str | None] = mapped_column(
        _mine("chat_item.fallback_text"), nullable=True
    )
    payload: Mapped[dict[str, Any]] = mapped_column(
        _mine("chat_item.payload", "json"), nullable=False
    )
    internal: Mapped[dict[str, Any]] = mapped_column(
        _mine("chat_item.internal", "json"), nullable=False, default=dict
    )
    refs: Mapped[Any] = mapped_column(
        BlindSet("chat_item.ref", keyed_by="person"), nullable=False, default=_refs_of_item
    )
    client_id: Mapped[str | None] = _col(
        Text,
        "A random id the sending device made up, so that a repeated request adds one message.",
        nullable=True,
    )
    expires_at: Mapped[datetime | None] = _when("Until when a card can be confirmed.")
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()

    __table_args__ = (
        UniqueConstraint("chat_id", "seq", name="uq_assistant_items_chat_seq"),
        UniqueConstraint("chat_id", "client_id", name="uq_assistant_items_chat_client_id"),
        CheckConstraint(
            "client_id ~ '^[A-Za-z0-9_-]{1,64}$'", name="ck_assistant_items_client_id"
        ),
        Index("ix_assistant_items_chat_version", "chat_id", "version"),
        Index("ix_assistant_items_refs", "refs", postgresql_using="gin"),
        Index(
            "ix_assistant_items_open_expiry",
            "expires_at",
            postgresql_where=text("state = 'open' AND expires_at IS NOT NULL"),
        ),
    )


class AssistantRun(Base):
    """One piece of work the assistant does in a chat, from a message of the
    person's until the model is done. Also the queue entry a worker claims,
    with a lease so that a run cut short by a restart is picked up again."""

    __tablename__ = "assistant_runs"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    chat_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assistant_chats.id", ondelete="CASCADE"),
        nullable=False,
        info=readable("Which chat."),
    )
    kind: Mapped[str] = _col(
        Text,
        "An answer to a message, or shortening the conversation.",
        nullable=False,
        default="message",
        server_default="message",
    )
    status: Mapped[str] = _col(
        Text,
        "Whether it waits, runs, waits for the person, is done, was stopped or failed.",
        nullable=False,
        default="queued",
        server_default="queued",
    )
    steps: Mapped[int] = _col(
        Integer, "How many steps it has taken.", nullable=False, default=0, server_default=text("0")
    )
    step_budget: Mapped[int] = _col(Integer, "How many steps it may take.", nullable=False)
    stop_requested: Mapped[bool] = _flag("Whether the person asked it to stop.", False)
    exempt: Mapped[bool] = _flag("Whether it counts against the person's monthly allowance.", False)
    timezone: Mapped[str | None] = mapped_column(_mine("chat_run.timezone"), nullable=True)
    pending: Mapped[dict[str, Any]] = mapped_column(
        _mine("chat_run.pending", "json"), nullable=False, default=dict
    )
    error: Mapped[str | None] = mapped_column(_mine("chat_run.error"), nullable=True)
    error_class: Mapped[str | None] = _col(
        Text, "The kind of failure, as a short code.", nullable=True
    )
    claimed_by: Mapped[str | None] = _col(
        Text, "Which worker process has it: a name the server makes up at start.", nullable=True
    )
    lease_until: Mapped[datetime | None] = _when(
        "Until when that worker may keep it before another takes over."
    )
    created_at: Mapped[datetime] = _created()
    started_at: Mapped[datetime | None] = _when("When it started.")
    finished_at: Mapped[datetime | None] = _when("When it finished.")

    __table_args__ = (
        CheckConstraint("kind IN ('message', 'compact')", name="ck_assistant_runs_kind"),
        CheckConstraint(
            "status IN ('queued', 'running', 'waiting', 'done', 'stopped', 'failed')",
            name="ck_assistant_runs_status",
        ),
        Index(
            "uq_assistant_runs_active_chat",
            "chat_id",
            unique=True,
            postgresql_where=text("status IN ('queued', 'running', 'waiting')"),
        ),
        Index("ix_assistant_runs_status_lease", "status", "lease_until"),
        _error_class_check("assistant_runs"),
    )


class AssistantModelMessage(Base):
    """The conversation as the model reads it: one provider message per row,
    its content stored exactly as sent or received. Append-only, and never
    returned by the API."""

    __tablename__ = "assistant_model_messages"

    id: Mapped[int] = _col(BigInteger, "A running number.", primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = _owner()
    chat_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assistant_chats.id", ondelete="CASCADE"),
        nullable=False,
        info=readable("Which chat."),
    )
    epoch: Mapped[int] = _col(
        Integer, "Which shortened version of the conversation it belongs to.", nullable=False
    )
    seq: Mapped[int] = _col(Integer, "Its place in the conversation.", nullable=False)
    role: Mapped[str] = _col(Text, "Whether the person or the model said it.", nullable=False)
    content: Mapped[Any] = mapped_column(
        _mine("chat_model_message.content", "json"), nullable=False
    )
    created_at: Mapped[datetime] = _created()

    __table_args__ = (
        UniqueConstraint(
            "chat_id", "epoch", "seq", name="uq_assistant_model_messages_chat_epoch_seq"
        ),
    )


class AssistantSecret(Base):
    """A value a person typed into a key field of a chat. Read only by the
    code that creates or tests an account with it. `value` is NULL once the
    secret is used up, expired or removed."""

    __tablename__ = "assistant_secrets"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    chat_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assistant_chats.id", ondelete="CASCADE"),
        nullable=False,
        info=readable("Which chat."),
    )
    name: Mapped[str] = mapped_column(_mine("chat_secret.name", blind="name_hash"), nullable=False)
    name_hash: Mapped[bytes] = mapped_column(
        _mine_hash("chat_secret.name"), nullable=False, default=blind_of("name")
    )
    value: Mapped[str | None] = mapped_column(_mine("chat_secret.value"), nullable=True)
    state: Mapped[str] = _col(
        Text,
        "Whether it is set, was used, expired, was removed or refused.",
        nullable=False,
        default="set",
        server_default="set",
    )
    used_for: Mapped[str | None] = mapped_column(_mine("chat_secret.used_for"), nullable=True)
    created_at: Mapped[datetime] = _created()
    expires_at: Mapped[datetime] = _col(
        DateTime(timezone=True), "Until when it may be used.", nullable=False
    )

    __table_args__ = (
        UniqueConstraint("chat_id", "name_hash", name="uq_assistant_secrets_chat_name"),
        CheckConstraint(
            "state IN ('set', 'used', 'expired', 'removed', 'refused')",
            name="ck_assistant_secrets_state",
        ),
        Index(
            "ix_assistant_secrets_expiry", "expires_at", postgresql_where=text("value IS NOT NULL")
        ),
    )


class AssistantAttachment(Base):
    """An image or document a person attached to a chat message. `data` is
    read only by the download route and by the code that builds the model's
    input; a list query never names it."""

    __tablename__ = "assistant_attachments"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    chat_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assistant_chats.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        info=readable("Which chat."),
    )
    filename: Mapped[str] = mapped_column(_mine("chat_attachment.filename"), nullable=False)
    content_type: Mapped[str] = _col(Text, "The kind of file: picture, PDF.", nullable=False)
    size_bytes: Mapped[int] = _col(Integer, "How large the file is.", nullable=False)
    data: Mapped[bytes] = mapped_column(
        _mine("chat_attachment.data", "bytes", compress=False), nullable=False
    )
    created_at: Mapped[datetime] = _created()

    __table_args__ = (
        _file_type("assistant_attachments"),
    )


class AssistantNotes(Base):
    """What the assistant keeps in mind about one person, as a page they can
    read and edit: `body` is what the person wrote, `assistant_body` the
    lines the assistant added itself."""

    __tablename__ = "assistant_notes"

    user_id: Mapped[uuid.UUID] = _owner(primary_key=True)
    body: Mapped[str] = mapped_column(_mine("assistant_notes.body"), nullable=False)
    assistant_body: Mapped[str] = mapped_column(
        _mine("assistant_notes.assistant_body"), nullable=False
    )
    updated_at: Mapped[datetime] = _updated()
