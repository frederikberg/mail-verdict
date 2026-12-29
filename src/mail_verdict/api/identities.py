"""
Identity API endpoints.

GET /api/identities — list identities, optionally scoped to one account
POST /api/identities — create an identity
PATCH /api/identities/:id — update address, display name or default status
DELETE /api/identities/:id — delete an identity

An identity is one address a mail account may send as. outbox.from_addr
(PostIMAP-owned) is a free-form string with no notion of which addresses
an account legitimately owns; resolve_send_from_addr() below is what
api/outbox.py and api/mcp_tools.py consult before writing it. Deleting an
identity has no effect on mail already sent -- from_addr is copied onto
the outbox row at insert time, never referenced by id.

The wire field is `address`; the column it is stored in is Identity.email.

At most one identity per account is the default, and an address is on an
account once, whatever its case: both are kept by _locked_identities below.
An account's first identity is always made the default regardless of
what the request asks for; deleting the default promotes the
next-oldest survivor; an account with none at all resolves to no
override, which is insert_outbox()'s own existing fallback to
accounts.imap_user -- unchanged for any account that never adopts this
table.
"""

from __future__ import annotations

import logging
import re
import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.deps import current_scope
from mail_verdict.api.events import get_event_ring
from mail_verdict.api.schemas import IdentityCreate, IdentityResponse, IdentityUpdate
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import Account, Identity
from mail_verdict.database.owner import owner_of

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/identities", tags=["identities"])


def _to_response(identity: Identity) -> IdentityResponse:
    return IdentityResponse(
        id=identity.id,
        account_id=identity.account_id,
        address=identity.email,
        display_name=identity.display_name,
        is_default=identity.is_default,
        created_at=identity.created_at,
    )


async def _locked_identities(session: AsyncSession, account_id: uuid.UUID) -> list[Identity]:
    """
    The account's identities, oldest first, with everybody else's changes to
    them held off until this transaction ends.

    Addresses are sealed, so the database cannot keep them unique: whoever
    writes one compares it with these, and the lock keeps two requests from
    both finding it free. It keeps the default single in the same way.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('identities'), hashtext(:account))"),
        {"account": str(account_id)},
    )
    return list(
        (
            await session.scalars(
                select(Identity)
                .where(Identity.account_id == account_id)
                .order_by(Identity.created_at, Identity.id)
            )
        ).all()
    )


async def _owned_identity(
    session: AsyncSession, scope: Scope, identity_id: uuid.UUID,
) -> Identity:
    """The identity, 404 if nothing has that id and 403 if it is not the
    caller's. Whose it is is asked first: another person's does not open."""
    account_id = await session.scalar(
        select(Identity.account_id).where(Identity.id == identity_id)
    )
    if account_id is None:
        raise HTTPException(status_code=404, detail="Identity not found")
    scope.require_account(account_id)
    return await session.get_one(Identity, identity_id)


def _named(identities: list[Identity], email: str) -> Identity | None:
    """The one with this address, whatever its case."""
    return next((i for i in identities if i.email.lower() == email.lower()), None)


async def _clear_default(
    session: AsyncSession, account_id: uuid.UUID, keep: uuid.UUID | None,
) -> None:
    """Unset is_default on every identity of the account except `keep`.

    The caller holds `_locked_identities`' lock.
    """
    stmt = select(Identity).where(
        Identity.account_id == account_id, Identity.is_default.is_(True),
    )
    if keep is not None:
        stmt = stmt.where(Identity.id != keep)
    result = await session.execute(stmt)
    for identity in result.scalars().all():
        identity.is_default = False
    await session.flush()


async def announce_identity_changed(account_id: uuid.UUID) -> None:
    """Push identity.changed -- Identity is MailVerdict's own table, so
    nothing upstream announces a create/update/delete here, and the
    compose "from" selector, reply/forward and RSVP all read the same
    list another open tab may be showing."""
    event_ring = get_event_ring()
    if event_ring is not None:
        await event_ring.add(account_id, "identity.changed", {"account_id": str(account_id)})


@router.get("", response_model=list[IdentityResponse])
async def list_identities(
    account_id: uuid.UUID | None = None, scope: Scope = Depends(current_scope),
) -> list[IdentityResponse]:
    """List the caller's identities, oldest first, optionally scoped to one account."""
    db = get_db_connection()
    async with db.session() as session:
        stmt = (
            select(Identity)
            .where(Identity.account_id.in_(scope.narrow(account_id)))
            .order_by(Identity.created_at)
        )
        result = await session.execute(stmt)
        identities = list(result.scalars().all())
    return [_to_response(identity) for identity in identities]


@router.post("", response_model=IdentityResponse, status_code=201)
async def create_identity(
    request: IdentityCreate, scope: Scope = Depends(current_scope),
) -> IdentityResponse:
    """
    Create an identity on an account.

    An address the account already sends as is answered with that identity,
    given the request's display name and default flag where it sets them:
    every account is created with its own address as an identity, and a
    client adding that address afterwards asks for what already exists.
    """
    scope.require_account(request.account_id)
    db = get_db_connection()
    email = request.address.strip()
    if not email:
        raise HTTPException(status_code=400, detail="address must not be empty")

    async with db.session() as session:
        account = await session.execute(
            select(Account.id).where(Account.id == request.account_id)
        )
        if account.scalar_one_or_none() is None:
            raise HTTPException(status_code=404, detail="Account not found")

        existing = _named(await _locked_identities(session, request.account_id), email)
        if existing is not None:
            if request.display_name is not None:
                existing.display_name = request.display_name
            if request.is_default and not existing.is_default:
                await _clear_default(session, request.account_id, keep=existing.id)
                existing.is_default = True
            await session.flush()
            response = _to_response(existing)
        else:
            response = await _insert_identity(session, request, email)
    await announce_identity_changed(request.account_id)
    return response


async def _insert_identity(
    session: AsyncSession, request: IdentityCreate, email: str,
) -> IdentityResponse:
    """A new identity row; the account's first is its default whatever
    the request asks."""
    has_any = await session.scalar(
        select(Identity.id).where(Identity.account_id == request.account_id).limit(1)
    )
    make_default = request.is_default or has_any is None
    if make_default:
        await _clear_default(session, request.account_id, keep=None)

    identity = Identity(
        account_id=request.account_id,
        user_id=owner_of(request.account_id),
        email=email,
        display_name=request.display_name,
        is_default=make_default,
    )
    session.add(identity)
    await session.flush()
    await session.refresh(identity)
    return _to_response(identity)


@router.patch("/{identity_id}", response_model=IdentityResponse)
async def update_identity(
    identity_id: uuid.UUID, request: IdentityUpdate, scope: Scope = Depends(current_scope),
) -> IdentityResponse:
    """Update an identity's address, display name or default status."""
    values = request.model_dump(exclude_unset=True)
    if not values:
        raise HTTPException(status_code=400, detail="No fields to update")

    db = get_db_connection()
    async with db.session() as session:
        identity = await _owned_identity(session, scope, identity_id)

        others = [
            i for i in await _locked_identities(session, identity.account_id)
            if i.id != identity.id
        ]
        await session.refresh(identity)

        if values.get("is_default") is False and identity.is_default:
            raise HTTPException(
                status_code=400,
                detail="Cannot unset the only default identity; "
                "set another identity as default instead",
            )

        if "address" in values:
            email = (values["address"] or "").strip()
            if not email:
                raise HTTPException(status_code=400, detail="address must not be empty")
            if _named(others, email) is not None:
                raise HTTPException(
                    status_code=409,
                    detail=f"{email!r} is already an identity on this account",
                )
            identity.email = email
        if "display_name" in values:
            identity.display_name = values["display_name"]
        if values.get("is_default") is True and not identity.is_default:
            await _clear_default(session, identity.account_id, keep=identity.id)
            identity.is_default = True

        await session.flush()
        await session.refresh(identity)
        response = _to_response(identity)
        changed_account_id = identity.account_id
    await announce_identity_changed(changed_account_id)
    return response


@router.delete("/{identity_id}", status_code=204)
async def delete_identity(
    identity_id: uuid.UUID, scope: Scope = Depends(current_scope),
) -> None:
    """
    Delete an identity.

    If it was the default and other identities remain on the account, the
    next-oldest survivor is promoted -- an account with any identities at
    all always has exactly one default, both before and after a delete.
    """
    db = get_db_connection()
    async with db.session() as session:
        identity = await _owned_identity(session, scope, identity_id)

        await _locked_identities(session, identity.account_id)
        await session.refresh(identity)
        was_default = identity.is_default
        account_id = identity.account_id
        await session.execute(delete(Identity).where(Identity.id == identity_id))

        if was_default:
            successor_id = await session.scalar(
                select(Identity.id)
                .where(Identity.account_id == account_id)
                .order_by(Identity.created_at)
                .limit(1)
            )
            if successor_id is not None:
                await session.execute(
                    update(Identity).where(Identity.id == successor_id).values(is_default=True)
                )
    await announce_identity_changed(account_id)


# Characters that make a display name a quoted string in an address
# (RFC 5322 specials).
_SPECIALS = re.compile(r'[()<>\[\]:;@\\,."]')


def from_line(email: str, display_name: str | None) -> str:
    """
    The From an identity sends as: `Name <address>`, the name quoted where
    it holds a special character, or the bare address without a name.

    Non-ASCII names stay as they are: PostIMAP's composer encodes the
    header itself, and an encoded word here would arrive encoded twice.
    """
    name = " ".join((display_name or "").split())
    if not name:
        return email
    if _SPECIALS.search(name):
        name = '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return f"{name} <{email}>"


async def resolve_send_from_addr(
    session: AsyncSession,
    account_id: uuid.UUID,
    identity_id: uuid.UUID | None,
) -> str | None:
    """
    Resolve the from_addr an outbox insert should carry: the identity's
    address with its display name (`from_line`).

    identity_id names one explicitly, validated to belong to account_id.
    None falls back to the account's default identity, if it has one; an
    account with no identities at all resolves to None, which
    insert_outbox() already treats as "use accounts.imap_user".

    Raises:
        HTTPException: 404 if identity_id names no identity, 400 if it
            names one belonging to a different account.
    """
    if identity_id is not None:
        belongs_to = await session.scalar(
            select(Identity.account_id).where(Identity.id == identity_id)
        )
        if belongs_to is None:
            raise HTTPException(status_code=404, detail=f"Identity {identity_id} not found")
        if belongs_to != account_id:
            raise HTTPException(
                status_code=400,
                detail=f"Identity {identity_id} belongs to a different account",
            )
        identity = await session.get_one(Identity, identity_id)
        return from_line(identity.email, identity.display_name)

    default = (
        await session.execute(
            select(Identity.email, Identity.display_name).where(
                Identity.account_id == account_id, Identity.is_default.is_(True),
            )
        )
    ).one_or_none()
    return from_line(default.email, default.display_name) if default else None
