"""
A person's own Anthropic key for their assistant chats.

Sealed with the person's own keys in `users.assistant_api_key`, so it is
used while they are unlocked and by nobody else; written through PUT and
DELETE /api/me/assistant-key, and never returned: a client learns only whether one
is stored and its last four characters. With one stored, the person's chats
are billed to it (assistant/model.py's build_model), the monthly allowance
does not apply to them (usage/allowance.py), and their calls are recorded
under OWN_KEY_PURPOSE. A refused or exhausted personal key is told to that
person in their chat and to nobody else.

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

from mail_verdict.core.provider_address import ANTHROPIC_BASE_URL
from mail_verdict.database.models import User

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

# How long the check of a key being saved may take.
_CHECK_TIMEOUT_SECONDS = 15.0


# When each person's recent checks started, for allow_check.
_recent_checks: defaultdict[uuid.UUID, deque[float]] = defaultdict(deque)


class KeyRefused(Exception):
    """Anthropic refused the key being saved. `provider_said` is its own
    explanation, without the key."""

    def __init__(self, provider_said: str | None) -> None:
        super().__init__(provider_said or "refused")
        self.provider_said = provider_said


@dataclass(frozen=True)
class KeyStatus:
    """Whether a key is stored, and its last four characters."""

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
    """The person's key in plain text, or None when they stored none. Needs
    their keys, like everything of theirs."""
    async with db.session() as session:
        key: str | None = await session.scalar(
            select(User.assistant_api_key).where(User.id == user_id)
        )
    return key


async def key_status(db: DatabaseConnection, user_id: uuid.UUID) -> KeyStatus:
    """Whether the person stored a key, never the key."""
    key = await stored_key(db, user_id)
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
        api_key=key, base_url=ANTHROPIC_BASE_URL, timeout=_CHECK_TIMEOUT_SECONDS, max_retries=0,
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
    """Store the person's key, replacing any earlier one."""
    await _write_key(db, user_id, key)
    return KeyStatus(configured=True, hint=_hint(key))


async def clear_key(db: DatabaseConnection, user_id: uuid.UUID) -> None:
    """Remove the person's key; their chats go back to the instance's key
    and their allowance."""
    await _write_key(db, user_id, None)


async def _write_key(db: DatabaseConnection, user_id: uuid.UUID, key: str | None) -> None:
    async with db.session() as session:
        await session.execute(
            update(User).where(User.id == user_id).values(assistant_api_key=key)
        )
