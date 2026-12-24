"""
0070_intake_ends_at up and down, against a database whose invitation mails
were taken in before it: every row keeps what it said and has no end until the
invitations list works one out, a row written after it carries its end, and
the downgrade leaves the rows as they were.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from alembic import command
from tests.pg.test_migration_from_v1 import _POSTIMAP_STUBS, _alembic_config, _upgrade

_PREVIOUS = "0069_push_device_gates"
_REVISION = "0070_intake_ends_at"
_ACCOUNT = uuid.uuid4()
_BEFORE = {uuid.uuid4(): ("unlinked", "REQUEST"), uuid.uuid4(): ("pending_review", "CANCEL")}


async def _add_intake(
    conn: AsyncConnection, intake_id: uuid.UUID, status: str, method: str, extra: str = "",
) -> None:
    columns = "id, account_id, msg_key, ical_uid, method, status"
    values = ":id, :a, :k, :u, :m, :s"
    if extra:
        columns, values = f"{columns}, ends_at", f"{values}, {extra}"
    await conn.execute(
        text(f"INSERT INTO calendar_intake ({columns}) VALUES ({values})"),
        {
            "id": intake_id, "a": _ACCOUNT, "k": f"<{intake_id}@example.com>",
            "u": f"{intake_id}@example.com", "m": method, "s": status,
        },
    )


async def _rows(conn: AsyncConnection) -> dict[uuid.UUID, tuple[object, ...]]:
    rows = await conn.execute(
        text("SELECT * FROM calendar_intake WHERE account_id = :a"), {"a": _ACCOUNT},
    )
    return {row.id: tuple(row._mapping.items()) for row in rows}


@pytest_asyncio.fixture()
async def db_at_previous(postgres_url: str) -> AsyncIterator[str]:
    """A throwaway database at 0069 holding an invitation in no calendar and
    a cancellation waiting to be confirmed, as intake wrote them then."""
    name = f"intake0070_{uuid.uuid4().hex[:12]}"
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
        for intake_id, (status, method) in _BEFORE.items():
            await _add_intake(conn, intake_id, status, method)
    await engine.dispose()
    try:
        yield url
    finally:
        admin = create_async_engine(f"{admin_url}/postgres", isolation_level="AUTOCOMMIT")
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


@pytest.mark.asyncio
async def test_rows_from_before_have_no_end_and_a_new_row_carries_one(
    db_at_previous: str,
) -> None:
    engine = create_async_engine(db_at_previous)
    try:
        async with engine.connect() as conn:
            before = await _rows(conn)
    finally:
        await engine.dispose()
    assert set(before) == set(_BEFORE)

    await _upgrade(db_at_previous, _REVISION)
    written_after = uuid.uuid4()
    engine = create_async_engine(db_at_previous)
    try:
        async with engine.begin() as conn:
            await _add_intake(
                conn, written_after, "unlinked", "REQUEST", "'2027-03-01T10:00:00+00:00'",
            )
            after = await _rows(conn)
    finally:
        await engine.dispose()

    for intake_id, columns in before.items():
        assert dict(after[intake_id]) == {**dict(columns), "ends_at": None}
    assert dict(after[written_after])["ends_at"] == datetime(2027, 3, 1, 10, tzinfo=UTC)


@pytest.mark.asyncio
async def test_the_downgrade_leaves_every_row_as_it_was(db_at_previous: str) -> None:
    engine = create_async_engine(db_at_previous)
    try:
        async with engine.connect() as conn:
            before = await _rows(conn)
    finally:
        await engine.dispose()

    await _upgrade(db_at_previous, _REVISION)
    await asyncio.to_thread(command.downgrade, _alembic_config(db_at_previous), _PREVIOUS)

    engine = create_async_engine(db_at_previous)
    try:
        async with engine.connect() as conn:
            assert await _rows(conn) == before
    finally:
        await engine.dispose()
