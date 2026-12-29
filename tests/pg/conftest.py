"""
pg-layer fixtures: a database with PostIMAP's tables and this server's own,
zero accounts. `migrated_db` has no PostIMAP running beside it -- nothing
syncs, sends or changes an account's state behind a test's back; a test of
the two services together takes `synced_db`. Every test under tests/pg/ is
auto-marked `pg` by the root conftest's pytest_collection_modifyitems.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import cast

import pytest
import pytest_asyncio
from sqlalchemy import (
    Column,
    DateTime,
    Integer,
    MetaData,
    SmallInteger,
    Table,
    Text,
    Uuid,
    text,
)
from sqlalchemy.exc import ProgrammingError
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer

from mail_verdict.config.loader import DatabaseConfig, get_config, reset_config
from mail_verdict.database.connection import DatabaseConnection, close_database, init_database
from mail_verdict.orders import model_calls
from mail_verdict.orders.documents import close_extraction_pool
from mail_verdict.processes import search as processes_search
from mail_verdict.processes.search import set_search_client
from mail_verdict.seal.guard import watch
from mail_verdict.seal.keeper import KeyService, set_key_service
from mail_verdict.seal.keys import set_unlocked, unsealed
from tests.helpers.orders_pg import ModelStub
from tests.helpers.sealed_pg import TEST_KEYS, SeededKeyService
from tests.helpers.search_files import SearchFiles
from tests.setup.migrations import run_migrations
from tests.setup.postimap_schema import create_database

_TABLES_DB = "tables_only"

# A LOGIN role carrying nothing but GRANT postimap_app -- the actual write
# boundary a production deployment runs under (consumer-contract.md:
# "GRANT postimap_app TO your_app_role"). Every other pg fixture connects
# as the Postgres owner, so a write to a column outside the contract would
# pass silently there; this is the one connection that would catch it.
_RESTRICTED_ROLE = "mailverdict_test_app"
_RESTRICTED_PASSWORD = "restricted-test-role"  # noqa: S105 -- throwaway, container-local only


@pytest.fixture(scope="session")
def tables_url(postgres_url: str) -> str:
    """A database holding PostIMAP's tables and this server's, without PostIMAP."""
    return asyncio.run(create_database(postgres_url, _TABLES_DB))


@pytest.fixture(scope="session")
def search_directory(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Where the search files are, for as long as the database: a file made
    anew for each test would be filled with what every one before it seeded."""
    return tmp_path_factory.mktemp("search")


@pytest_asyncio.fixture()
async def migrated_db(tables_url: str, search_directory: Path) -> AsyncIterator[DatabaseConnection]:
    """The global DatabaseConnection to a database holding both schemas and
    the owner's row, with everybody unlocked (`TEST_KEYS`) and searches
    answered from search files of the test's own (`search_files`)."""
    async with _connected(tables_url) as db:
        files = SearchFiles(db, search_directory)
        set_search_client(files)
        try:
            yield db
        finally:
            set_search_client(None)
            await files.writer.stop()


@pytest.fixture()
def search_files(migrated_db: DatabaseConnection) -> SearchFiles:
    """What answers searches in this test."""
    client = processes_search._client
    assert isinstance(client, SearchFiles)
    return client


@pytest_asyncio.fixture()
async def synced_db(
    postgres_url: str, postimap_container: DockerContainer,
) -> AsyncIterator[DatabaseConnection]:
    """Another database, beside a running PostIMAP that installed its own
    tables there."""
    await run_migrations(postgres_url)
    async with _connected(postgres_url) as db:
        yield db


@asynccontextmanager
async def _connected(url: str) -> AsyncIterator[DatabaseConnection]:
    db = await init_database_for_url(url)
    set_unlocked(TEST_KEYS)
    set_key_service(cast(KeyService, SeededKeyService()))
    computed_on: list[str] = []
    watch(db.engine.sync_engine, lambda offence, _statement: computed_on.append(offence))
    try:
        yield db
    finally:
        set_key_service(None)
        await close_database()
        reset_config()
    assert not computed_on, f"the database was asked to compute on sealed columns: {computed_on}"


@pytest.fixture()
def owner_keys() -> Iterator[None]:
    """Opens every seeded account's content for a test that calls an endpoint
    function directly, where no request resolves a scope."""
    with unsealed(TEST_KEYS.ring_of_everything()):
        yield


@pytest.fixture()
def instance_key(monkeypatch: pytest.MonkeyPatch) -> str:
    """This server's own encryption key, which a device's push address is
    stored under."""
    key = "00" * 32
    monkeypatch.setattr(get_config().security, "encryption_key", key)
    return key


async def init_database_for_url(database_url: str) -> DatabaseConnection:
    """Initialize the global DatabaseConnection against a specific URL."""
    return await init_database(
        DatabaseConfig(url=database_url, pool_size=5, max_overflow=0, reserved_for_requests=0)
    )


@pytest_asyncio.fixture()
async def restricted_db(
    migrated_db: DatabaseConnection, postgres_container: PostgresContainer,
) -> AsyncIterator[DatabaseConnection]:
    """
    A DatabaseConnection authenticated as a LOGIN role granted only
    postimap_app -- not the Postgres owner every other pg fixture connects
    as. A standalone instance, deliberately not routed through the global
    init_database() singleton migrated_db already occupies.
    """
    async with migrated_db.session() as session:
        try:
            await session.execute(
                text(
                    f"CREATE ROLE {_RESTRICTED_ROLE} LOGIN PASSWORD "
                    f"'{_RESTRICTED_PASSWORD}'"
                )
            )
            await session.commit()
        except ProgrammingError:
            # Role already exists from an earlier test in this container
            # session -- role creation is cluster-wide, not per-test.
            await session.rollback()

        await session.execute(text(f"GRANT postimap_app TO {_RESTRICTED_ROLE}"))
        await session.commit()

    host = postgres_container.get_container_host_ip()
    port = postgres_container.get_exposed_port(5432)
    restricted_url = (
        f"postgresql+asyncpg://{_RESTRICTED_ROLE}:{_RESTRICTED_PASSWORD}"
        f"@{host}:{port}/{_TABLES_DB}"
    )

    restricted = DatabaseConnection(
        DatabaseConfig(url=restricted_url, pool_size=2, max_overflow=0, reserved_for_requests=0)
    )
    await restricted.init()
    try:
        yield restricted
    finally:
        await restricted.close()


def _queue_table_columns(table_name: str) -> Table:
    """The column shape queue.work_queue.WorkQueue requires, plus one
    domain-shaped column (payload) for a test to tell rows apart -- exactly
    the "throwaway table" the generic queue engine is meant to run against
    without knowing what it queues."""
    return Table(
        table_name,
        MetaData(),
        Column("id", Uuid, primary_key=True, server_default=text("gen_random_uuid()")),
        Column("status", Text, nullable=False, server_default="pending"),
        Column("priority", SmallInteger, nullable=False, server_default="100"),
        Column(
            "next_attempt_at", DateTime(timezone=True),
            nullable=False, server_default=text("now()"),
        ),
        Column(
            "created_at", DateTime(timezone=True),
            nullable=False, server_default=text("now()"),
        ),
        Column("claimed_by", Text, nullable=True),
        Column("claimed_at", DateTime(timezone=True), nullable=True),
        Column("lease_expires_at", DateTime(timezone=True), nullable=True),
        Column("attempts", Integer, nullable=False, server_default="0"),
        Column("last_error", Text, nullable=True),
        Column("payload", Text, nullable=True),
    )


@pytest_asyncio.fixture()
async def throwaway_queue_table(migrated_db: DatabaseConnection) -> AsyncIterator[Table]:
    """
    A freshly created, uniquely named table matching the shape WorkQueue
    requires -- created and dropped per test so queue mechanics tests never
    need a real message_embeddings or pipeline_runs table to exist.
    """
    table = _queue_table_columns(f"throwaway_queue_{uuid.uuid4().hex[:12]}")
    async with migrated_db.engine.begin() as conn:
        await conn.run_sync(table.metadata.create_all)
    try:
        yield table
    finally:
        async with migrated_db.engine.begin() as conn:
            await conn.run_sync(table.metadata.drop_all)


@pytest.fixture()
def orders_config(monkeypatch: pytest.MonkeyPatch, postgres_url: str) -> Iterator[None]:
    """The infrastructure configuration `get_config()` needs (its database
    url) for code that reads it, and a fresh extraction pool for the test."""
    monkeypatch.setenv("MAIL_VERDICT_DATABASE_URL", postgres_url)
    reset_config()
    yield
    close_extraction_pool()
    reset_config()


@pytest.fixture()
def model_stub(monkeypatch: pytest.MonkeyPatch) -> ModelStub:
    """The orders model calls answered by the test (`ModelStub.answers`),
    recording the prompts they were given."""
    stub = ModelStub()
    monkeypatch.setattr(model_calls, "structured_call", stub)
    return stub


@pytest.fixture()
def number() -> str:
    """An order number no other test in this run uses: the database is
    shared, and the same number in two orders would join them."""
    return f"E{uuid.uuid4().int % 10**9:09d}"
