"""
Signed-in phones, browsers and machine clients (auth/sign_ins.py), and
revoking them.

Anyone sees and revokes their own; an admin any one, and every sign-in of a
person at once. Revoking also deletes the push subscriptions registered
under the sign-in. Revoking keeps the row, so the same sign-in stays refused;
a phone or browser signed in again is a new row.

A person's list of devices is /api/unlock/devices, and a sign-in belongs to
one of them: revoking it here removes that device too, unless it is the
device signing itself out. An admin ends sign-ins only: what a person can
unlock with is not theirs to take.

GET  /api/me/sign-ins                          -- the caller's sign-ins
POST /api/me/sign-ins/current/revoke           -- sign out the sign-in making the request
POST /api/me/sign-ins/{sign_in_id}/revoke      -- revoke one of them
GET  /api/admin/sign-ins                       -- every sign-in (?user_id=, ?kind=)
POST /api/admin/sign-ins/{sign_in_id}/revoke   -- revoke any one
POST /api/admin/users/{user_id}/sign-out       -- revoke every sign-in of a user
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import ColumnElement, select
from sqlalchemy.orm import defer

from mail_verdict.api.deps import require_admin, require_principal
from mail_verdict.auth.principal import Principal
from mail_verdict.auth.sign_ins import revoke_sign_ins
from mail_verdict.auth.ways_in import get_ways_in
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import Opener, SignIn, User
from mail_verdict.seal.keys import ring_for, unsealed

me_router = APIRouter(prefix="/me/sign-ins", tags=["sign-ins"])
admin_router = APIRouter(prefix="/admin", tags=["sign-ins"], dependencies=[Depends(require_admin)])


class SignInResponse(BaseModel):
    """One sign-in. `name` is what a phone or client calls itself
    (X-Device-Name); `current` is the sign-in making this request."""

    id: uuid.UUID
    user_id: uuid.UUID
    kind: Literal["phone", "browser", "machine"]
    name: str | None
    subject: str
    first_seen_at: datetime
    last_seen_at: datetime
    revoked_at: datetime | None
    current: bool


class SignOutResponse(BaseModel):
    """How many sign-ins a sign-out revoked."""

    revoked: int


def _response(
    row: SignIn, principal: Principal, names: dict[uuid.UUID, str | None],
) -> SignInResponse:
    return SignInResponse(
        id=row.id, user_id=row.user_id, kind=row.kind,  # type: ignore[arg-type]
        name=names.get(row.id), subject=row.subject, first_seen_at=row.first_seen_at,
        last_seen_at=row.last_seen_at, revoked_at=row.revoked_at,
        current=row.id == principal.sign_in_id,
    )


async def _list(principal: Principal, *conditions: ColumnElement[bool]) -> list[SignInResponse]:
    """The matching sign-ins. A name is sealed for the person it belongs to,
    so an admin sees other people's sign-ins without one."""
    mine = ring_for(principal.user_id, frozenset())
    async with get_db_connection().session() as session:
        names: dict[uuid.UUID, str | None] = {}
        if mine is not None:
            with unsealed(mine):
                names = dict((await session.execute(
                    select(SignIn.id, SignIn.name)
                    .where(*conditions, SignIn.user_id == principal.user_id)
                )).tuples().all())
        rows = (
            await session.execute(
                select(SignIn).options(defer(SignIn.name, raiseload=True))
                .where(*conditions).order_by(
                    SignIn.revoked_at.is_not(None), SignIn.last_seen_at.desc(), SignIn.id,
                )
            )
        ).scalars().all()
    return [_response(row, principal, names) for row in rows]


async def _revoke_one(sign_in_id: uuid.UUID, principal: Principal, *, own: bool) -> SignInResponse:
    async with get_db_connection().session() as session:
        whose = await session.scalar(select(SignIn.user_id).where(SignIn.id == sign_in_id))
        if whose is None:
            raise HTTPException(status_code=404, detail="Sign-in not found")
        if own and whose != principal.user_id:
            raise HTTPException(status_code=403, detail="Not your sign-in")
    await revoke_sign_ins(SignIn.id == sign_in_id, actor_user_id=principal.user_id)
    return (await _list(principal, SignIn.id == sign_in_id))[0]


@me_router.get("", response_model=list[SignInResponse])
async def list_own_sign_ins(
    principal: Principal = Depends(require_principal),
) -> list[SignInResponse]:
    """The caller's sign-ins, live ones first, most recently seen first."""
    return await _list(principal, SignIn.user_id == principal.user_id)


@me_router.post("/current/revoke", response_model=SignInResponse)
async def revoke_current_sign_in(
    principal: Principal = Depends(require_principal),
) -> SignInResponse:
    """Sign out the phone or browser making this request, and delete the
    push subscriptions registered under it: what a phone app calls at
    sign-out, while it still holds its token. Its next request is refused.
    400 for a machine client, whose subject would stay refused for good --
    an access key is signed out from the list or by an admin."""
    if principal.sign_in_id is None:
        raise HTTPException(status_code=404, detail="This request carries no sign-in")
    async with get_db_connection().session() as session:
        kind = await session.scalar(select(SignIn.kind).where(SignIn.id == principal.sign_in_id))
    if kind == "machine":
        raise HTTPException(
            status_code=400,
            detail="an access key is signed out from the list of sign-ins, not by itself",
        )
    return await _revoke_one(principal.sign_in_id, principal, own=True)


@me_router.post("/{sign_in_id}/revoke", response_model=SignInResponse)
async def revoke_own_sign_in(
    sign_in_id: uuid.UUID, principal: Principal = Depends(require_principal),
) -> SignInResponse:
    """Revoke one of the caller's sign-ins and remove the device it belongs
    to; its next request is refused. Naming the current one is a sign-out: the
    device stays set up. 403 for someone else's; 409 `last_way_in` if the
    device is the only way in."""
    async with get_db_connection().session() as session:
        devices = [] if sign_in_id == principal.sign_in_id else (await session.scalars(
            select(Opener.id).join(SignIn, SignIn.id == Opener.sign_in_id).where(
                Opener.user_id == principal.user_id, SignIn.id == sign_in_id,
                SignIn.kind != "machine",
            )
        )).all()
    if devices:
        await get_ways_in().remove_devices(principal.user_id, set(devices))
    return await _revoke_one(sign_in_id, principal, own=True)


@admin_router.get("/sign-ins", response_model=list[SignInResponse])
async def list_sign_ins(
    user_id: uuid.UUID | None = Query(default=None),
    kind: Literal["phone", "browser", "machine"] | None = Query(default=None),
    principal: Principal = Depends(require_principal),
) -> list[SignInResponse]:
    """Every sign-in, or one user's, or one kind's (`machine` is the list of
    access keys)."""
    conditions: list[ColumnElement[bool]] = []
    if user_id is not None:
        conditions.append(SignIn.user_id == user_id)
    if kind is not None:
        conditions.append(SignIn.kind == kind)
    return await _list(principal, *conditions)


@admin_router.post("/sign-ins/{sign_in_id}/revoke", response_model=SignInResponse)
async def revoke_sign_in(
    sign_in_id: uuid.UUID, principal: Principal = Depends(require_principal),
) -> SignInResponse:
    """Revoke any sign-in."""
    return await _revoke_one(sign_in_id, principal, own=False)


@admin_router.post("/users/{user_id}/sign-out", response_model=SignOutResponse)
async def sign_out_user(
    user_id: uuid.UUID, principal: Principal = Depends(require_principal),
) -> SignOutResponse:
    """Revoke every sign-in of a user: their phones, their browsers and
    their machine clients. Their phones and browsers can sign in again; a
    machine client's subject stays refused."""
    async with get_db_connection().session() as session:
        if await session.get(User, user_id) is None:
            raise HTTPException(status_code=404, detail="User not found")
    return SignOutResponse(
        revoked=await revoke_sign_ins(SignIn.user_id == user_id, actor_user_id=principal.user_id)
    )
