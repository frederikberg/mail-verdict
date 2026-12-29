"""
PostIMAP's tables for a test database, without running PostIMAP.

`postimap_schema.sql` is the schema PostIMAP's own migration installs. A test
that needs its tables and none of its syncing installs the file and then runs
this server's migrations, in the order a deployment does.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from mail_verdict.auth.bootstrap import ensure_owner
from mail_verdict.config.loader import DatabaseConfig
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.postimap.contract import SUPPORTED_CONTRACT_VERSION
from tests.setup.migrations import run_migrations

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


async def create_database(server_url: str, name: str) -> str:
    """
    A database of its own, holding both services' tables, installed in the
    order a deployment installs them, and the instance owner.

    Args:
        server_url: Any database of the server
        name: The new database

    Returns:
        Its url
    """
    admin = create_async_engine(server_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        await connection.execute(text(f'CREATE DATABASE "{name}"'))
    await admin.dispose()
    url = f"{server_url.rsplit('/', 1)[0]}/{name}"
    await install_postimap_schema(url)
    await run_migrations(url)
    # On an engine of its own: a test that drives a TestClient runs the global
    # pool on another loop, so nothing may have used it before.
    db = DatabaseConnection(
        DatabaseConfig(url=url, pool_size=1, max_overflow=0, reserved_for_requests=0)
    )
    await db.init()
    await ensure_owner(db, [])
    async with db.session() as session:
        # What PostIMAP writes when it starts; the server is not ready before.
        await session.execute(text(
            "INSERT INTO postimap_info (contract_version, service_version) "
            "VALUES (:contract, '2.0.0') ON CONFLICT DO NOTHING"
        ), {"contract": SUPPORTED_CONTRACT_VERSION})
    await db.close()
    return url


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
