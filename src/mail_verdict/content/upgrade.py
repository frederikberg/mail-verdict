"""Runs the steps a person's stored content still needs (see the package)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from importlib import import_module

from sqlalchemy import select, text, update

from mail_verdict import content
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import User

logger = logging.getLogger(__name__)

Step = Callable[[DatabaseConnection, Scope], Awaitable[None]]

# Classid of the advisory locks taken per person while their steps run.
_LOCK_CLASS = 0x5EA1


def steps() -> dict[int, Step]:
    """Every step by the version it leads to."""
    return {
        number: import_module(f"{content.__name__}.{name}").run
        for number, name in sorted(content.found_steps().items())
    }


async def bring_up_to_date(
    db: DatabaseConnection, scope: Scope, by_version: dict[int, Step] | None = None,
) -> bool:
    """
    Run the steps a person's content still needs.

    Args:
        db: Database connection
        scope: The person's scope, unlocked
        by_version: The steps; those of this package unless a test names others

    Returns:
        Whether the content now has the newest format; False when another
        process is at it
    """
    by_version = steps() if by_version is None else by_version
    user_id = scope.require_user()
    async with db.lock_connection() as conn:
        key = {"class": _LOCK_CLASS, "person": str(user_id)}
        if not await conn.scalar(
            text("SELECT pg_try_advisory_lock(:class, hashtext(:person))"), key,
        ):
            return False
        try:
            async with db.session() as session:
                has = await session.scalar(
                    select(User.content_version).where(User.id == user_id)
                )
            for version in sorted(v for v in by_version if has is not None and v > has):
                with scope.unsealed():
                    await by_version[version](db, scope)
                async with db.session() as session:
                    await session.execute(
                        update(User).where(User.id == user_id).values(content_version=version)
                    )
                logger.info("Brought a person's content up to date", extra={"version": version})
        finally:
            await conn.execute(
                text("SELECT pg_advisory_unlock(:class, hashtext(:person))"), key,
            )
    return True
