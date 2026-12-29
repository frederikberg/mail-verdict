"""Seeding users and account ownership for the pg tests of per-user pipeline
documents. A user row must exist wherever `pipeline_revisions.user_id` is
written; an account runs its owner's document only once it has an owner."""

from __future__ import annotations

import uuid

from sqlalchemy import text

from mail_verdict.content import CURRENT_VERSION
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.seal.keys import bind_keys
from tests.helpers.sealed_pg import TEST_KEYS


async def insert_user(db: DatabaseConnection, *, role: str = "user") -> uuid.UUID:
    """A new user row, returning its id."""
    user_id = uuid.uuid4()
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO users (id, display_name, role, content_version) "
                "VALUES (:id, :name, :role, :version)"
            ),
            {
                "id": user_id, "name": f"user-{user_id}", "role": role,
                "version": CURRENT_VERSION,
            },
        )
    return user_id


def act_for(user_id: uuid.UUID) -> None:
    """Have the rest of an asynchronous test work with this person's keys, on
    any account. (A synchronous test shares its context with the next one: it
    takes the `owner_keys` fixture or `keys_of`.)"""
    bind_keys(TEST_KEYS.ring_of_everything(user_id))


async def own_account(db: DatabaseConnection, account_id: uuid.UUID, user_id: uuid.UUID) -> None:
    """Make `user_id` the owner of an account seeded directly in SQL."""
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO account_owners (account_id, user_id) VALUES (:a, :u) "
                "ON CONFLICT (account_id) DO UPDATE SET user_id = :u"
            ),
            {"a": account_id, "u": user_id},
        )
