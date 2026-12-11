"""
Account API endpoints.

GET /api/accounts — list all accounts
POST /api/accounts — create account (writes credentials in contract format)
GET /api/accounts/:id — account detail
PATCH /api/accounts/:id — update account (bounces sync if credentials changed)
DELETE /api/accounts/:id — delete account (requires PostIMAP >= 1.0.1)
GET /api/accounts/:id/folders — folder listing with counts
GET /api/accounts/:id/sync-status — sync progress from PostIMAP sync_state
POST /api/accounts/:id/sync — trigger immediate sync via PG NOTIFY

PostIMAP integration: accounts table is PostIMAP-owned. AccountPrefs stores
MailVerdict-specific preferences. account.state/state_error is the
connectivity truth surface -- there is no separate test-connection probe,
and never any direct IMAP import.
"""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import case, select, text
from sqlalchemy import func as sa_func
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.access import owned_account
from mail_verdict.api.deps import current_scope, get_account_prefs_repo
from mail_verdict.api.events import get_event_ring
from mail_verdict.api.schemas import (
    AccountCreateRequest,
    AccountResponse,
    AccountUpdateRequest,
    FolderResponse,
    SyncStatusResponse,
)
from mail_verdict.api.unified import view_ids_by_folder
from mail_verdict.auth.ownership import (
    account_display_name,
    forget_account_owner,
    owned_account_name,
    owner_of_account,
    set_account_owner,
)
from mail_verdict.auth.scope import Scope
from mail_verdict.correspondents.index import forget_account as forget_correspondents
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import (
    Account,
    AccountPrefs,
    Folder,
    FolderPrefs,
    Message,
    SyncState,
)
from mail_verdict.orders.announce import announce as announce_order
from mail_verdict.orders.repository import delete_for_account as orders_delete_for_account
from mail_verdict.pipeline.scope import folder_in_pipeline_scope
from mail_verdict.postimap.actions import create_account as postimap_create_account
from mail_verdict.postimap.actions import delete_account as postimap_delete_account
from mail_verdict.postimap.actions import force_reconnect
from mail_verdict.postimap.actions import update_account as postimap_update_account
from mail_verdict.postimap.commands import request_sync_now
from mail_verdict.postimap.contract import (
    read_postimap_info,
    supports_account_delete,
    supports_imap_user_update,
)
from mail_verdict.settings import get_settings_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/accounts", tags=["accounts"])


def _build_account_response(
    account: Account,
    prefs: AccountPrefs | None = None,
) -> AccountResponse:
    """
    Build an AccountResponse combining Account + AccountPrefs fields.

    Args:
        account: PostIMAP Account model
        prefs: Optional MailVerdict AccountPrefs

    Returns:
        AccountResponse with merged fields
    """
    return AccountResponse(
        id=account.id,
        name=account_display_name(account.name),
        imap_host=account.imap_host,
        imap_port=account.imap_port,
        imap_user=account.imap_user,
        smtp_host=account.smtp_host,
        smtp_port=account.smtp_port,
        smtp_user=account.smtp_user,
        is_active=account.is_active,
        state=account.state,
        state_error=account.state_error,
        capabilities=account.capabilities,
        created_at=account.created_at,
        updated_at=account.updated_at,
        emoji=prefs.emoji if prefs else None,
        spam_enabled=prefs.spam_enabled if prefs else False,
        orders_enabled=prefs.orders_enabled if prefs else False,
        folder_order=prefs.folder_order if prefs else None,
        trash_retention_days=prefs.trash_retention_days if prefs else None,
        junk_retention_days=prefs.junk_retention_days if prefs else None,
        glacier_enabled=prefs.glacier_enabled if prefs else False,
        glacier_folder_id=prefs.glacier_folder_id if prefs else None,
        glacier_auto_days=prefs.glacier_auto_days if prefs else None,
        glacier_sweep_last_refusal=prefs.glacier_sweep_last_refusal if prefs else None,
    )


def unset_orders_models() -> list[str]:
    """The orders model tasks without a model, which an account's order
    bundling cannot be switched on without."""
    orders_settings = get_settings_service().get("orders")
    return [
        task for task in ("decide", "write")
        if not str(orders_settings.get(f"{task}_model") or "").strip()
    ]


@router.get("", response_model=list[AccountResponse])
async def list_accounts(scope: Scope = Depends(current_scope)) -> list[AccountResponse]:
    """List the caller's accounts with their preferences."""
    db = get_db_connection()
    async with db.session() as session:
        result = await session.execute(
            select(Account, AccountPrefs)
            .outerjoin(AccountPrefs, Account.id == AccountPrefs.account_id)
            .where(scope.account_filter(Account.id))
            .order_by(Account.name)
        )
        rows = list(result.all())
    return [_build_account_response(acct, prefs) for acct, prefs in rows]


@router.post("", response_model=AccountResponse, status_code=201)
async def create_account(
    request: AccountCreateRequest, scope: Scope = Depends(current_scope),
) -> AccountResponse:
    """Create a new IMAP account, owned by the caller.

    Credentials are written in the contract's consumer format (plaintext,
    0x00-prefixed) via postimap/actions.py; PostIMAP re-encrypts them
    itself once it picks the account up. The owner row is written in the
    same transaction, so the account is never visible without one.
    """
    owner = scope.require_user()
    db = get_db_connection()
    async with db.session() as session:
        account = await postimap_create_account(
            session,
            name=owned_account_name(owner, request.name),
            imap_host=request.imap_host,
            imap_port=request.imap_port,
            imap_user=request.imap_user,
            imap_password=request.imap_password or "",
            smtp_host=request.smtp_host,
            smtp_port=request.smtp_port,
            smtp_user=request.smtp_user,
            smtp_password=request.smtp_password,
            is_active=request.is_active,
        )
        await set_account_owner(session, account.id, owner)

        prefs = AccountPrefs(
            account_id=account.id,
            emoji=request.emoji,
            spam_enabled=request.spam_enabled,
            orders_enabled=request.orders_enabled,
            trash_retention_days=request.trash_retention_days,
            junk_retention_days=request.junk_retention_days,
        )
        session.add(prefs)
        await session.flush()
        await session.refresh(prefs)

        return _build_account_response(account, prefs)


@router.get(
    "/{account_id}", response_model=AccountResponse, dependencies=[Depends(owned_account)],
)
async def get_account(account_id: uuid.UUID) -> AccountResponse:
    """Get account detail by ID."""
    db = get_db_connection()
    async with db.session() as session:
        result = await session.execute(
            select(Account, AccountPrefs)
            .outerjoin(AccountPrefs, Account.id == AccountPrefs.account_id)
            .where(Account.id == account_id)
        )
        row = result.one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Account not found")
    account, prefs = row
    return _build_account_response(account, prefs)


@router.patch(
    "/{account_id}", response_model=AccountResponse, dependencies=[Depends(owned_account)],
)
async def update_account(
    account_id: uuid.UUID,
    request: AccountUpdateRequest,
) -> AccountResponse:
    """Update an existing account. Passwords are re-formatted if provided."""
    db = get_db_connection()
    all_values = request.model_dump(exclude_unset=True)
    if not all_values:
        raise HTTPException(status_code=400, detail="No fields to update")

    # Separate Account fields from AccountPrefs fields
    prefs_fields = {
        "emoji", "spam_enabled", "orders_enabled", "trash_retention_days", "junk_retention_days",
        "glacier_enabled", "glacier_auto_days",
    }
    account_values = {k: v for k, v in all_values.items() if k not in prefs_fields}
    prefs_values = {k: v for k, v in all_values.items() if k in prefs_fields}

    if prefs_values.get("orders_enabled") is True:
        unset = unset_orders_models()
        if unset:
            raise HTTPException(
                status_code=409,
                detail=f"Set the orders {' and '.join(unset)} model in Settings first",
            )

    new_imap_user = account_values.pop("imap_user", None)

    if "glacier_enabled" in prefs_values:
        async with db.session() as session:
            if prefs_values["glacier_enabled"]:
                # D6: the folder id is assigned once, on first enable, and
                # kept across a disable -- so a re-enable does not orphan
                # unified-view membership or folder prefs already set on it.
                existing_id = (
                    await session.execute(
                        select(AccountPrefs.glacier_folder_id).where(
                            AccountPrefs.account_id == account_id,
                        )
                    )
                ).scalar_one_or_none()
                if not existing_id:
                    prefs_values["glacier_folder_id"] = uuid.uuid4()
            else:
                # D7: disabling is refused while the glacier still holds
                # the only copy of anything -- or is on its way to
                # holding it. visible_at alone misses a row still
                # `copied` or `verified`: the sweep does not stop
                # working a row just because the switch went off (it
                # selects by glacier_folder_id, not by glacier_enabled),
                # so such a row would still be driven to expunged on a
                # glacier no read path will surface, leaving the message
                # readable nowhere. `state` excludes only the two
                # tombstones (restored, expunged) -- every other state is
                # still mid-flight toward holding the only copy.
                held = (
                    await session.execute(
                        text(
                            "SELECT count(*) FROM glacier_messages "
                            "WHERE account_id = :account_id "
                            "AND state NOT IN ('restored', 'expunged')"
                        ),
                        {"account_id": account_id},
                    )
                ).scalar_one()
                if held:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"the glacier still holds {held} message(s) -- restore or "
                            "permanently delete them first"
                        ),
                    )

    async with db.session() as session:
        result = await session.execute(select(Account).where(Account.id == account_id))
        account = result.scalar_one_or_none()
        if account is None:
            raise HTTPException(status_code=404, detail="Account not found")
        was_active = account.is_active

        # Naming the login the account already has is no change, so a client
        # sending its whole form is not refused on a PostIMAP that cannot
        # update it.
        if new_imap_user is not None and new_imap_user != account.imap_user:
            await require_imap_user_update_support(session)
            account_values["imap_user"] = new_imap_user

        credentials_changed = any(
            key in account_values for key in ("imap_user", "imap_password", "smtp_password")
        )

        if "name" in account_values:
            # Renamed inside the owner's own namespace (auth/ownership.py).
            owner = await owner_of_account(session, account_id)
            if owner is not None:
                account_values["name"] = owned_account_name(owner, account_values["name"])
        if account_values:
            await postimap_update_account(session, account_id, **account_values)

    if credentials_changed and was_active:
        # A credential rewritten on an already-running account is not
        # re-encrypted or used to reconnect until that account restarts --
        # without this, a corrected password or login shows no error and
        # nothing changes, which reads as the app ignoring the user.
        # PostIMAP from 1.12.0 restarts the sync itself for imap_user and
        # imap_password; the bounce is harmless there and the only restart
        # on an older one.
        await force_reconnect(db, account_id)

    # Update prefs if any prefs fields were provided. AccountPrefs is
    # MailVerdict's own table, with no PostIMAP trigger of its own -- a
    # patch touching only emoji/spam_enabled writes nothing PostIMAP
    # would fire an "account" event for, so another connected viewer
    # never sees it without a push of our own. account_values changing
    # is already covered by that upstream trigger; this fires
    # unconditionally when prefs changed so the two paths need no separate
    # tracking of which one actually happened.
    if prefs_values:
        prefs_repo = get_account_prefs_repo()
        await prefs_repo.update(account_id, **prefs_values)
        event_ring = get_event_ring()
        if event_ring is not None:
            await event_ring.add(
                account_id, "account.changed", {"id": str(account_id), "op": "update"},
            )

    # Re-fetch to return updated state
    async with db.session() as session:
        refreshed = await session.execute(
            select(Account, AccountPrefs)
            .outerjoin(AccountPrefs, Account.id == AccountPrefs.account_id)
            .where(Account.id == account_id)
        )
        acct, prefs = refreshed.one()
        return _build_account_response(acct, prefs)


@router.delete("/{account_id}", status_code=204, dependencies=[Depends(owned_account)])
async def delete_account(account_id: uuid.UUID) -> None:
    """
    Permanently delete an account and its entire mirrored mailbox.

    Requires PostIMAP service_version >= 1.0.1 (the DELETE grant on
    accounts). Against an older PostIMAP this reports the capability as
    unavailable rather than attempting a statement that fails on grants.
    Irreversible; touches nothing on the IMAP server itself.
    """
    db = get_db_connection()
    async with db.session() as session:
        await require_account_delete_support(session)
        result = await session.execute(select(Account).where(Account.id == account_id))
        if result.scalar_one_or_none() is None:
            raise HTTPException(status_code=404, detail="Account not found")
        owner = await owner_of_account(session, account_id)
        order_changes = await remove_mail_account(session, account_id)

    for order_id, change in order_changes:
        await announce_order(get_event_ring(), owner, order_id, change)


async def require_imap_user_update_support(session: AsyncSession) -> None:
    """501 unless PostIMAP grants updating an account's IMAP login (service_version >= 1.12.0)."""
    info = await read_postimap_info(session)
    if info is None or not supports_imap_user_update(info):
        raise HTTPException(
            status_code=501,
            detail=(
                "Changing the IMAP user requires PostIMAP service_version >= 1.12.0; "
                f"the running instance reports "
                f"{info.service_version if info else 'unknown'}."
            ),
        )


async def require_account_delete_support(session: AsyncSession) -> None:
    """501 unless PostIMAP grants deleting an account (service_version >= 1.0.1)."""
    info = await read_postimap_info(session)
    if info is None or not supports_account_delete(info):
        raise HTTPException(
            status_code=501,
            detail=(
                "Account deletion requires PostIMAP service_version >= 1.0.1; "
                f"the running instance reports "
                f"{info.service_version if info else 'unknown'}. "
                "Set is_active=false to pause syncing instead."
            ),
        )


async def remove_mail_account(
    session: AsyncSession, account_id: uuid.UUID,
) -> list[tuple[uuid.UUID, str]]:
    """
    Delete an existing account in `session`: its orders, its owner row, and
    the account with its whole mirrored mailbox (PostIMAP cascades the rest).

    Returns:
        The order changes to announce to its former owner.

    Raises:
        HTTPException: 409 while the glacier still holds mail of it.
    """
    # The glacier has no foreign key onto accounts (by design -- see
    # docs/architecture.md), so deleting the account would silently
    # orphan the only copy of everything in it rather than cascading.
    held = (
        await session.execute(
            text(
                "SELECT count(*) FROM glacier_messages "
                "WHERE account_id = :account_id AND visible_at IS NOT NULL"
            ),
            {"account_id": account_id},
        )
    ).scalar_one()
    if held:
        raise HTTPException(
            status_code=409,
            detail=(
                f"the glacier still holds {held} message(s) -- restore or permanently "
                "delete them first"
            ),
        )
    order_changes = await orders_delete_for_account(session, account_id)
    await forget_correspondents(session, account_id)
    await forget_account_owner(session, account_id)
    await postimap_delete_account(session, account_id)
    return order_changes


@router.get(
    "/{account_id}/folders", response_model=list[FolderResponse],
    dependencies=[Depends(owned_account)],
)
async def list_folders(account_id: uuid.UUID) -> list[FolderResponse]:
    """List all folders for an account with message counts and prefs."""
    db = get_db_connection()
    async with db.session() as session:
        # Query folders with prefs and aggregated message counts
        stmt = (
            select(
                Folder,
                FolderPrefs,
                sa_func.count(Message.id).label("total_count"),
                sa_func.count(
                    case((Message.is_seen.is_(False), Message.id))
                ).label("unread_count"),
            )
            .outerjoin(FolderPrefs, Folder.id == FolderPrefs.folder_id)
            .outerjoin(
                Message,
                (Message.folder_id == Folder.id) & Message.expunged_at.is_(None),
            )
            .where(Folder.account_id == account_id, Folder.deleted_at.is_(None))
            .group_by(Folder.id, FolderPrefs.folder_id)
            .order_by(Folder.imap_name)
        )
        result = await session.execute(stmt)
        rows = list(result.all())
        folder_ids = [f.id for f, _, _, _ in rows]

        glacier_row = None
        prefs = (
            await session.execute(
                select(AccountPrefs).where(AccountPrefs.account_id == account_id)
            )
        ).scalar_one_or_none()
        if prefs is not None and prefs.glacier_enabled and prefs.glacier_folder_id is not None:
            folder_ids.append(prefs.glacier_folder_id)
            counts = (
                await session.execute(
                    text(
                        "SELECT count(*) AS total, "
                        "count(*) FILTER (WHERE is_seen = false) AS unread "
                        "FROM glacier_messages WHERE account_id = :account_id "
                        "AND visible_at IS NOT NULL"
                    ),
                    {"account_id": account_id},
                )
            ).mappings().one()
            glacier_fp = (
                await session.execute(
                    select(FolderPrefs).where(FolderPrefs.folder_id == prefs.glacier_folder_id)
                )
            ).scalar_one_or_none()
            glacier_row = (prefs.glacier_folder_id, counts["total"], counts["unread"], glacier_fp)

        views = await view_ids_by_folder(session, folder_ids)

    responses = [
        FolderResponse(
            id=f.id,
            account_id=f.account_id,
            imap_name=f.imap_name,
            display_name=f.display_name or (fp.display_name if fp else None),
            special_use=(fp.special_use_override if fp else None) or f.special_use,
            mailbox_id=f.mailbox_id,
            initial_sync_done=f.initial_sync_done,
            backfill_total=f.backfill_total,
            idle_requested=f.idle_requested,
            idle_status=f.idle_status,
            last_synced_at=f.last_synced_at,
            sync_error=f.sync_error,
            created_at=f.created_at,
            unified_view_ids=views.get(f.id, []),
            is_visible=fp.is_visible if fp else True,
            pipeline_enabled=folder_in_pipeline_scope(
                (fp.special_use_override if fp else None) or f.special_use,
                fp.pipeline_enabled if fp else None,
            ),
            total_count=total,
            unread_count=unread,
        )
        for f, fp, total, unread in rows
    ]
    if glacier_row is not None:
        glacier_folder_id, total, unread, glacier_fp = glacier_row
        responses.append(
            FolderResponse(
                id=glacier_folder_id,
                account_id=account_id,
                imap_name="Glacier",
                display_name=glacier_fp.display_name if glacier_fp else None,
                special_use=None,
                mailbox_id=None,
                initial_sync_done=True,
                backfill_total=None,
                idle_requested=False,
                idle_status=None,
                last_synced_at=None,
                sync_error=None,
                created_at=None,
                unified_view_ids=views.get(glacier_folder_id, []),
                is_visible=glacier_fp.is_visible if glacier_fp else True,
                pipeline_enabled=False,
                total_count=total,
                unread_count=unread,
                kind="glacier",
            )
        )
    return responses


@router.get(
    "/{account_id}/sync-status", response_model=SyncStatusResponse,
    dependencies=[Depends(owned_account)],
)
async def get_sync_status(account_id: uuid.UUID) -> SyncStatusResponse:
    """Get sync status for an account (reads PostIMAP's sync_state table).

    Combines the account lifecycle state from accounts.state with
    detailed sync progress from the sync_state table.

    Args:
        account_id: UUID of the account to query.

    Returns:
        SyncStatusResponse with combined account state and sync progress.

    Raises:
        HTTPException: 404 if account not found.
    """
    db = get_db_connection()
    async with db.session() as session:
        acct_result = await session.execute(
            select(Account).where(Account.id == account_id)
        )
        account = acct_result.scalar_one_or_none()
        if account is None:
            raise HTTPException(status_code=404, detail="Account not found")

        sync_result = await session.execute(
            select(SyncState).where(SyncState.account_id == account_id)
        )
        ss = sync_result.scalar_one_or_none()

        return SyncStatusResponse(
            account_id=account.id,
            state=account.state,
            state_error=account.state_error,
            last_full_sync=ss.last_full_sync if ss else None,
            last_incr_sync=ss.last_incr_sync if ss else None,
            sync_tier=ss.sync_tier if ss else None,
            folders_synced=ss.folders_synced if ss else 0,
            folders_total=ss.folders_total if ss else 0,
            messages_synced=ss.messages_synced if ss else 0,
            error_count=ss.error_count if ss else 0,
            last_error=ss.last_error if ss else None,
            updated_at=ss.updated_at if ss else None,
        )


@router.post("/{account_id}/sync", dependencies=[Depends(owned_account)])
async def trigger_sync(account_id: uuid.UUID) -> dict[str, str]:
    """Trigger an immediate sync for an account via PG NOTIFY to PostIMAP.

    Sends a JSON payload on the 'postimap_commands' PG NOTIFY channel,
    which PostIMAP listens on to initiate an out-of-band sync cycle.

    Args:
        account_id: UUID of the account to sync.

    Returns:
        Dict confirming the sync request was sent.

    Raises:
        HTTPException: 404 if account not found.
    """
    db = get_db_connection()
    async with db.session() as session:
        result = await session.execute(select(Account).where(Account.id == account_id))
        if result.scalar_one_or_none() is None:
            raise HTTPException(status_code=404, detail="Account not found")

    await request_sync_now(db, account_id)

    return {"status": "sync_requested", "account_id": str(account_id)}
