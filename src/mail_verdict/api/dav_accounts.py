"""
DAV account API endpoints -- CalDAV/CardDAV servers.

GET    /api/dav-accounts               -- list, with each account's collections
GET    /api/dav-accounts/:id           -- one account
POST   /api/dav-accounts               -- add a server
PATCH  /api/dav-accounts/:id           -- update name/password/is_active
DELETE /api/dav-accounts/:id           -- remove the account and everything under it
POST   /api/dav-accounts/:id/sync      -- trigger an immediate sync

Requires PostIMAP >= 1.6.0 -- see postimap/contract.py's MIN_DAV_SERVICE_VERSION.
"""

from __future__ import annotations

import re
import uuid

from fastapi import APIRouter, Depends, HTTPException

from mail_verdict.api.deps import current_scope
from mail_verdict.api.schemas import (
    DavAccountCreateRequest,
    DavAccountResponse,
    DavAccountUpdateRequest,
    DavCollectionSummary,
    DavStateProblem,
)
from mail_verdict.auth.ownership import (
    account_display_name,
    forget_dav_account_owner,
    owned_account_name,
    owner_of_dav_account,
    set_dav_account_owner,
)
from mail_verdict.auth.scope import Scope
from mail_verdict.calendar.repository import DavAccountRepository
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import DavAccount, DavCollection
from mail_verdict.postimap.actions import (
    create_dav_account,
    delete_dav_account,
    force_reconnect_dav_account,
    update_dav_account,
)
from mail_verdict.postimap.commands import request_sync_now
from mail_verdict.postimap.contract import read_postimap_info, supports_dav
from mail_verdict.seal.keeper import get_key_service

router = APIRouter(prefix="/dav-accounts", tags=["dav-accounts"])

_UNSUPPORTED_DETAIL = (
    "Calendars and contacts require PostIMAP service_version >= 1.6.0; "
    "the running instance reports {version}."
)


async def require_dav_support() -> None:
    db = get_db_connection()
    async with db.session() as session:
        info = await read_postimap_info(session)
    if info is None or not supports_dav(info):
        raise HTTPException(
            status_code=501,
            detail=_UNSUPPORTED_DETAIL.format(version=info.service_version if info else "unknown"),
        )


_REFUSED_STATUS = re.compile(r"\b40[13]\b")
_REFUSED_WORDS = (
    "unauthorized", "forbidden", "authentication failed", "invalid credentials", "login failed",
)
_UNREACHABLE_WORDS = (
    "fetch failed", "econnrefused", "econnreset", "enotfound", "eai_again", "getaddrinfo",
    "ehostunreach", "enetunreach", "etimedout", "timed out", "timeout", "socket hang up",
)
_ACCOUNT_NOT_FOUND_WORDS = ("current-user-principal",)


def state_problem(state: str, state_error: str | None) -> DavStateProblem | None:
    """
    What a DAV account's error says went wrong. PostIMAP hands the error
    over as free text only, so the sign-in counts as refused only where the
    text says so (an HTTP 401 or 403, or the words a refusal is reported
    in); a network failure is named by the words the sync's fetch and
    socket layers write; a server that answers without showing the account
    (no principal found) is what a refused sign-in reads as when no status
    reaches the text. Anything else is unknown, never a password problem.

    Args:
        state: The account's state
        state_error: PostIMAP's text for it

    Returns:
        The kind, or None when the state is not an error
    """
    if state != "error":
        return None
    text = (state_error or "").lower()
    if _REFUSED_STATUS.search(text) or any(word in text for word in _REFUSED_WORDS):
        return "sign_in_refused"
    if any(word in text for word in _UNREACHABLE_WORDS):
        return "unreachable"
    if any(word in text for word in _ACCOUNT_NOT_FOUND_WORDS):
        return "account_not_found"
    return "unknown"


def _to_response(account: DavAccount, collections: list[DavCollection]) -> DavAccountResponse:
    return DavAccountResponse(
        id=account.id,
        name=account_display_name(account.name),
        discovery_url=account.url,
        username=account.username,
        is_active=account.is_active,
        state=account.state,  # type: ignore[arg-type]
        state_error=account.state_error,
        state_problem=state_problem(account.state, account.state_error),
        last_polled_at=account.last_polled_at,
        collections=[
            DavCollectionSummary(
                id=c.id, kind=c.kind, display_name=c.display_name,  # type: ignore[arg-type]
                sync_tier=c.sync_tier, initial_sync_done=c.initial_sync_done,
                total_count=c.total_count, backfill_total=c.backfill_total,
                last_synced_at=c.last_synced_at,
            )
            for c in collections
        ],
        created_at=account.created_at,
        updated_at=account.updated_at,
    )


@router.get("", response_model=list[DavAccountResponse])
async def list_dav_accounts(scope: Scope = Depends(current_scope)) -> list[DavAccountResponse]:
    """List every DAV account with its collections."""
    await require_dav_support()
    repo = DavAccountRepository(get_db_connection())
    accounts = await repo.list_owned(scope)
    responses = []
    for account in accounts:
        collections = await repo.list_collections(account.id)
        responses.append(_to_response(account, collections))
    return responses


@router.get("/{dav_account_id}", response_model=DavAccountResponse)
async def get_dav_account(
    dav_account_id: uuid.UUID, scope: Scope = Depends(current_scope),
) -> DavAccountResponse:
    """Get one DAV account with its collections."""
    await require_dav_support()
    repo = DavAccountRepository(get_db_connection())
    account = await repo.get_by_id(dav_account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="DAV account not found")
    scope.require_dav_account(account.id)
    collections = await repo.list_collections(dav_account_id)
    return _to_response(account, collections)


@router.post("", response_model=DavAccountResponse, status_code=201)
async def create_dav_account_endpoint(
    request: DavAccountCreateRequest, scope: Scope = Depends(current_scope),
) -> DavAccountResponse:
    """Add a CalDAV/CardDAV server, owned by the caller. PostIMAP discovers
    the principal and the two homes, then backfills every collection it
    finds. The owner row is written in the same transaction."""
    await require_dav_support()
    owner = scope.require_user()
    db = get_db_connection()
    keys = await get_key_service().new_account(owner, uuid.uuid4(), dav=True)
    async with db.session() as session:
        with keys.unsealed():
            account = await create_dav_account(
                session, keys, owner=owner, name=owned_account_name(owner, request.name),
                url=request.discovery_url, username=request.username, password=request.password,
            )
        await set_dav_account_owner(session, account.id, owner)
        return _to_response(account, [])


@router.patch("/{dav_account_id}", response_model=DavAccountResponse)
async def update_dav_account_endpoint(
    dav_account_id: uuid.UUID, request: DavAccountUpdateRequest,
    scope: Scope = Depends(current_scope),
) -> DavAccountResponse:
    """Update name, password or is_active."""
    await require_dav_support()
    values = request.model_dump(exclude_unset=True)
    if not values:
        raise HTTPException(status_code=400, detail="No fields to update")

    db = get_db_connection()
    repo = DavAccountRepository(db)
    existing = await repo.get_by_id(dav_account_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="DAV account not found")
    scope.require_dav_account(existing.id)
    credentials_changed = "password" in values
    was_active = existing.is_active

    async with db.session() as session:
        if "name" in values:
            # Renamed inside the owner's own namespace (auth/ownership.py).
            owner = await owner_of_dav_account(session, dav_account_id)
            if owner is not None:
                values["name"] = owned_account_name(owner, values["name"])
        await update_dav_account(session, dav_account_id, **values)

    if credentials_changed and was_active:
        # A credential rewritten on an already-running account is not
        # re-encrypted or used to reconnect until that account restarts --
        # the same trap api/accounts.py's update_account() documents for
        # mail. Without this, a corrected Nextcloud app password shows no
        # error and nothing changes, reading as the app ignoring the user.
        await force_reconnect_dav_account(db, dav_account_id)

    account = await repo.get_by_id(dav_account_id)
    assert account is not None
    collections = await repo.list_collections(dav_account_id)
    return _to_response(account, collections)


@router.delete("/{dav_account_id}", status_code=204)
async def delete_dav_account_endpoint(
    dav_account_id: uuid.UUID, scope: Scope = Depends(current_scope),
) -> None:
    """Permanently remove a DAV account and everything mirrored under it.
    Nothing on the server itself is touched."""
    await require_dav_support()
    db = get_db_connection()
    repo = DavAccountRepository(db)
    if await repo.get_by_id(dav_account_id) is None:
        raise HTTPException(status_code=404, detail="DAV account not found")
    scope.require_dav_account(dav_account_id)
    async with db.session() as session:
        await forget_dav_account_owner(session, dav_account_id)
        await delete_dav_account(session, dav_account_id)


@router.post("/{dav_account_id}/sync")
async def trigger_dav_sync(
    dav_account_id: uuid.UUID, scope: Scope = Depends(current_scope),
) -> dict[str, str]:
    """Wake this account's sync early, via the same postimap_commands
    channel mail accounts use -- both orchestrators listen, and the one
    owning the id acts."""
    await require_dav_support()
    repo = DavAccountRepository(get_db_connection())
    if await repo.get_by_id(dav_account_id) is None:
        raise HTTPException(status_code=404, detail="DAV account not found")
    scope.require_dav_account(dav_account_id)
    await request_sync_now(get_db_connection(), dav_account_id)
    return {"status": "sync_requested", "dav_account_id": str(dav_account_id)}
