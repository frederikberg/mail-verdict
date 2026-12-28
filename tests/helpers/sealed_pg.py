"""
Sealed rows for the pg layer: the keys of the test's accounts, the columns
turned to bytea, and the writer that stands in for PostIMAP.

- `TEST_KEYS` is the key source every `migrated_db` test runs with. It holds
  a key per account that was seeded and one per user; `lock(user_id)` locks a
  person until `unlock(user_id)`.
- `insert_sealed` writes a mirrored row the way the sync service does: content
  sealed with the account's key, blind indexes and digests filled in.
- `seal_schema` turns a freshly migrated database into one with sealed columns.
- the `owner_keys` fixture (conftest.py) opens content for tests that call
  an endpoint function directly, with no request to carry a scope.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Any

from sqlalchemy import NullPool, Table, insert, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, create_async_engine

from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.database.models import (
    Attachment,
    Base,
    GlacierAttachment,
    GlacierMessage,
    Message,
)
from mail_verdict.seal.codec import SealKey
from mail_verdict.seal.keys import KeyRing, Vault, unsealed
from mail_verdict.seal.types import BlindIndex, Sealed


class SeededKeys:
    """A key source holding the key of every account seeded so far."""

    def __init__(self) -> None:
        self._accounts: dict[uuid.UUID, SealKey] = {}
        self._persons: dict[uuid.UUID, SealKey] = {}
        self._vaults: dict[uuid.UUID, Vault] = {}
        self._locked: set[uuid.UUID] = set()

    def account_key(self, account_id: uuid.UUID) -> SealKey:
        """The account's key, made on first use and given to every vault. A
        scope still reaches only the accounts it names."""
        if account_id not in self._accounts:
            self._accounts[account_id] = SealKey.generate()
            for vault in self._vaults.values():
                vault.accounts[account_id] = self._accounts[account_id]
        return self._accounts[account_id]

    def vault_of(self, user_id: uuid.UUID) -> Vault | None:
        """The person's vault, None while locked."""
        if user_id in self._locked:
            return None
        if user_id not in self._vaults:
            person = self._persons.setdefault(user_id, SealKey.generate())
            self._vaults[user_id] = Vault(person, self._accounts)
        return self._vaults[user_id]

    def unlocked_accounts(self) -> Collection[uuid.UUID]:
        """Every seeded account: a test that locks somebody names whose."""
        return list(self._accounts)

    def lock(self, user_id: uuid.UUID) -> None:
        """Lock a person: rings already handed out stop working too."""
        vault = self.vault_of(user_id)
        assert vault is not None
        vault.lock()
        del self._vaults[user_id]
        self._locked.add(user_id)

    def unlock(self, user_id: uuid.UUID) -> None:
        """Undo `lock`, with the same keys."""
        self._locked.discard(user_id)

    def ring_of_everything(self, user_id: uuid.UUID = OWNER_USER_ID) -> KeyRing:
        """A ring that reaches each account seeded before or after this call."""
        vault = self.vault_of(user_id)
        assert vault is not None
        return KeyRing(vault, _AnyAccount())


class _AnyAccount(frozenset[uuid.UUID]):
    """An account set that contains whatever it is asked about."""

    def __contains__(self, item: object) -> bool:
        return True


TEST_KEYS = SeededKeys()


async def insert_sealed(session: AsyncSession, model: type[Base], **values: Any) -> None:
    """Insert one row of `model`, sealing with the key of its account: the
    row's own account_id, or that of the message an attachment belongs to."""
    account_id = values.get("account_id")
    if account_id is None:
        owner = {
            Attachment: select(Message.account_id).where(
                Message.id == values.get("message_id")),
            GlacierAttachment: select(GlacierMessage.account_id).where(
                GlacierMessage.id == values.get("glacier_message_id")),
        }[model]
        account_id = await session.scalar(owner)
        assert account_id is not None
    TEST_KEYS.account_key(account_id)
    if model in (Message, GlacierMessage):
        values["message_id_hash"] = values.get("message_id")
        values["raw_source_digest"] = values.get("raw_source")
    else:
        values["data_digest"] = values.get("data")
    table = model.__table__
    assert isinstance(table, Table)
    with unsealed(TEST_KEYS.ring_of_everything(), account_id):
        await session.execute(insert(table).values(**values))


async def seal_schema(database_url: str) -> None:
    """Turn every column the models declare sealed into bytea, once. What the
    production schema would declare from the start. On an engine of its own:
    a test that drives a TestClient runs the global pool on another loop."""
    engine = create_async_engine(database_url, poolclass=NullPool)
    async with engine.begin() as conn:
        await _seal(conn)


async def _seal(conn: AsyncConnection) -> None:
    done = await conn.scalar(text(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'messages' AND column_name = 'message_id_hash'"
    ))
    if done:
        return
    # A column named by a trigger cannot change type: put them back afterwards.
    triggers = (await conn.execute(text(
        "SELECT tgname, tgrelid::regclass::text AS on_table, pg_get_triggerdef(oid) AS definition "
        "FROM pg_trigger WHERE NOT tgisinternal"
    ))).all()
    for trigger in triggers:
        await conn.execute(text(f"DROP TRIGGER {trigger.tgname} ON {trigger.on_table}"))
    for name in ("messages", "glacier_messages"):
        # A generated tsvector is the content in another form; text search
        # leaves the database altogether.
        await conn.execute(text(f"ALTER TABLE {name} DROP COLUMN search_vector CASCADE"))
        await conn.execute(text(f"ALTER TABLE {name} ADD COLUMN search_vector tsvector"))
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            quoted = f'"{column.name}"'
            if isinstance(column.type, BlindIndex):
                await conn.execute(text(f"ALTER TABLE {table.name} ADD COLUMN {quoted} bytea"))
            if not isinstance(column.type, Sealed):
                continue
            indexes = (await conn.execute(text(
                "SELECT DISTINCT i.indexrelid::regclass::text FROM pg_index i "
                "JOIN pg_depend d ON d.objid = i.indexrelid AND d.refobjid = i.indrelid "
                "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = d.refobjsubid "
                "WHERE i.indrelid = CAST(:t AS regclass) AND a.attname = :c"
            ), {"t": table.name, "c": column.name})).scalars().all()
            for index in indexes:
                await conn.execute(text(f"DROP INDEX {index}"))
            await conn.execute(text(
                f"ALTER TABLE {table.name} ALTER COLUMN {quoted} DROP DEFAULT, "
                f"ALTER COLUMN {quoted} DROP NOT NULL, "
                f"ALTER COLUMN {quoted} TYPE bytea USING NULL::bytea"
            ))
    for statement in (
        "CREATE INDEX idx_messages_message_id_hash ON messages (account_id, message_id_hash)",
        "CREATE UNIQUE INDEX uq_pipeline_run ON pipeline_runs "
        "(account_id, msg_key, dedup_key, (coalesce(from_hash, ''::bytea)))",
        "CREATE UNIQUE INDEX uq_verdict_ai_account_msgkey_from ON verdicts "
        "(account_id, msg_key, (coalesce(from_hash, ''::bytea))) WHERE source = 'ai'",
        *(trigger.definition for trigger in triggers),
    ):
        await conn.exec_driver_sql(statement)
