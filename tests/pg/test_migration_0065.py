"""
0065_own_address_identity against the accounts 0064 holds: one with
identities of its own choosing and none for its sign-in address, one that
already has it (in another case), one signing in with a login that is not an
address, one whose outgoing sign-in is the address, and one of an owner with no
identities at all. Each gets the address it lacks as a non-default identity
and nothing else changes.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.pg.test_migration_from_v1 import _POSTIMAP_STUBS, _upgrade

_PREVIOUS = "0064_all_mail_role"
_REVISION = "0065_own_address_identity"
_OWNER = uuid.uuid4()
_NEWCOMER = uuid.uuid4()
_ALIASED, _COVERED, _LOGIN, _SMTP, _BARE = (uuid.uuid4() for _ in range(5))


@pytest_asyncio.fixture()
async def db_at_previous(postgres_url: str) -> AsyncIterator[str]:
    """A throwaway database at 0064 holding the five accounts."""
    name = f"ownaddr0065_{uuid.uuid4().hex[:12]}"
    admin_url = postgres_url.rsplit("/", 1)[0]
    admin = create_async_engine(f"{admin_url}/postgres", isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    await admin.dispose()

    url = f"{admin_url}/{name}"
    stubs = _POSTIMAP_STUBS + "CREATE TABLE dav_accounts (id uuid PRIMARY KEY, name text);"
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        for statement in filter(None, (s.strip() for s in stubs.split(";"))):
            await conn.execute(text(statement))
    await engine.dispose()

    await _upgrade(url, _PREVIOUS)
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO users (id, display_name, role) VALUES (:id, 'Ada Lovelace', 'user')"),
            {"id": _OWNER},
        )
        await conn.execute(
            text("INSERT INTO users (id, display_name, role) VALUES (:id, 'Grace Hopper', 'user')"),
            {"id": _NEWCOMER},
        )
        for account_id, imap_user, smtp_user in (
            (_ALIASED, "ada@example.com", None),
            (_COVERED, "ada@example.org", None),
            (_LOGIN, "ada", None),
            (_SMTP, "ada", "mail@example.net"),
            (_BARE, "bare@example.com", None),
        ):
            await conn.execute(
                text(
                    "INSERT INTO accounts (id, name, imap_user, smtp_user) "
                    "VALUES (:id, :name, :imap_user, :smtp_user)"
                ),
                {
                    "id": account_id, "name": f"{_OWNER}/{account_id}",
                    "imap_user": imap_user, "smtp_user": smtp_user,
                },
            )
            await conn.execute(
                text("INSERT INTO account_owners (account_id, user_id) VALUES (:a, :u)"),
                {"a": account_id, "u": _NEWCOMER if account_id == _BARE else _OWNER},
            )
        for account_id, email, display_name, is_default in (
            (_ALIASED, "alias@example.com", "Ada L.", True),
            (_COVERED, "ADA@example.org", "Ada", True),
            (_LOGIN, "ada@example.io", "Ada L.", True),
            (_SMTP, "other@example.net", None, True),
        ):
            await conn.execute(
                text(
                    "INSERT INTO identities (account_id, email, display_name, is_default) "
                    "VALUES (:a, :e, :n, :d)"
                ),
                {"a": account_id, "e": email, "n": display_name, "d": is_default},
            )
    await engine.dispose()
    try:
        yield url
    finally:
        admin = create_async_engine(f"{admin_url}/postgres", isolation_level="AUTOCOMMIT")
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


async def _identities(url: str) -> dict[uuid.UUID, set[tuple[str, str | None, bool]]]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT account_id, email, display_name, is_default FROM identities")
                )
            ).all()
    finally:
        await engine.dispose()
    found: dict[uuid.UUID, set[tuple[str, str | None, bool]]] = {}
    for row in rows:
        found.setdefault(row.account_id, set()).add((row.email, row.display_name, row.is_default))
    return found


@pytest.mark.asyncio
async def test_every_account_gains_the_address_it_signs_in_with(db_at_previous: str) -> None:
    await _upgrade(db_at_previous, _REVISION)

    assert await _identities(db_at_previous) == {
        _ALIASED: {("alias@example.com", "Ada L.", True), ("ada@example.com", "Ada L.", False)},
        _COVERED: {("ADA@example.org", "Ada", True)},
        _LOGIN: {("ada@example.io", "Ada L.", True)},
        _SMTP: {("other@example.net", None, True), ("mail@example.net", "Ada L.", False)},
        _BARE: {("bare@example.com", "Grace Hopper", False)},
    }
