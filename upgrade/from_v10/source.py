"""
Reading the old database.

One connection, one transaction that can only read and sees the database as
it was when it began: whatever the copy and the check read belongs to the same
moment. Nothing here can write.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

import asyncpg  # type: ignore[import-untyped]
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from mail_verdict.core.encryption import decrypt

# The schema this tool reads: the last migration of each service.
SERVER_REVISION = "0070_intake_ends_at"
POSTIMAP_CONTRACT = 1

# Rows fetched at a time where a row can be megabytes.
LARGE_ROWS = 20
ROWS = 500

Row = Mapping[str, Any]


class NotTheOldVersion(Exception):
    """The database is not one of the versions this tool reads."""


class DoesNotOpen(ValueError):
    """A stored password or key does not open. Never quotes the value."""


class Source:
    """The old database, read-only."""

    def __init__(self, connection: asyncpg.Connection, postimap_key: str, server_key: str):
        self._connection = connection
        self._postimap_key, self._server_key = postimap_key, server_key

    @classmethod
    async def open(cls, url: str, postimap_key: str, server_key: str) -> Source:
        """Connect and begin the one reading transaction."""
        connection = await asyncpg.connect(
            url, server_settings={"default_transaction_read_only": "on"},
        )
        for kind in ("json", "jsonb"):
            await connection.set_type_codec(
                kind, encoder=json.dumps, decoder=json.loads, schema="pg_catalog",
            )
        await connection.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        return cls(connection, postimap_key, server_key)

    async def close(self) -> None:
        """End the transaction and the connection."""
        await self._connection.close()

    async def versions(self) -> tuple[str, int, str]:
        """
        The server's schema revision, PostIMAP's contract and its release.

        Raises:
            NotTheOldVersion: It is another schema than the one this tool reads
        """
        try:
            revision = await self.value("SELECT version_num FROM alembic_version")
            info = await self._connection.fetchrow(
                "SELECT contract_version, service_version FROM postimap_info"
            )
        except asyncpg.PostgresError as error:
            raise NotTheOldVersion(
                f"this is not a MailVerdict 10 database ({type(error).__name__})"
            ) from None
        if revision != SERVER_REVISION or info is None or (
            info["contract_version"] != POSTIMAP_CONTRACT
        ):
            raise NotTheOldVersion(
                f"the database is at revision {revision}, PostIMAP contract "
                f"{None if info is None else info['contract_version']}; this tool reads "
                f"{SERVER_REVISION} with contract {POSTIMAP_CONTRACT}: bring the old "
                "installation to MailVerdict 10.9 and PostIMAP 1.13 first"
            )
        return revision, info["contract_version"], info["service_version"]

    async def tables(self) -> list[str]:
        """Every table of the schema."""
        rows = await self._connection.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1"
        )
        return [row["tablename"] for row in rows]

    async def others_connected(self) -> int:
        """How many other sessions are open on this database: the old
        services, if they were not stopped."""
        found: int = await self.value(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND pid <> pg_backend_pid() AND backend_type = 'client backend'"
        )
        return found

    async def value(self, query: str, *args: Any) -> Any:
        """The one value a query returns."""
        return await self._connection.fetchval(query, *args)

    async def all(self, query: str, *args: Any) -> list[Row]:
        """Every row of a query whose answer is small."""
        rows: list[Row] = await self._connection.fetch(query, *args)
        return rows

    async def stream(
        self, query: str, args: Sequence[Any] = (), *, large: bool = False,
    ) -> AsyncIterator[Row]:
        """The rows of a query, a few at a time."""
        async for row in self._connection.cursor(
            query, *args, prefetch=LARGE_ROWS if large else ROWS,
        ):
            yield row

    def mailbox_password(self, stored: bytes | None) -> str | None:
        """
        A password as PostIMAP 1 stored it: a format byte, then either the
        text or AES-256-GCM of it.

        Raises:
            DoesNotOpen: Another format, or not this key
        """
        if stored is None:
            return None
        kind, payload = stored[0], bytes(stored[1:])
        if kind == 0:
            return payload.decode()
        if kind != 1:
            raise DoesNotOpen("a stored mailbox password has an unknown format")
        try:
            return AESGCM(bytes.fromhex(self._postimap_key)).decrypt(
                payload[:12], payload[12:], None,
            ).decode()
        except Exception:
            raise DoesNotOpen(
                "a stored mailbox password does not open with the old PostIMAP key"
            ) from None

    def server_secret(self, stored: bytes | None) -> str | None:
        """
        A value the old server encrypted with its own key.

        Raises:
            DoesNotOpen: Not this key
        """
        if stored is None:
            return None
        try:
            return decrypt(bytes(stored), self._server_key)
        except Exception:
            raise DoesNotOpen(
                "a stored value does not open with the old MailVerdict key"
            ) from None
