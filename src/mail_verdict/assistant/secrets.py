"""
The secrets of a chat: values a person typed into a key field.

A value is encrypted on its way in (core/encryption.py, the key provider
keys use) and decrypted by `reveal` alone. `reveal` is for the code that
writes an account's credentials into PostIMAP's tables and for nothing
else: whatever it returns must not reach a model input, an item, an event,
a response, an error text or a log line. Everything else that speaks about
a secret uses its name and its ChatSecret.

A value lives until an account holds its own copy (`mark_used`), a server
refuses it at sign-in (`mark_refused`), the person removes it (`forget`), or
`assistant.secret_lifetime_hours` pass; the row
stays behind with its state, so the chat can still say what became of it.
A value past its lifetime is never revealed, whether or not the expiry pass
(`expire_secrets_once`) has dropped it yet.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from mail_verdict.api.assistant_schemas import ChatSecret, SecretState
from mail_verdict.assistant.announce import announce_secrets
from mail_verdict.config.loader import get_config
from mail_verdict.core.encryption import EncryptionError, decrypt, encrypt
from mail_verdict.database.models import AssistantChat, AssistantSecret
from mail_verdict.settings.credentials import EncryptionUnavailableError
from mail_verdict.settings.service import get_settings_service

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection


class SecretMissing(LookupError):
    """No usable value is stored under that name in that chat: never set,
    used up, expired or removed. Carries the name only."""


def _encryption_key() -> str:
    return get_config().security.encryption_key


def _state(row: AssistantSecret, now: datetime) -> SecretState:
    """What became of a secret: a stored value past its lifetime is
    expired even before the expiry pass has dropped it."""
    if row.state == "set" and (row.encrypted_value is None or row.expires_at <= now):
        return "expired"
    return row.state  # type: ignore[return-value]


def _out(row: AssistantSecret, now: datetime) -> ChatSecret:
    return ChatSecret(
        name=row.name, state=_state(row, now), used_for=row.used_for,
        created_at=row.created_at, expires_at=row.expires_at,
    )


async def _announce(db: DatabaseConnection, chat_id: uuid.UUID) -> None:
    async with db.session() as session:
        user_id = await session.scalar(
            select(AssistantChat.user_id).where(AssistantChat.id == chat_id)
        )
    if user_id is not None:
        await announce_secrets(user_id, chat_id, await list_for_chat(db, chat_id))


async def store(
    db: DatabaseConnection, *, chat_id: uuid.UUID, name: str, value: SecretStr,
) -> ChatSecret:
    """
    Store a value under a name in a chat, replacing an earlier one, and
    announce the chat's secrets (assistant.secrets).

    Raises:
        EncryptionUnavailableError: No encryption key is configured
    """
    key = _encryption_key()
    if not key:
        raise EncryptionUnavailableError("ENCRYPTION_KEY must be configured to store a secret")
    encrypted = encrypt(value.get_secret_value(), key)
    now = datetime.now(timezone.utc)
    hours = get_settings_service().get("assistant")["secret_lifetime_hours"]
    fields = {
        "encrypted_value": encrypted, "state": "set", "used_for": None,
        "created_at": now, "expires_at": now + timedelta(hours=hours),
    }
    async with db.session() as session:
        row = (
            await session.execute(
                pg_insert(AssistantSecret)
                .values(id=uuid.uuid4(), chat_id=chat_id, name=name, **fields)
                .on_conflict_do_update(constraint="uq_assistant_secrets_chat_name", set_=fields)
                .returning(AssistantSecret)
            )
        ).scalar_one()
        result = _out(row, now)
    await _announce(db, chat_id)
    return result


async def list_for_chat(db: DatabaseConnection, chat_id: uuid.UUID) -> list[ChatSecret]:
    """The chat's secrets: names and states."""
    now = datetime.now(timezone.utc)
    async with db.session() as session:
        rows = (
            await session.execute(
                select(AssistantSecret)
                .where(AssistantSecret.chat_id == chat_id)
                .order_by(AssistantSecret.created_at, AssistantSecret.name)
            )
        ).scalars().all()
        return [_out(row, now) for row in rows]


async def _drop_value(
    db: DatabaseConnection, chat_id: uuid.UUID, name: str, state: SecretState,
    used_for: str | None,
) -> None:
    async with db.session() as session:
        changed = await session.scalar(
            update(AssistantSecret)
            .where(AssistantSecret.chat_id == chat_id, AssistantSecret.name == name)
            .values(encrypted_value=None, state=state, used_for=used_for)
            .returning(AssistantSecret.id)
        )
    if changed is None:
        raise SecretMissing(name)
    await _announce(db, chat_id)


async def forget(db: DatabaseConnection, *, chat_id: uuid.UUID, name: str) -> None:
    """
    Drop a secret's value; the row stays as `removed`.

    Raises:
        SecretMissing: The chat has no secret of that name
    """
    await _drop_value(db, chat_id, name, "removed", None)


async def mark_used(
    db: DatabaseConnection, *, chat_id: uuid.UUID, name: str, used_for: str,
) -> None:
    """Drop a secret's value once an account holds its own copy; the row
    stays as `used`, naming the account."""
    await _drop_value(db, chat_id, name, "used", used_for)


async def mark_refused(db: DatabaseConnection, *, chat_id: uuid.UUID, name: str) -> None:
    """Drop a value a server turned down at sign-in; the row stays as
    `refused` until a new value is saved under its name."""
    await _drop_value(db, chat_id, name, "refused", None)


async def reveal(db: DatabaseConnection, *, chat_id: uuid.UUID, name: str) -> SecretStr:
    """
    The value stored under a name. See the module docstring for who may
    call this.

    Raises:
        SecretMissing: Nothing usable is stored under that name
    """
    now = datetime.now(timezone.utc)
    async with db.session() as session:
        row = await session.scalar(
            select(AssistantSecret).where(
                AssistantSecret.chat_id == chat_id, AssistantSecret.name == name,
            )
        )
        if row is None or _state(row, now) != "set" or row.encrypted_value is None:
            raise SecretMissing(name)
        encrypted = row.encrypted_value
    key = _encryption_key()
    if not key:
        raise SecretMissing(name)
    try:
        return SecretStr(decrypt(encrypted, key))
    except EncryptionError:
        raise SecretMissing(name) from None


async def expire_secrets_once(db: DatabaseConnection) -> None:
    """Drop every value past its lifetime and announce the chats it
    belonged to."""
    async with db.session() as session:
        chat_ids = set(
            (
                await session.execute(
                    update(AssistantSecret)
                    .where(
                        AssistantSecret.encrypted_value.is_not(None),
                        AssistantSecret.expires_at <= datetime.now(timezone.utc),
                    )
                    .values(encrypted_value=None, state="expired")
                    .returning(AssistantSecret.chat_id)
                )
            ).scalars().all()
        )
    for chat_id in chat_ids:
        await _announce(db, chat_id)
