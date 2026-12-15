"""
A person's own Anthropic key for their assistant chats.

Stored encrypted with the server's encryption key in
`users.assistant_api_key_encrypted`, written through PUT and DELETE
/api/me/assistant-key, and never returned: a client learns only whether one
is stored and its last four characters. With one stored, the person's chats
are billed to it (assistant/model.py's build_model), the monthly allowance
does not apply to them (usage/allowance.py), and their calls are recorded
under OWN_KEY_PURPOSE. A refused or exhausted personal key is told to that
person in their chat and to nobody else.

A stored key that no longer decrypts (the server's encryption key changed)
leaves the assistant unavailable to that person, `own_key_unreadable`,
until they enter it again or remove it: their chats never fall back to the
instance's key on their own.

A key is used only while the instance's assistant runs on Anthropic
(applies()): on an OpenAI-compatible provider a stored key is kept but not
read, the allowance applies, and no new key is taken.
"""

from __future__ import annotations

import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

import anthropic
from sqlalchemy import select, update

from mail_verdict.config.loader import get_config
from mail_verdict.core.encryption import EncryptionError, decrypt, encrypt
from mail_verdict.database.models import User
from mail_verdict.settings.credentials import EncryptionUnavailableError

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

# How long the check of a key being saved may take.
_CHECK_TIMEOUT_SECONDS = 15.0


# When each person's recent checks started, for allow_check.
_recent_checks: defaultdict[uuid.UUID, deque[float]] = defaultdict(deque)


class KeyUnreadable(Exception):
    """A stored key does not decrypt under the server's encryption key."""


class KeyRefused(Exception):
    """Anthropic refused the key being saved. `provider_said` is its own
    explanation, without the key."""

    def __init__(self, provider_said: str | None) -> None:
        super().__init__(provider_said or "refused")
        self.provider_said = provider_said


@dataclass(frozen=True)
class KeyStatus:
    """Whether a key is stored, and its last four characters (None when it
    does not decrypt)."""

    configured: bool
    hint: str | None


def applies(provider: str) -> bool:
    """Whether a person's own key is used with the assistant's provider:
    Anthropic (and the keyless stand-in, `fake`), never an OpenAI-compatible
    one."""
    from mail_verdict.assistant.model import OPENAI_COMPATIBLE

    return provider.lower() not in OPENAI_COMPATIBLE


def has_unusable_characters(key: str) -> bool:
    """Whether the key holds whitespace or a control character. No key has
    one, and one reaching the provider's client fails there as a connection
    error, which the check would read as "provider unreachable" and save."""
    return any(c.isspace() or not c.isprintable() for c in key)


def allow_check(user_id: uuid.UUID, per_minute: int) -> bool:
    """Whether this person may have a key checked with the provider now,
    counting the attempt: at most `per_minute` in any minute."""
    now = time.monotonic()
    recent = _recent_checks[user_id]
    while recent and now - recent[0] >= 60:
        recent.popleft()
    if len(recent) >= per_minute:
        return False
    recent.append(now)
    return True


def _hint(key: str) -> str:
    return key[-4:] if len(key) >= 4 else "***"


async def stored_key(db: DatabaseConnection, user_id: uuid.UUID) -> str | None:
    """
    The person's key in plain text, or None when they stored none.

    Raises:
        KeyUnreadable: A key is stored and does not decrypt
    """
    async with db.session() as session:
        encrypted = await session.scalar(
            select(User.assistant_api_key_encrypted).where(User.id == user_id)
        )
    if encrypted is None:
        return None
    secret = get_config().security.encryption_key
    if not secret:
        raise KeyUnreadable(str(user_id))
    try:
        return decrypt(encrypted, secret)
    except EncryptionError as exc:
        raise KeyUnreadable(str(user_id)) from exc


async def key_status(db: DatabaseConnection, user_id: uuid.UUID) -> KeyStatus:
    """Whether the person stored a key, never the key."""
    try:
        key = await stored_key(db, user_id)
    except KeyUnreadable:
        return KeyStatus(configured=True, hint=None)
    return KeyStatus(configured=key is not None, hint=_hint(key) if key else None)


async def check_key(key: str, model: str) -> None:
    """
    Ask Anthropic whether the key may use the assistant's model. Only a
    refusal of the key counts: a provider that cannot be reached right now
    says nothing about the key, and it is saved.

    Raises:
        KeyRefused: The key is invalid, or may not use the model
    """
    from mail_verdict.assistant.model import provider_said

    client = anthropic.AsyncAnthropic(
        api_key=key, timeout=_CHECK_TIMEOUT_SECONDS, max_retries=0,
    )
    try:
        await client.models.retrieve(model)
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError,
            anthropic.NotFoundError) as exc:
        raise KeyRefused(provider_said(exc, key)) from exc
    except anthropic.APIError:
        return
    finally:
        await client.close()


async def store_key(db: DatabaseConnection, user_id: uuid.UUID, key: str) -> KeyStatus:
    """
    Encrypt and store the person's key, replacing any earlier one.

    Raises:
        EncryptionUnavailableError: The server has no encryption key
    """
    secret = get_config().security.encryption_key
    if not secret:
        raise EncryptionUnavailableError("ENCRYPTION_KEY must be configured to store a key")
    async with db.session() as session:
        await session.execute(
            update(User).where(User.id == user_id)
            .values(assistant_api_key_encrypted=encrypt(key, secret))
        )
    return KeyStatus(configured=True, hint=_hint(key))


async def clear_key(db: DatabaseConnection, user_id: uuid.UUID) -> None:
    """Remove the person's key; their chats go back to the instance's key
    and their allowance."""
    async with db.session() as session:
        await session.execute(
            update(User).where(User.id == user_id).values(assistant_api_key_encrypted=None)
        )
