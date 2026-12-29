"""
A person's named secrets: sealed with their own key, write-only through the API.

Nothing here or in the API built on it returns a value; the one reader of
values is the webhook delivery worker, through `resolve_many`, which opens them
fresh on every call. Two people may use one name for different values.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import delete, func, literal_column, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from mail_verdict.database.models import Secret
from mail_verdict.seal.errors import ForeignValue, SealBroken
from mail_verdict.webhooks.spec import SECRET_NAME

if TYPE_CHECKING:
    from collections.abc import Iterable

    from mail_verdict.database.connection import DatabaseConnection

logger = logging.getLogger(__name__)


class SecretUnavailableError(Exception):
    """A referenced secret is not stored, or cannot be opened. Carries
    the secret's name only."""


@dataclass(frozen=True)
class SecretInfo:
    """What the API may say about a secret: never its value."""

    id: uuid.UUID
    name: str
    created_at: datetime
    updated_at: datetime


def _require_valid_name(name: str) -> None:
    if not SECRET_NAME.match(name):
        raise ValueError("secret name must start with a letter and use letters, digits or '_'")


class SecretRepository:
    """CRUD for the secrets table, for the person whose keys are bound."""

    def __init__(self, db: DatabaseConnection) -> None:
        """
        Args:
            db: Database connection
        """
        self._db = db

    async def put(self, user_id: uuid.UUID, name: str, value: str) -> bool:
        """
        Store a secret of a person's, replacing any existing one of that name.

        Returns:
            True when the name is new, False when it replaced a value

        Raises:
            ValueError: the name is not a valid secret name or the value is empty
        """
        _require_valid_name(name)
        if not value:
            raise ValueError("a secret's value must not be empty")
        insert = pg_insert(Secret).values(user_id=user_id, name=name, value=value)
        async with self._db.session() as session:
            created = await session.scalar(
                insert.on_conflict_do_update(
                    index_elements=["user_id", "name_hash"],
                    set_={"value": insert.excluded.value, "updated_at": func.now()},
                ).returning(literal_column("(xmax = 0)"))
            )
        logger.info("Secret stored", extra={"user_id": user_id})
        return bool(created)

    async def delete(self, user_id: uuid.UUID, secret_id: uuid.UUID) -> bool:
        """Remove a secret. Returns whether one existed."""
        async with self._db.session() as session:
            result = await session.execute(
                delete(Secret).where(Secret.user_id == user_id, Secret.id == secret_id)
                .execution_options(synchronize_session=False)
            )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def list_all(self, user_id: uuid.UUID) -> list[SecretInfo]:
        """Every secret of a person's, id, name and timestamps, by name."""
        async with self._db.session() as session:
            rows = (
                await session.execute(
                    select(Secret.id, Secret.name, Secret.created_at, Secret.updated_at)
                    .where(Secret.user_id == user_id)
                )
            ).all()
        return sorted(
            (SecretInfo(r.id, r.name, r.created_at, r.updated_at) for r in rows),
            key=lambda s: s.name,
        )

    async def resolve_many(self, user_id: uuid.UUID, names: Iterable[str]) -> dict[str, str]:
        """
        Open a person's named secrets, fresh.

        Raises:
            SecretUnavailableError: a name is not stored, or its value cannot
                be opened
        """
        wanted = list(dict.fromkeys(names))
        if not wanted:
            return {}
        resolved: dict[str, str] = {}
        async with self._db.session() as session:
            for name in wanted:
                try:
                    value = await session.scalar(
                        select(Secret.value).where(Secret.user_id == user_id, Secret.name == name)
                    )
                except (ForeignValue, SealBroken) as exc:
                    raise SecretUnavailableError(f"secret {name!r} cannot be opened") from exc
                if value is None:
                    raise SecretUnavailableError(f"secret {name!r} is not set")
                resolved[name] = value
        return resolved


_secret_repo: SecretRepository | None = None


def init_secret_repo(db: DatabaseConnection) -> SecretRepository:
    """Initialize the global secret repository."""
    global _secret_repo
    _secret_repo = SecretRepository(db)
    return _secret_repo


def get_secret_repo() -> SecretRepository:
    """Get the global secret repository.

    Raises:
        RuntimeError: If not initialized
    """
    if _secret_repo is None:
        raise RuntimeError("SecretRepository not initialized")
    return _secret_repo


def reset_secret_repo() -> None:
    """Reset the global repository. Useful for testing."""
    global _secret_repo
    _secret_repo = None
