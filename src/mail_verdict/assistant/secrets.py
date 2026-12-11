"""
The secrets of a chat: values a person typed into a key field.

A value is encrypted on its way in (core/encryption.py, the key provider
keys use) and decrypted by `reveal` alone. `reveal` is for the code that
writes an account's credentials into PostIMAP's tables and for nothing
else: whatever it returns must not reach a model input, an item, an event,
a response, an error text or a log line. Everything else that speaks about
a secret uses its name and its ChatSecret.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from pydantic import SecretStr

from mail_verdict.api.assistant_schemas import ChatSecret

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection


class SecretMissing(LookupError):
    """No usable value is stored under that name in that chat: never set,
    used up, expired or removed. Carries the name only."""


async def store(
    db: DatabaseConnection, *, chat_id: uuid.UUID, name: str, value: SecretStr,
) -> ChatSecret:
    """
    Store a value under a name in a chat, replacing an earlier one, and
    announce the chat's secrets (assistant.secrets).

    Raises:
        EncryptionUnavailableError: No encryption key is configured
    """
    raise NotImplementedError


async def list_for_chat(db: DatabaseConnection, chat_id: uuid.UUID) -> list[ChatSecret]:
    """The chat's secrets: names and states."""
    raise NotImplementedError


async def forget(db: DatabaseConnection, *, chat_id: uuid.UUID, name: str) -> None:
    """Drop a secret's value; the row stays as `removed`."""
    raise NotImplementedError


async def mark_used(
    db: DatabaseConnection, *, chat_id: uuid.UUID, name: str, used_for: str,
) -> None:
    """Drop a secret's value once an account holds its own copy; the row
    stays as `used`, naming the account."""
    raise NotImplementedError


async def reveal(db: DatabaseConnection, *, chat_id: uuid.UUID, name: str) -> SecretStr:
    """
    The value stored under a name. See the module docstring for who may
    call this.

    Raises:
        SecretMissing: Nothing usable is stored under that name
    """
    raise NotImplementedError
