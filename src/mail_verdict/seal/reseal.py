"""
Sealing a person's stored content again after all their locks were changed.

Changing all locks (auth/ways_in.py) retires the key a person's content is
sealed with and the key of each of their accounts, and new values are sealed
with their successors from that moment. What was stored before still names
the retired keys. `reseal` goes through every table this server owns, opens
each such value and seals it with the successor, and deletes a retired key
once no value here names it. The sync service does the same for its tables
and says so in `account_keys.resealed_at`.

Hashes and digests name no key and stay: the lookup secret is never replaced.
A value is written back as bytes, so nothing but its sealing changes, and a
row's `updated_at` is left alone. A row somebody is editing in that moment is
passed over: the edit seals it anew, or a later round does.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy import LargeBinary, Table, and_, delete, exists, func, or_, select, type_coerce
from sqlalchemy.exc import DBAPIError

from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, AccountKey, Base, DavAccount, PersonKey
from mail_verdict.seal.codec import KEY_ID_LEN, KEY_ID_OFFSET, SealKey, key_id_of
from mail_verdict.seal.keys import KeyRing
from mail_verdict.seal.types import Sealed, sealed_columns, stored

logger = logging.getLogger(__name__)

_BATCH = 200
# SQL counts bytes from 1.
_KEY_ID_FROM = KEY_ID_OFFSET + 1


def _names(column: Any, key_ids: list[bytes]) -> Any:
    """SQL: a stored value is sealed with one of these keys."""
    return func.substring(stored(column), _KEY_ID_FROM, KEY_ID_LEN).in_(key_ids)


def _own_tables() -> list[Table]:
    """The tables of this server that hold sealed values: PostIMAP's are the
    sync service's to seal again."""
    return [
        mapper.class_.__table__ for mapper in Base.registry.mappers
        if "PostIMAP's table" not in (mapper.class_.__doc__ or "")
        and sealed_columns(mapper.class_.__table__)
    ]


def _successor(ring: KeyRing, key_id: bytes) -> SealKey | None:
    """The key that took over from a retired one."""
    owners = [ring.person_keys(), *ring.account_keys().values()]
    return next((keys.current for keys in owners if keys.named(key_id) is not None), None)


async def reseal(db: DatabaseConnection, scope: Scope) -> bool:
    """
    Seal again what the retired keys of one person still hold in this
    server's tables, and delete each retired key nothing names any more. The
    caller has opened the person's content (`scope.unsealed()`).

    Args:
        db: Database connection
        scope: The person, with every account of theirs in reach

    Returns:
        Whether no retired key is left. One of an account stays until the sync
        service has moved its tables too
    """
    user_id, ring = scope.require_user(), scope.keys
    assert ring is not None
    async with db.session() as session:
        person_keys = (await session.scalars(select(PersonKey).where(
            PersonKey.user_id == user_id, PersonKey.retired_at.is_not(None),
        ))).all()
        account_keys = (await session.scalars(select(AccountKey).where(
            AccountKey.retired_at.is_not(None),
            or_(
                AccountKey.account_id.in_(
                    select(Account.id).where(Account.key_holder_id == user_id)
                ),
                AccountKey.dav_account_id.in_(
                    select(DavAccount.id).where(DavAccount.key_holder_id == user_id)
                ),
            ),
        ))).all()
    retired = [
        bytes(key_id) for key_id in (
            *(k.key_id for k in person_keys), *(k.key_id for k in account_keys),
        ) if key_id is not None
    ]
    if not retired:
        return True
    for table in _own_tables():
        await _reseal_table(db, table, user_id, ring, retired)
    left = False
    for key in person_keys:
        if await _named_here(db, bytes(key.key_id or b"")):
            left = True
        else:
            left |= not await _delete_key(db, PersonKey, key.id)
    for account_key in account_keys:
        if account_key.resealed_at is None or await _named_here(
            db, bytes(account_key.key_id or b""),
        ):
            left = True
        else:
            left |= not await _delete_key(db, AccountKey, account_key.id)
    return not left


async def _reseal_table(
    db: DatabaseConnection, table: Table, user_id: uuid.UUID, ring: KeyRing,
    retired: list[bytes],
) -> None:
    """One table: every value a retired key sealed, batch by batch."""
    columns = sealed_columns(table)
    keys = list(table.primary_key.columns)
    mine = (
        table.c.user_id == user_id if "user_id" in table.c
        else table.c.id == user_id if table.name == "users" else None
    )
    wanted = or_(*(_names(column, retired) for column in columns))
    # Skipping instead of waiting: a batch that holds some rows and waits for
    # others could stop an edit for good that does the same the other way round.
    query = (
        select(*keys, *(stored(c).label(c.name) for c in columns)).where(wanted)
        .with_for_update(skip_locked=True)
    )
    if mine is not None:
        query = query.where(mine)
    while True:
        async with db.session() as session:
            rows = (await session.execute(query.limit(_BATCH))).all()
            for row in rows:
                values: dict[Any, Any] = {}
                for column in columns:
                    raw = getattr(row, column.name)
                    if raw is None:
                        continue
                    kind = column.type
                    assert isinstance(kind, Sealed)
                    domain = kind.domain
                    key_id = key_id_of(raw, domain)
                    successor = _successor(ring, key_id) if key_id in retired else None
                    if successor is None:
                        continue
                    plain = ring.key_with_id(key_id, domain).open(raw, domain)
                    values[column] = type_coerce(
                        successor.seal(plain, domain, compress=kind.compress),
                        LargeBinary,
                    )
                if not values:
                    # Sealed with a key of somebody else's, or one out of reach.
                    return
                if "updated_at" in table.c:
                    values[table.c.updated_at] = table.c.updated_at
                await session.execute(
                    table.update().where(and_(*(k == getattr(row, k.name) for k in keys)))
                    .values(values)
                )
        if len(rows) < _BATCH:
            return


async def _named_here(db: DatabaseConnection, key_id: bytes) -> bool:
    """Whether any value in this server's own tables is sealed with this key.
    PostIMAP answers for its tables, some of which the server may not read: it
    sets `resealed_at`, and refuses the deletion of a key it still finds."""
    async with db.session() as session:
        for table in _own_tables():
            for column in sealed_columns(table):
                if await session.scalar(select(exists().where(_names(column, [key_id])))):
                    return True
    return False


async def _delete_key(db: DatabaseConnection, model: Any, row_id: uuid.UUID) -> bool:
    """Delete a retired key, if PostIMAP does not still use it."""
    try:
        async with db.session() as session:
            await session.execute(delete(model).where(model.id == row_id))
    except DBAPIError:
        logger.info("A retired key is still in use and stays")
        return False
    return True
