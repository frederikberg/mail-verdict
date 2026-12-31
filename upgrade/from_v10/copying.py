"""
The copy: every moved table, row by row, through the models of the new
version, so that each value is sealed by the same code that will open it.

- Rows are written in batches, each in one transaction. A row that is there
  is never written again, so a run that was stopped goes on where it was, and
  a second run writes nothing.
- PostIMAP's tables are written as the role that owns them with their
  triggers off for the length of the transaction: no line reaches the journal
  and nothing is queued for a mail server. What the triggers would have kept
  (a folder's counts) is computed at the end.
- A row that cannot be written stops the run. Nothing is skipped quietly:
  what is left out is counted in the report, by table and reason.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from itertools import groupby
from typing import Any

from sqlalchemy import Table as SqlTable
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.content import CURRENT_VERSION
from mail_verdict.core.encryption import EncryptionError, decrypt
from mail_verdict.database import models as m
from mail_verdict.postimap.contract import SUPPORTED_CONTRACT_VERSION
from mail_verdict.seal.keys import unsealed
from upgrade.from_v10.agreements import agree
from upgrade.from_v10.people import KeysFile, People
from upgrade.from_v10.plan import (
    BY_NAME,
    TABLES,
    Context,
    MessageKeys,
    Table,
    Values,
    display_name,
    secret_owners,
)
from upgrade.from_v10.settings import New
from upgrade.from_v10.source import Row, Source

BATCH_ROWS = 500
BATCH_BYTES = 16_000_000
# Running numbers PostIMAP's schema lets nobody choose; the copy keeps them.
_ALWAYS_GENERATED = {"sync_notifications": "id", "dav_notifications": "id"}
_NUMBERED = {
    "sync_notifications": "id", "dav_notifications": "id", "llm_usage": "id",
    "pipeline_revisions": "revision", "assistant_model_messages": "id",
}
_USER_COLUMNS = (
    "id", "email", "display_name", "role", "disabled", "created_at", "last_seen_at",
    "assistant_enabled", "assistant_monthly_allowance_tokens",
)

Say = Callable[[str], None]


class Refused(Exception):
    """The run cannot start, or cannot go on. Says why in words."""


def rule_of(error: Exception) -> str:
    """Which rule of the new database a row broke. Names a constraint, a
    column or a kind of error, never the value."""
    cause = getattr(getattr(error, "orig", None), "__cause__", None)
    rule = getattr(cause, "constraint_name", None)
    column = getattr(cause, "column_name", None)
    if rule:
        return f"the rule {rule}"
    kind = type(cause or error).__name__
    return f"{kind} in column {column}" if column else kind


@dataclass
class Counted:
    """What became of one table."""

    old: int = 0
    there: int = 0
    written: int = 0
    left_out: int = 0
    uncertain: int = 0


@dataclass
class Copy:
    """One run over the old database."""

    source: Source
    people: People
    new: New
    say: Say
    counted: dict[str, Counted] = field(default_factory=dict)
    _ctx: Context | None = None
    _owner_engine: AsyncEngine | None = None
    _columns: dict[str, dict[str, str]] = field(default_factory=dict)

    # --- before anything is written ----------------------------------------------------------

    async def problems(self) -> list[str]:
        """What stands in the way of a run, each as a sentence. Empty when
        nothing does."""
        found = []
        unknown = sorted(set(await self.source.tables()) - set(BY_NAME))
        if unknown:
            found.append(
                f"the old database has tables this tool does not know: {', '.join(unknown)}"
            )
        if others := await self.source.others_connected():
            found.append(
                f"{others} other sessions are open on the old database: stop the old "
                "MailVerdict and PostIMAP first, so that nothing changes while it is read"
            )
        # 'failed' is a change that is tried again later; one given up is 'dead'.
        unfinished = "('pending', 'processing', 'failed')"
        waiting = (
            ("changes are waiting for the mail server (sync_queue)",
             "sync_queue", "accounts", unfinished),
            ("changes are waiting for the calendar server (dav_sync_queue)",
             "dav_sync_queue", "dav_accounts", unfinished),
            ("messages are in the middle of being sent (outbox)",
             "outbox", "accounts", "('processing')"),
        )
        for what, table, accounts, states in waiting:
            for row in await self.source.all(
                f"SELECT a.id, a.is_active, count(*) AS n FROM {table} q "
                f"JOIN {accounts} a ON a.id = q.account_id WHERE q.status IN {states} "
                "GROUP BY 1, 2 ORDER BY 1"
            ):
                found.append(
                    f"{row['n']} {what} for the account {row['id']}: "
                    + ("" if row["is_active"] else "it is switched off, so switch it on in the "
                       "old version first; ")
                    + "start the old PostIMAP once more without the old "
                    "MailVerdict, wait until it has carried them out, and stop it again"
                )
        for kind, owners in (("accounts", "account_owners o WHERE o.account_id"),
                             ("dav_accounts", "dav_account_owners o WHERE o.dav_account_id")):
            if count := await self.source.value(
                f"SELECT count(*) FROM {kind} a WHERE NOT EXISTS (SELECT 1 FROM {owners} = a.id)"
            ):
                found.append(f"{count} rows of {kind} belong to nobody: give each an owner "
                             "in the old version, or remove it there")
        if count := await self.source.value(
            "SELECT count(*) FROM glacier_messages g WHERE g.visible_at IS NOT NULL AND NOT "
            "EXISTS (SELECT 1 FROM account_owners o WHERE o.account_id = g.account_id)"
        ):
            found.append(
                f"{count} archived mails belong to an account that no longer exists, so they "
                "would stay behind, and nothing else holds them: decide first what becomes of them"
            )
        if self.people.others_at_start:
            found.append(
                f"{self.people.others_at_start} other sessions are open on the new database: "
                "stop the new MailVerdict and PostIMAP while the upgrade runs"
            )
        if not await self.has_new_tables():
            return [*found, "the new database lacks the tables of the new services: start "
                    "PostIMAP 2 and MailVerdict 11 once each, then stop them"]
        async with self.people.db.session() as session:
            contract = await session.scalar(text("SELECT contract_version FROM postimap_info"))
            if contract != SUPPORTED_CONTRACT_VERSION:
                found.append(
                    "the new database has not been set up by PostIMAP 2 yet: start it once "
                    "against the empty database, then stop it"
                )
        if problem := await self._instance_key_problem():
            found.append(problem)
        # PostIMAP's queues are its own: only the role that owns them reads them.
        async with self.owner_engine.connect() as connection:
            for table in ("journal", "sync_queue", "dav_sync_queue"):
                if await connection.scalar(text(f"SELECT count(*) FROM {table}")):
                    found.append(
                        f"the new database's {table} is not empty: the new services have "
                        "worked on it. Start with a database they only created"
                    )
        return found

    async def has_new_tables(self) -> bool:
        """Whether both new services made their tables in the new database."""
        async with self.people.db.session() as session:
            return bool(await session.scalar(text(
                "SELECT to_regclass('public.postimap_info') IS NOT NULL "
                "AND to_regclass('public.vapid_keypair') IS NOT NULL"
            )))

    async def _instance_key_problem(self) -> str | None:
        """Whether the new server runs with another ENCRYPTION_KEY than the one
        named here: told from the key pair it made and encrypted at its first
        start (push/vapid.py). A way in the server holds for somebody would
        open for nobody."""
        async with self.people.db.session() as session:
            made = await session.scalar(text("SELECT encrypted_private_key FROM vapid_keypair"))
        if made is None:
            return (
                "the new MailVerdict has not started on the new database with an "
                "ENCRYPTION_KEY yet: start it once, then stop it"
            )
        try:
            decrypt(bytes(made), self.new.instance_key)
        except (EncryptionError, ValueError):
            return (
                "UPGRADE_TO_INSTANCE_KEY is not the ENCRYPTION_KEY the new MailVerdict "
                "started with: give both the same"
            )
        return None

    async def _old_columns(self) -> dict[str, dict[str, str]]:
        if not self._columns:
            for row in await self.source.all(
                "SELECT table_name, column_name, udt_name FROM information_schema.columns "
                "WHERE table_schema = 'public' ORDER BY table_name, ordinal_position"
            ):
                self._columns.setdefault(row["table_name"], {})[row["column_name"]] = (
                    row["udt_name"]
                )
        return self._columns

    async def select(self, table: Table, *, hashed: bool = False) -> str:
        """
        A table's query with its own columns written out. A column the
        database computed for its own search is not read; a vector is read as
        a list of numbers.

        Args:
            table: Which
            hashed: Read a hash of each file and each message's source in
                their place: as different from each other, and small
        """
        columns = (await self._old_columns())[table.name]

        def written(name: str, kind: str) -> str:
            if kind == "halfvec":
                return f't."{name}"::real[] AS "{name}"'
            if hashed and name in ("raw_source", "data") and kind == "bytea":
                return f'sha256(t."{name}") AS "{name}"'
            return f't."{name}"'

        return table.query.format(table=table.name, cols=", ".join(
            written(name, kind) for name, kind in columns.items() if kind != "tsvector"
        ))

    async def context(self) -> Context:
        """What the shaping functions need, read once."""
        if self._ctx is None:
            self.say("reading every message's key")
            self._ctx = Context(
                self.source, self.people, await MessageKeys.read(self.source),
                self.new.instance_key, OWNER_USER_ID,
            )
        return self._ctx

    @property
    def owner_engine(self) -> AsyncEngine:
        """The new database as the role that owns PostIMAP's tables."""
        if self._owner_engine is None:
            self._owner_engine = create_async_engine(
                self.new.owner_url, hide_parameters=True, pool_size=2, max_overflow=0,
            )
        return self._owner_engine

    def _engine(self, table: Table) -> AsyncEngine:
        """Whoever a table belongs to reads and writes it here."""
        return self.owner_engine if table.owner else self.people.db.engine

    async def close(self) -> None:
        """Give the owner's connection back."""
        if self._owner_engine is not None:
            await self._owner_engine.dispose()

    # --- people ---------------------------------------------------------------------------------

    async def users(self) -> list[uuid.UUID]:
        """Write everybody's `users` row, without what is sealed. Returns their ids."""
        rows = await self.source.all("SELECT * FROM users ORDER BY created_at, id")
        statement = pg_insert(_table(m.User))
        statement = statement.on_conflict_do_update(
            index_elements=["id"],
            set_={name: statement.excluded[name] for name in _USER_COLUMNS if name != "id"},
        )
        async with self.people.db.engine.begin() as connection:
            await connection.execute(statement, [user_values(row) for row in rows])
        return [row["id"] for row in rows]

    async def make_keys(self, file: KeysFile, agent_subject: str | None) -> None:
        """Everybody's keys: the owner's into the file, the others' in custody."""
        people = await self.users()
        if OWNER_USER_ID not in people:
            raise Refused("the old database has no owner")
        if agent_subject is not None and not await self.source.value(
            "SELECT count(*) FROM user_identities WHERE subject = $1 AND user_id = $2 "
            "AND access = 'full'", agent_subject, OWNER_USER_ID,
        ):
            raise Refused(
                "the subject named for the agent key is not an access key of the owner's "
                "with full access in the old database"
            )

        async def write_identity() -> None:
            assert agent_subject is not None
            async with self.people.db.engine.begin() as connection:
                await connection.execute(
                    delete(m.UserIdentity).where(m.UserIdentity.user_id == OWNER_USER_ID)
                )
            await self.table(BY_NAME["user_identities"], only=("subject", agent_subject))

        await self.people.make_owner(file, OWNER_USER_ID, agent_subject, write_identity)
        for person in people:
            if person != OWNER_USER_ID:
                await self.people.place_in_custody(person)
        self.say(f"keys: the owner's are in the keys file, {len(people) - 1} people in custody")

    async def _sealed_user_columns(self) -> None:
        """A person's own assistant key, which needs their keys to seal."""
        for row in await self.source.all(
            "SELECT id, assistant_api_key_encrypted FROM users "
            "WHERE assistant_api_key_encrypted IS NOT NULL"
        ):
            key = self.source.server_secret(row["assistant_api_key_encrypted"])
            with unsealed(self.people.ring(row["id"])):
                async with self.people.db.engine.begin() as connection:
                    await connection.execute(
                        update(_table(m.User))
                        .where(m.User.id == row["id"], m.User.assistant_api_key.is_(None))
                        .values(assistant_api_key=key)
                    )

    # --- accounts -------------------------------------------------------------------------------

    async def accounts(self, *, dav: bool) -> None:
        """Mail or DAV accounts, each with keys made as it is written."""
        name = "dav_accounts" if dav else "accounts"
        model = m.DavAccount if dav else m.Account
        owners = "dav_account_owners o ON o.dav_account_id" if dav else (
            "account_owners o ON o.account_id"
        )
        rows = await self.source.all(
            f"SELECT t.*, o.user_id AS _user FROM {name} t JOIN {owners} = t.id ORDER BY t.id"
        )
        counted = self.counted.setdefault(name, Counted())
        counted.old = await self.source.value(f"SELECT count(*) FROM {name}")
        async with self.owner_engine.connect() as connection:
            there = set(await connection.scalars(select(model.id)))
        counted.there = len(there)
        for row in rows:
            if row["id"] in there:
                continue
            # Nobody else is at work here, so the key stays the one it is made with.
            async with self.people.db.session() as session:
                made = await self.people.keys.new_account(
                    session, row["_user"], row["id"], dav=dav,
                )
            values = self.account_values(row, dav=dav)
            async with self.owner_engine.begin() as connection:
                await connection.execute(text(f"ALTER TABLE {name} DISABLE TRIGGER USER"))
                with made.unsealed():
                    await connection.execute(pg_insert(_table(model)), [values])
                await connection.execute(pg_insert(_table(m.AccountKey)), [
                    {
                        "id": key.id or uuid.uuid4(), "account_id": key.account_id,
                        "dav_account_id": key.dav_account_id, "purpose": key.purpose,
                        "key_id": key.key_id, "wrap_id": key.wrap_id, "wrapped": key.wrapped,
                    }
                    for key in made.rows
                ])
                await connection.execute(text(f"ALTER TABLE {name} ENABLE TRIGGER USER"))
            counted.written += 1
        counted.left_out = counted.old - len(rows)
        self.say(f"{name}: {counted.written} written, {counted.there} were there")

    def _state(self, row: Row) -> dict[str, Any]:
        """Where an account stands. One that worked goes on; one that was in
        the middle of something starts it again."""
        return {
            "id": row["id"], "key_holder_id": row["_user"],
            "name": display_name(row["name"], row["_user"]), "is_active": row["is_active"],
            "state": row["state"] if row["state"] in ("active", "disabled") else "created",
            "state_error": None, "state_error_class": None,
            "created_at": row["created_at"], "updated_at": row["updated_at"],
        }

    def account_values(self, row: Row, *, dav: bool) -> Values:
        """A row of `accounts` or `dav_accounts` in the new form."""
        return self._dav_account(row) if dav else self._account(row)

    def _account(self, row: Row) -> dict[str, Any]:
        smtp = None if row["smtp_host"] is None else {
            "host": row["smtp_host"], "port": row["smtp_port"], "user": row["smtp_user"],
            "password": self.source.mailbox_password(row["smtp_password"]),
        }
        return {
            **self._state(row), "capabilities": row["capabilities"],
            "connection": {
                "imap": {
                    "host": row["imap_host"], "port": row["imap_port"], "user": row["imap_user"],
                    "password": self.source.mailbox_password(row["imap_password"]),
                },
                "smtp": smtp,
            },
        }

    def _dav_account(self, row: Row) -> dict[str, Any]:
        homes = {
            "principal_url": row["principal_url"], "calendar_home_url": row["calendar_home_url"],
            "addressbook_home_url": row["addressbook_home_url"],
        }
        return {
            **self._state(row), "error_count": 0, "last_polled_at": row["last_polled_at"],
            "connection": {
                "url": row["url"], "username": row["username"],
                "password": self.source.mailbox_password(row["password"]),
            },
            "discovered": homes if any(homes.values()) else None,
            "has_calendars": row["calendar_home_url"] is not None,
            "has_addressbooks": row["addressbook_home_url"] is not None,
        }

    # --- any other table ------------------------------------------------------------------------

    async def table(self, table: Table, only: tuple[str, Any] | None = None) -> None:
        """
        Copy what a moved table still lacks.

        Args:
            table: Which
            only: A column and a value: just the rows that have it
        """
        ctx = await self.context()
        ctx.table = table.name
        target = _table(table.model)
        counted = self.counted.setdefault(table.name, Counted())
        counted.old = await self.source.value(f'SELECT count(*) FROM "{table.name}"')
        key_columns = [target.c[name] for name in table.key]
        async with self._engine(table).connect() as connection:
            there = {tuple(row) for row in await connection.execute(select(*key_columns))}
        counted.there = len(there)
        current: dict[tuple[Any, ...], Any] = {}
        if table.replace:
            async with self._engine(table).connect() as connection:
                current = {
                    tuple(row[name] for name in table.key): row
                    for row in (await connection.execute(select(target))).mappings()
                }
        query, args = await self.select(table), await self.arguments(table, ctx)
        # Rows that are there are not read again where the database can tell.
        in_old = table.key[0] in (await self._old_columns())[table.name]
        if only is not None:
            args.append(str(only[1]))
            query = f'SELECT * FROM ({query}) q WHERE q."{only[0]}"::text = ${len(args)}::text'
        elif len(table.key) == 1 and in_old and there and not table.replace:
            args.append([str(key[0]) for key in there])
            query = (
                f'SELECT * FROM ({query}) q WHERE NOT (q."{table.key[0]}"::text = '
                f"ANY(${len(args)}::text[]))"
            )
        query = f"SELECT * FROM ({query}) q ORDER BY q._user, q._account"
        batch: list[tuple[uuid.UUID | None, uuid.UUID | None, dict[str, Any]]] = []
        size, seen = 0, 0
        async for row in self.source.stream(query, args, large=table.large):
            seen += 1
            ctx.current = current.get(tuple(row[n] for n in table.key)) if current else None
            values = shaped(ctx, table, row)
            if values is None:
                counted.left_out += 1
                continue
            key = tuple(values[name] for name in table.key)
            if key in there and not table.replace:
                continue
            if key in current and all(current[key][name] == v for name, v in values.items()):
                continue
            if key in current:
                counted.there -= 1
            batch.append((row["_user"], row["_account"], values))
            size += sum(len(v) for v in values.values() if isinstance(v, (bytes, str)))
            if len(batch) >= BATCH_ROWS or size >= BATCH_BYTES:
                await self._write(table, batch)
                counted.written += len(batch)
                batch, size = [], 0
        if batch:
            await self._write(table, batch)
            counted.written += len(batch)
        counted.uncertain = ctx.uncertain[table.name]
        if only is None:
            # What the query did not reach: rows of things that no longer exist.
            skipped = len(there) if len(table.key) == 1 and in_old and not table.replace else 0
            counted.left_out += counted.old - seen - skipped if counted.old >= seen else 0
            await self._same_number(table, counted)
            self.say(
                f"{table.name}: {counted.written} written, {counted.there} were there"
                + (f", {counted.left_out} left out" if counted.left_out else "")
                + (f", {counted.uncertain} whose mail is gone" if counted.uncertain else "")
            )

    async def arguments(self, table: Table, ctx: Context) -> list[Any]:
        """What a table's query is asked with."""
        if table.name != "secrets":
            return []
        return list(await secret_owners(self.source, ctx.owner_id))

    async def _write(
        self, table: Table, batch: Sequence[tuple[uuid.UUID | None, uuid.UUID | None, Any]],
    ) -> None:
        """One transaction: the rows, sealed with their person's keys."""
        target = _table(table.model)
        statement = pg_insert(target)
        if table.replace:
            statement = statement.on_conflict_do_update(
                index_elements=list(table.key),
                set_={c: statement.excluded[c] for c in target.c.keys() if c not in table.key},
            )
        else:
            statement = statement.on_conflict_do_nothing(index_elements=list(table.key))
        generated = _ALWAYS_GENERATED.get(table.name)
        async with self._engine(table).begin() as connection:
            if table.owner:
                await connection.execute(text(f"ALTER TABLE {table.name} DISABLE TRIGGER USER"))
            if generated:
                await connection.execute(text(
                    f"ALTER TABLE {table.name} ALTER COLUMN {generated} SET GENERATED BY DEFAULT"
                ))
            for (user, account), rows in groupby(batch, key=lambda entry: entry[:2]):
                ring = None if user is None else self.people.ring(user)
                with unsealed(ring, account):
                    try:
                        await connection.execute(statement, [values for _, _, values in rows])
                    except DBAPIError as error:
                        if error.connection_invalidated:
                            raise
                        raise Refused(
                            f"{table.name}: the new database refuses a row of the old one: "
                            f"{rule_of(error)}. Nothing of this batch was written; the rows "
                            "before it are there. `plan` names the row"
                        ) from None
            if generated:
                await connection.execute(text(
                    f"ALTER TABLE {table.name} ALTER COLUMN {generated} SET GENERATED ALWAYS"
                ))
            if table.owner:
                await connection.execute(text(f"ALTER TABLE {table.name} ENABLE TRIGGER USER"))

    async def _same_number(self, table: Table, counted: Counted) -> None:
        """Every row counted as written is there."""
        async with self._engine(table).connect() as connection:
            now = await connection.scalar(
                select(func.count()).select_from(_table(table.model))
            )
        if now != counted.there + counted.written:
            raise Refused(
                f"{table.name}: {counted.there} rows were there and {counted.written} were "
                f"written, but {now} are there now"
            )

    # --- the whole run --------------------------------------------------------------------------

    async def run(self, tables: Iterable[Table] = TABLES) -> None:
        """Copy every moved table that is not complete, then finish."""
        for table in tables:
            if table.how != "moved":
                continue
            if table.name == "users":
                await self._sealed_user_columns()
            elif table.name in ("accounts", "dav_accounts"):
                await self.accounts(dav=table.name == "dav_accounts")
            else:
                await self.table(table)
        await agree(self.source, self.people, self.new, self.say)
        await self.finish()

    async def finish(self) -> None:
        """What the triggers would have kept, the running numbers, and a look
        at what must be true before the new services start."""
        async with self.owner_engine.begin() as connection:
            await _unwatched(connection, "folders", """
                UPDATE folders f SET total_count = c.total, unread_count = c.unread
                FROM (
                    SELECT f.id, count(e.id) AS total,
                           count(e.id) FILTER (WHERE NOT e.is_seen) AS unread
                    FROM folders f LEFT JOIN messages e
                      ON e.folder_id = f.id AND e.expunged_at IS NULL
                    GROUP BY f.id
                ) c WHERE c.id = f.id AND (f.total_count, f.unread_count) <> (c.total, c.unread)
            """)
            await _unwatched(connection, "dav_collections", """
                UPDATE dav_collections k SET total_count = c.total
                FROM (
                    SELECT k.id, count(b.id) AS total
                    FROM dav_collections k LEFT JOIN dav_objects b
                      ON b.collection_id = k.id AND b.deleted_at IS NULL
                    GROUP BY k.id
                ) c WHERE c.id = k.id AND k.total_count <> c.total
            """)
        for name, column in _NUMBERED.items():
            async with self._engine(BY_NAME[name]).begin() as connection:
                await connection.execute(text(
                    f"SELECT setval(pg_get_serial_sequence('{name}', '{column}'), "
                    f"greatest((SELECT max({column}) FROM {name}), 1))"
                ))
        async with self.owner_engine.connect() as connection:
            lines = await connection.scalar(text("SELECT count(*) FROM journal"))
            queued = await connection.scalar(text(
                "SELECT (SELECT count(*) FROM sync_queue) + (SELECT count(*) FROM dav_sync_queue)"
            ))
            off = await connection.scalar(text(
                "SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal AND tgenabled <> 'O'"
            ))
        if lines or queued or off:
            raise Refused(
                f"after the copy the journal holds {lines} lines, {queued} changes are queued "
                f"for a server and {off} triggers are off: all three must be 0. Do not start "
                "the new services"
            )
        self.say("finished: counts set, journal empty, nothing queued, every trigger on")


def user_values(row: Row) -> Values:
    """A person's `users` row without what is sealed."""
    return {**{name: row[name] for name in _USER_COLUMNS}, "content_version": CURRENT_VERSION}


def shaped(ctx: Context, table: Table, row: Row) -> Values | None:
    """One row of the old database as the new one takes it, or None for a row
    that is left out."""
    names = _table(table.model).c.keys()
    values = {name: row[name] for name in row.keys() if name in names}
    if "user_id" in names and row["_user"] is not None:
        values["user_id"] = row["_user"]
    return values if table.shape is None else table.shape(ctx, row, values)


def _table(model: Any) -> SqlTable:
    """The table behind a model."""
    table = model.__table__
    assert isinstance(table, SqlTable)
    return table


async def _unwatched(connection: AsyncConnection, table: str, statement: str) -> None:
    """One statement on a table of PostIMAP's without its triggers."""
    await connection.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER USER"))
    await connection.execute(text(statement))
    await connection.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER USER"))

