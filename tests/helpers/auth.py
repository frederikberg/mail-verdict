"""
Acting as a user in tests that bypass the authentication gate.

pg-layer tests mount bare routers on a FastAPI app of their own, with no
middleware, and MCP tests call tools in memory; neither has a request carrying
a token. These helpers give such code a caller:

- `act_as(app, scope)` answers every `Depends(current_scope)` of a bare app
  with `scope` (and `require_principal` with a matching principal).
- `as_principal(principal)` binds a principal around code that awaits
  current_scope() itself (MCP tools, the SSE endpoint).
- `owner_scope(...)` / `user_scope(...)` build the Scope to pass.

A Scope is a plain value: a test seeding accounts directly names the ones it
owns, without writing account_owners rows.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, text

from mail_verdict.api.deps import current_scope, require_principal, scope_even_locked
from mail_verdict.api.locked import answer_locked
from mail_verdict.auth.devices import Device, DeviceGate
from mail_verdict.auth.principal import OWNER_USER_ID, Principal, bind_principal
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection, get_db_connection
from mail_verdict.database.models import Account, AccountOwner, DavAccount, DavAccountOwner
from mail_verdict.seal.errors import PersonLocked
from mail_verdict.seal.keys import bind_keys, ring_for


def owner_scope(
    account_ids: Iterable[uuid.UUID] = (), dav_account_ids: Iterable[uuid.UUID] = (),
) -> Scope:
    """The instance owner (admin), owning the given accounts."""
    return Scope(
        user_id=OWNER_USER_ID, is_admin=True,
        account_ids=frozenset(account_ids), dav_account_ids=frozenset(dav_account_ids),
    )


def user_scope(
    user_id: uuid.UUID,
    account_ids: Iterable[uuid.UUID] = (),
    dav_account_ids: Iterable[uuid.UUID] = (),
    *,
    is_admin: bool = False,
) -> Scope:
    """An ordinary user (admin if asked), owning the given accounts. The
    user row must exist wherever the code under test writes user_id."""
    return Scope(
        user_id=user_id, is_admin=is_admin,
        account_ids=frozenset(account_ids), dav_account_ids=frozenset(dav_account_ids),
    )


def act_as(app: FastAPI, scope: Scope) -> None:
    """Make every request to a bare app act as `scope`."""
    principal = Principal(
        user_id=scope.require_user(), subject=f"test:{scope.user_id}", is_admin=scope.is_admin,
    )

    async def bound() -> Scope:
        ring = ring_for(scope.require_user(), scope.account_ids | scope.dav_account_ids)
        if ring is None:
            raise PersonLocked("the person's keys are locked")
        bind_keys(ring)
        return scope

    answer_locked(app)
    app.dependency_overrides[current_scope] = bound
    app.dependency_overrides[scope_even_locked] = bound
    app.dependency_overrides[require_principal] = lambda: principal


async def scope_of_everything(db: DatabaseConnection) -> Scope:
    """The owner's scope over every mail and DAV account that is nobody else's
    right now."""
    async with db.session() as session:
        accounts, dav_accounts = [
            (await session.scalars(
                select(account.id).outerjoin(owner, owned == account.id)
                .where(func.coalesce(owner.user_id, OWNER_USER_ID) == OWNER_USER_ID)
            )).all()
            for account, owner, owned in (
                (Account, AccountOwner, AccountOwner.account_id),
                (DavAccount, DavAccountOwner, DavAccountOwner.dav_account_id),
            )
        ]
    return owner_scope(accounts, dav_accounts)


def act_as_owner_of_everything(app: FastAPI, db: DatabaseConnection) -> None:
    """Make every request to a bare app act as the owner of every mail and
    DAV account in the database at the moment of the request that is nobody
    else's -- for tests of
    an endpoint's own behaviour on rows they seed directly, without writing
    ownership rows. Isolation between users is what tests with real
    ownership rows check."""
    principal = Principal(user_id=OWNER_USER_ID, subject="test:owner", is_admin=True)

    async def everything() -> Scope:
        scope = await scope_of_everything(db)
        bind_keys(ring_for(OWNER_USER_ID, scope.account_ids | scope.dav_account_ids))
        return scope

    answer_locked(app)
    app.dependency_overrides[current_scope] = everything
    app.dependency_overrides[scope_even_locked] = everything
    app.dependency_overrides[require_principal] = lambda: principal


async def owner_owns_everything() -> Scope:
    """The instance owner's scope over every mail account in the database
    right now, after giving the owner every account that has no owner row --
    for tests of an endpoint's own behaviour on rows they seed directly.
    Reads the global connection, which the pg layer's `migrated_db` sets."""
    db = get_db_connection()
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO account_owners (account_id, user_id) "
                "SELECT id, :owner FROM accounts ON CONFLICT DO NOTHING"
            ),
            {"owner": OWNER_USER_ID},
        )
    return await Scope.for_user(db, OWNER_USER_ID)


@contextmanager
def as_principal(principal: Principal) -> Iterator[None]:
    """Bind `principal` for code that resolves its own scope (current_scope()
    awaited directly). Enter it before an in-memory `fastmcp.Client(mcp)`
    opens, so the server's tasks inherit it."""
    with bind_principal(principal):
        yield


def from_a_set_up_device(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the whole application take every signed-in request as sent by a
    set-up device, for a test of something else that builds it without a
    keeper. tests/pg/test_unlock_pg.py holds the gate itself to its word."""

    async def admit(self: DeviceGate, principal: Principal, headers: object) -> Device:
        return Device(uuid.uuid4(), None, None)

    monkeypatch.setattr(DeviceGate, "admit", admit)
