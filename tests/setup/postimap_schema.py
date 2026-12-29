"""
PostIMAP's tables for a test database, without running PostIMAP.

`postimap_schema.sql` is the schema PostIMAP's own migration installs. A test
that needs its tables and none of its syncing installs the file and then runs
this server's migrations, in the order a deployment does.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy.ext.asyncio import create_async_engine

_SCHEMA = Path(__file__).with_name("postimap_schema.sql")

# The role is cluster-wide: every test database of one server shares it.
_ROLE = """
DO $$
BEGIN
    CREATE ROLE postimap_app NOLOGIN;
EXCEPTION WHEN duplicate_object THEN
    NULL;
END
$$
"""


async def install_postimap_schema(database_url: str) -> None:
    """Create PostIMAP's tables, functions, triggers and grants in an empty
    database."""
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            raw = await connection.get_raw_connection()
            assert raw.driver_connection is not None
            await raw.driver_connection.execute(_ROLE)
            await raw.driver_connection.execute(_SCHEMA.read_text())
    finally:
        await engine.dispose()
