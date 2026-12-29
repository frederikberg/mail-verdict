"""
Which rows the new database would refuse, found before anything is written.

Every row goes through the same shaping and sealing as in the copy, with keys
made up for the occasion, into temporary tables that have the rules of the new
ones: what each column takes, what has to be there, what may exist once, and
what has to refer to something. The transaction is rolled back, and the
tables with it. Named are table, id and rule, never a value.

A file and a message's source are read as a hash of them and long texts are
cut: no rule looks at more than that they are there and differ. So this takes
a fraction of the time and space of the copy.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, cast

from sqlalchemy import insert, text
from sqlalchemy.exc import DBAPIError, StatementError
from sqlalchemy.ext.asyncio import AsyncConnection

from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.database import models as m
from mail_verdict.seal.codec import SealKey
from mail_verdict.seal.keys import KeyRing, KeySet, Vault, unsealed
from upgrade.from_v10.copying import Copy, rule_of, shaped, user_values
from upgrade.from_v10.people import People
from upgrade.from_v10.plan import TABLES, Context, MessageKeys, Table, Values
from upgrade.from_v10.source import DoesNotOpen, Row, Source

BATCH_ROWS = 500
SHOWN = 10
_TEXT_KEPT = 64
_LONG_TEXTS = ("body_text", "body_html")
_IN_TRIAL = {"schema_translate_map": {None: "pg_temp"}}


class _MadeUpKeys:
    """Stands in for `People`: a key for everybody and every account that
    exists nowhere else and is gone with the trial."""

    def __init__(self, owners: Mapping[uuid.UUID, set[uuid.UUID]]) -> None:
        self._vaults = {
            person: Vault(
                KeySet(SealKey.generate()), {a: KeySet(SealKey.generate()) for a in accounts},
            )
            for person, accounts in owners.items()
        }

    @classmethod
    async def of(cls, source: Source) -> _MadeUpKeys:
        owners: dict[uuid.UUID, set[uuid.UUID]] = {
            row["id"]: set() for row in await source.all("SELECT id FROM users")
        }
        for row in await source.all(
            "SELECT user_id, account_id FROM account_owners "
            "UNION ALL SELECT user_id, dav_account_id FROM dav_account_owners"
        ):
            owners[row["user_id"]].add(row["account_id"])
        return cls(owners)

    def ring(self, user_id: uuid.UUID) -> KeyRing:
        vault = self._vaults[user_id]
        return KeyRing(vault, frozenset(vault.accounts))

    def account_key(self, user_id: uuid.UUID, account_id: uuid.UUID) -> SealKey:
        return self._vaults[user_id].accounts[account_id].current

    def has_account(self, user_id: uuid.UUID, account_id: uuid.UUID) -> bool:
        return account_id in self._vaults[user_id].accounts


@dataclass
class _Refusals:
    """The rows that would not go in, by table and rule."""

    tried: int = 0
    ids: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    counts: Counter[tuple[str, str]] = field(default_factory=Counter)

    def add(self, table: str, row_id: str, rule: str) -> None:
        self.counts[table, rule] += 1
        ids = self.ids.setdefault((table, rule), [])
        if len(ids) < SHOWN:
            ids.append(row_id)

    def sentences(self) -> list[str]:
        """One per table and rule."""
        said = []
        for (table, rule), ids in self.ids.items():
            more = self.counts[table, rule] - len(ids)
            said.append(
                f"the new database would refuse {self.counts[table, rule]} of {table}: {rule}: "
                + ", ".join(ids) + (f" and {more} more" if more else "")
            )
        return said


async def refused_rows(copy: Copy) -> tuple[int, list[str]]:
    """
    Try every moved row against the new database's rules.

    Returns:
        How many rows were tried, and a sentence for each table and rule that
        some would break
    """
    source = copy.source
    keys = await _MadeUpKeys.of(source)
    people = cast(People, keys)
    ctx = Context(
        source, people, await MessageKeys.read(source), copy.new.instance_key, OWNER_USER_ID,
    )
    moved = [table for table in TABLES if table.how == "moved"]
    refusals = _Refusals()
    async with copy.people.db.engine.connect() as raw:
        connection = await raw.execution_options(**_IN_TRIAL)
        try:
            await _make_tables(connection, [table.name for table in moved])
            for table in moved:
                trial = _Trial(connection, keys, refusals, table.name, table.key)
                if table.name == "users":
                    await trial.rows(
                        m.User, await source.all("SELECT * FROM users"),
                        lambda row: (user_values(row), None, None),
                    )
                elif table.name in ("accounts", "dav_accounts"):
                    await _accounts(copy, trial, dav=table.name == "dav_accounts")
                else:
                    await _table_rows(copy, ctx, trial, table)
        finally:
            await connection.rollback()
    return refusals.tried, refusals.sentences()


async def _make_tables(connection: AsyncConnection, names: list[str]) -> None:
    """The moved tables again, empty, with their rules. A rule about a table
    that is not among them (who holds an account's keys) is left out."""
    links = (await connection.execute(text(
        "SELECT c.conname, r.relname, pg_get_constraintdef(c.oid) FROM pg_constraint c "
        "JOIN pg_class r ON r.oid = c.conrelid JOIN pg_class f ON f.oid = c.confrelid "
        "WHERE c.contype = 'f' AND r.relnamespace = 'public'::regnamespace "
        "AND r.relname = ANY(:names) AND f.relname = ANY(:names)"
    ), {"names": names})).all()
    for name in names:
        await connection.execute(text(
            f'CREATE TEMPORARY TABLE "{name}" (LIKE public."{name}" INCLUDING CONSTRAINTS '
            "INCLUDING INDEXES INCLUDING DEFAULTS INCLUDING GENERATED)"
        ))
    for rule, name, definition in links:
        pointing = definition.replace("REFERENCES public.", "REFERENCES ").replace(
            "REFERENCES ", "REFERENCES pg_temp.",
        )
        await connection.execute(text(
            f'ALTER TABLE pg_temp."{name}" ADD CONSTRAINT "{rule}" {pointing}'
        ))


_Placed = tuple[Values | None, uuid.UUID | None, uuid.UUID | None]


@dataclass
class _Trial:
    """One table being tried."""

    connection: AsyncConnection
    keys: _MadeUpKeys
    refusals: _Refusals
    name: str
    key: tuple[str, ...]
    _batch: list[tuple[str, Values, uuid.UUID | None, uuid.UUID | None]] = field(
        default_factory=list,
    )

    async def rows(self, model: Any, rows: list[Row], place: Callable[[Row], _Placed]) -> None:
        """Try rows that are at hand."""
        for row in rows:
            await self.one(model, row, place)
        await self.flush(model)

    async def one(self, model: Any, row: Row, place: Callable[[Row], _Placed]) -> None:
        """Bring one row into the new form and put it on the pile."""
        self.refusals.tried += 1
        there = [str(row[name]) for name in self.key if name in row.keys()]
        row_id = "|".join(there) or "a row without an id"
        try:
            values, user, account = place(row)
        except DoesNotOpen as problem:
            self.refusals.add(self.name, row_id, str(problem))
            return
        except Exception as error:  # noqa: BLE001 -- whatever it is, the copy would stop at it
            self.refusals.add(self.name, row_id, f"{type(error).__name__} while it is reshaped")
            return
        if values is None:
            return
        for name in _LONG_TEXTS:
            if isinstance(values.get(name), str):
                values[name] = values[name][:_TEXT_KEPT]
        self._batch.append((row_id, values, user, account))
        if len(self._batch) >= BATCH_ROWS:
            await self.flush(model)

    async def flush(self, model: Any) -> None:
        """Try the pile together, and row by row if that does not work."""
        batch, self._batch = self._batch, []
        together: dict[tuple[Any, ...], list[tuple[str, Values]]] = {}
        for row_id, values, user, account in batch:
            # One statement takes rows of one person, one account and one set of columns.
            together.setdefault((user, account, *sorted(values)), []).append((row_id, values))
        for (user, account, *_), rows in together.items():
            if await self._refused(model, [values for _, values in rows], user, account) is None:
                continue
            for row_id, values in rows:
                rule = await self._refused(model, [values], user, account)
                if rule is not None:
                    self.refusals.add(self.name, row_id, rule)

    async def _refused(
        self, model: Any, rows: list[Values], user: uuid.UUID | None, account: uuid.UUID | None,
    ) -> str | None:
        """Which rule these rows break together, if one."""
        ring = None if user is None else self.keys.ring(user)
        try:
            with unsealed(ring, account):
                async with self.connection.begin_nested():
                    await self.connection.execute(insert(model.__table__), rows)
        except StatementError as error:
            if isinstance(error, DBAPIError) and error.connection_invalidated:
                raise
            return rule_of(error)
        return None


async def _accounts(copy: Copy, trial: _Trial, *, dav: bool) -> None:
    """Mail or calendar accounts: also whether each password opens."""
    owners = "dav_account_owners o ON o.dav_account_id" if dav else (
        "account_owners o ON o.account_id"
    )
    rows = await copy.source.all(
        f"SELECT t.*, o.user_id AS _user FROM {trial.name} t JOIN {owners} = t.id"
    )
    await trial.rows(
        m.DavAccount if dav else m.Account, rows,
        lambda row: (copy.account_values(row, dav=dav), row["_user"], row["id"]),
    )


async def _table_rows(copy: Copy, ctx: Context, trial: _Trial, table: Table) -> None:
    ctx.table = table.name
    query, args = await copy.select(table, hashed=True), await copy.arguments(table, ctx)
    async for row in copy.source.stream(query, args, large=table.large):
        await trial.one(
            table.model, row, lambda r: (shaped(ctx, table, r), r["_user"], r["_account"]),
        )
    await trial.flush(table.model)
