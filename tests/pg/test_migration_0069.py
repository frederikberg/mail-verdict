"""
0069_push_device_gates up and down, against a database whose devices were
registered before it: every one of them, and every device registered after it
without naming the switches, is out of reminders and invitations, and the
downgrade removes exactly what the upgrade added.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from alembic import command
from tests.pg.test_migration_from_v1 import _POSTIMAP_STUBS, _alembic_config, _upgrade

_PREVIOUS = "0068_calendar_reminders"
_REVISION = "0069_push_device_gates"
_USER = uuid.uuid4()
_OPTED_IN = uuid.uuid4()
_UNTOUCHED = uuid.uuid4()


async def _add_device(conn: AsyncConnection, device_id: uuid.UUID, extra: str = "") -> None:
    """A browser registered the way registration writes one: never naming the
    per-device switches, unless `extra` sets one."""
    columns, values = "id, endpoint, p256dh, auth, user_id", ":id, :endpoint, 'p', 'a', :u"
    if extra:
        columns, values = f"{columns}, reminders_enabled", f"{values}, {extra}"
    await conn.execute(
        text(f"INSERT INTO push_subscriptions ({columns}) VALUES ({values})"),
        {"id": device_id, "endpoint": f"https://push.example/{device_id}", "u": _USER},
    )


@pytest_asyncio.fixture()
async def db_at_previous(postgres_url: str) -> AsyncIterator[str]:
    """A throwaway database at 0068 with a user and two of their devices: one
    that switched reminders on, one that never touched the switch."""
    name = f"gates0069_{uuid.uuid4().hex[:12]}"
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
        await _add_device(conn, _OPTED_IN, "true")
        await _add_device(conn, _UNTOUCHED)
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


async def _switches(conn: AsyncConnection) -> dict[uuid.UUID, tuple[object, ...]]:
    rows = await conn.execute(
        text(
            "SELECT id, reminders_enabled, invitations_enabled, time_zone "
            "FROM push_subscriptions WHERE user_id = :u"
        ),
        {"u": _USER},
    )
    return {row[0]: tuple(row[1:]) for row in rows}


async def _insert_invitation_alert(conn: AsyncConnection) -> None:
    await conn.execute(
        text(
            "INSERT INTO alerts (id, kind, deliver_at, dedupe_key, user_id) "
            "VALUES (:id, 'invitation', now(), :key, :u)"
        ),
        {"id": uuid.uuid4(), "key": f"invitation:{uuid.uuid4()}", "u": _USER},
    )


@pytest.mark.asyncio
async def test_every_device_before_and_after_the_upgrade_is_out_of_both_kinds(
    db_at_previous: str,
) -> None:
    await _upgrade(db_at_previous, _REVISION)
    registered_after = uuid.uuid4()

    engine = create_async_engine(db_at_previous)
    try:
        async with engine.begin() as conn:
            await _add_device(conn, registered_after)
            await _insert_invitation_alert(conn)
            switches = await _switches(conn)
    finally:
        await engine.dispose()

    assert switches == {
        _OPTED_IN: (False, False, None),
        _UNTOUCHED: (False, False, None),
        registered_after: (False, False, None),
    }


@pytest.mark.asyncio
async def test_the_downgrade_removes_what_the_upgrade_added(db_at_previous: str) -> None:
    await _upgrade(db_at_previous, _REVISION)
    engine = create_async_engine(db_at_previous)
    try:
        async with engine.begin() as conn:
            await _insert_invitation_alert(conn)
    finally:
        await engine.dispose()

    await _downgrade(db_at_previous, _PREVIOUS)
    registered_after = uuid.uuid4()

    engine = create_async_engine(db_at_previous)
    try:
        async with engine.begin() as conn:
            columns = {
                row[0] for row in await conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'push_subscriptions'"
                    )
                )
            }
            invitations = (
                await conn.execute(text("SELECT count(*) FROM alerts WHERE kind = 'invitation'"))
            ).scalar_one()
            await _add_device(conn, registered_after)
            reminders = (
                await conn.execute(
                    text("SELECT reminders_enabled FROM push_subscriptions WHERE id = :id"),
                    {"id": registered_after},
                )
            ).scalar_one()
    finally:
        await engine.dispose()

    assert not {"invitations_enabled", "time_zone", "time_zone_changed_at"} & columns
    assert invitations == 0
    assert reminders is True
    await _upgrade(db_at_previous, "head")
