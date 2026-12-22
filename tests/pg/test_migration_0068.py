"""
0068_calendar_reminders up and down, against a database that holds a calendar's
preferences and a user: the preferences keep every value they had and gain an
undecided "Reminders from this calendar", the two new tables take rows, and the
downgrade removes exactly what the upgrade added.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command
from tests.pg.test_migration_from_v1 import _POSTIMAP_STUBS, _alembic_config, _upgrade

_PREVIOUS = "0067_assistant_own_key"
_REVISION = "0068_calendar_reminders"
_USER = uuid.uuid4()
_CALENDAR = uuid.uuid4()


@pytest_asyncio.fixture()
async def db_at_previous(postgres_url: str) -> AsyncIterator[str]:
    """A throwaway database at 0067 with a user and one calendar's prefs."""
    name = f"reminders0068_{uuid.uuid4().hex[:12]}"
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
            {"id": _USER},
        )
        await conn.execute(
            text(
                "INSERT INTO calendar_prefs (collection_id, is_visible, is_enabled, "
                "default_reminder_minutes, reminders_enabled) VALUES (:c, false, true, 30, true)"
            ),
            {"c": _CALENDAR},
        )
    await engine.dispose()
    try:
        yield url
    finally:
        admin = create_async_engine(f"{admin_url}/postgres", isolation_level="AUTOCOMMIT")
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


async def _downgrade(url: str, revision: str) -> None:
    await asyncio.to_thread(command.downgrade, _alembic_config(url), revision)


async def _tables(url: str) -> set[str]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public'"
                )
            )
            return {row[0] for row in rows}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_the_upgrade_keeps_a_calendar_s_preferences_and_adds_what_reminders_need(
    db_at_previous: str,
) -> None:
    await _upgrade(db_at_previous, _REVISION)

    engine = create_async_engine(db_at_previous)
    try:
        async with engine.begin() as conn:
            prefs = (
                await conn.execute(
                    text(
                        "SELECT is_visible, is_enabled, default_reminder_minutes, "
                        "reminders_enabled, notify_reminders FROM calendar_prefs "
                        "WHERE collection_id = :c"
                    ),
                    {"c": _CALENDAR},
                )
            ).one()
            await conn.execute(
                text(
                    "INSERT INTO calendar_event_sources (object_id, account_id, msg_key) "
                    "VALUES (:o, :a, '<a@example.com>')"
                ),
                {"o": uuid.uuid4(), "a": uuid.uuid4()},
            )
            await conn.execute(
                text("INSERT INTO invitation_set_aside (user_id, item) VALUES (:u, 'event:x')"),
                {"u": _USER},
            )
        with pytest.raises(IntegrityError) as refused:
            async with engine.begin() as conn:
                await conn.execute(
                    text("INSERT INTO invitation_set_aside (user_id, item) VALUES (:u, 'event:x')"),
                    {"u": uuid.uuid4()},
                )
    finally:
        await engine.dispose()

    assert tuple(prefs) == (False, True, 30, True, None)
    assert "violates foreign key constraint" in str(refused.value)


@pytest.mark.asyncio
async def test_the_downgrade_removes_what_the_upgrade_added(db_at_previous: str) -> None:
    before = await _tables(db_at_previous)
    await _upgrade(db_at_previous, _REVISION)
    await _downgrade(db_at_previous, _PREVIOUS)

    engine = create_async_engine(db_at_previous)
    try:
        async with engine.connect() as conn:
            columns = {
                row[0] for row in await conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'calendar_prefs'"
                    )
                )
            }
            kept = (
                await conn.execute(
                    text(
                        "SELECT default_reminder_minutes FROM calendar_prefs "
                        "WHERE collection_id = :c"
                    ),
                    {"c": _CALENDAR},
                )
            ).scalar_one()
    finally:
        await engine.dispose()

    assert await _tables(db_at_previous) == before
    assert "notify_reminders" not in columns
    assert kept == 30
    await _upgrade(db_at_previous, "head")
