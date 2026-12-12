"""
0064_all_mail_role against the folder prefs 0063 holds: Gmail's All Mail
carrying the `archive` role every installation gave it, beside a role a
person set on another folder. All Mail loses the role and gets its name;
the person's role and an existing name survive.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.pg.test_migration_from_v1 import _POSTIMAP_STUBS, _upgrade

_PREVIOUS = "0063_assistant_followups"
_REVISION = "0064_all_mail_role"
_ALL_MAIL = uuid.uuid4()
_GERMAN_ALL_MAIL = uuid.uuid4()
_CHOSEN = uuid.uuid4()


async def _execute(url: str, statement: str, params: dict[str, Any] | None = None) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(statement), params or {})
    finally:
        await engine.dispose()


async def _prefs(url: str) -> dict[uuid.UUID, tuple[str | None, str | None]]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT folder_id, special_use_override, display_name FROM folder_prefs")
                )
            ).all()
    finally:
        await engine.dispose()
    return {row.folder_id: (row.special_use_override, row.display_name) for row in rows}


@pytest_asyncio.fixture()
async def db_at_previous(postgres_url: str) -> AsyncIterator[str]:
    """A throwaway database at 0063 with two All Mail folders made the
    Archive and a folder a person made the Archive by hand."""
    name = f"allmail0064_{uuid.uuid4().hex[:12]}"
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
    for folder_id, imap_name, separator, role in (
        (_ALL_MAIL, "[Gmail]/All Mail", "/", "all"),
        (_GERMAN_ALL_MAIL, "[Google Mail]/Alle Nachrichten", None, "all"),
        (_CHOSEN, "Done", "/", None),
    ):
        await _execute(
            url,
            "INSERT INTO folders (id, imap_name, separator, special_use) "
            "VALUES (:id, :name, :separator, :role)",
            {"id": folder_id, "name": imap_name, "separator": separator, "role": role},
        )
    await _execute(
        url,
        "INSERT INTO folder_prefs (folder_id, special_use_override, display_name) VALUES "
        "(:all_mail, 'archive', NULL), (:german, 'archive', 'Alles'), (:chosen, 'archive', NULL)",
        {"all_mail": _ALL_MAIL, "german": _GERMAN_ALL_MAIL, "chosen": _CHOSEN},
    )
    try:
        yield url
    finally:
        admin = create_async_engine(f"{admin_url}/postgres", isolation_level="AUTOCOMMIT")
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


@pytest.mark.asyncio
async def test_all_mail_stops_being_the_archive_and_a_chosen_archive_stays(
    db_at_previous: str,
) -> None:
    await _upgrade(db_at_previous, _REVISION)

    assert await _prefs(db_at_previous) == {
        _ALL_MAIL: (None, "All Mail"),
        _GERMAN_ALL_MAIL: (None, "Alles"),
        _CHOSEN: ("archive", None),
    }
