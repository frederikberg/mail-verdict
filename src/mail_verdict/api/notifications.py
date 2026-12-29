"""
Notification centre API.

GET  /api/accounts/:id/notifications              -- list, newest first
GET  /api/accounts/:id/notifications/unacknowledged-count -- badge count
POST /api/accounts/:id/notifications/:notification_id/ack -- acknowledge one
POST /api/accounts/:id/notifications/ack-all       -- acknowledge every
  unacknowledged notification for the account
GET  /api/notifications                           -- every account of the caller's, newest first

Built on PostIMAP's sync_notifications: a durable, acknowledgeable record
of a write that gave up permanently, including a send that never left.
Requires PostIMAP >= 1.3.0 -- see postimap/contract.py.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query

from mail_verdict.api.access import owned_account
from mail_verdict.api.deps import current_scope, get_sync_notification_repo
from mail_verdict.api.events import get_event_ring
from mail_verdict.api.schemas import NotificationCountResponse, NotificationResponse
from mail_verdict.auth.ownership import owner_of_account
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import SyncNotification
from mail_verdict.outbox.outcome import went_out_headline
from mail_verdict.postimap.actions import acknowledge_all_notifications, acknowledge_notification
from mail_verdict.postimap.contract import read_postimap_info, supports_sync_notifications
from mail_verdict.push.relay import get_relay_client_if_ready

router = APIRouter(
    prefix="/accounts/{account_id}/notifications", tags=["notifications"],
    dependencies=[Depends(owned_account)],
)
all_accounts_router = APIRouter(prefix="/notifications", tags=["notifications"])

_UNSUPPORTED_DETAIL = (
    "The notification centre requires PostIMAP service_version >= 1.3.0; "
    "the running instance reports {version}."
)


async def _require_support() -> None:
    """Raise 501 unless the running PostIMAP has sync_notifications."""
    db = get_db_connection()
    async with db.session() as session:
        info = await read_postimap_info(session)
    if info is None or not supports_sync_notifications(info):
        raise HTTPException(
            status_code=501,
            detail=_UNSUPPORTED_DETAIL.format(version=info.service_version if info else "unknown"),
        )


def _to_response(row: SyncNotification) -> NotificationResponse:
    response = NotificationResponse.model_validate(row, from_attributes=True)
    response.headline = went_out_headline(row.action, row.error_class, row.detail)
    return response


@router.get("", response_model=list[NotificationResponse])
async def list_notifications(
    account_id: uuid.UUID,
    unacknowledged_only: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[NotificationResponse]:
    """List notifications for an account, newest first."""
    await _require_support()
    repo = get_sync_notification_repo()
    rows = await repo.list_for_account(
        account_id, unacknowledged_only=unacknowledged_only, limit=limit,
    )
    return [_to_response(row) for row in rows]


@all_accounts_router.get("", response_model=list[NotificationResponse])
async def list_all_notifications(
    unacknowledged_only: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
    scope: Scope = Depends(current_scope),
) -> list[NotificationResponse]:
    """Every one of the caller's accounts' notifications in one list, newest
    first -- inactive accounts included (see SyncNotificationRepository.list_all)."""
    await _require_support()
    rows = await get_sync_notification_repo().list_all(
        scope.account_ids, unacknowledged_only=unacknowledged_only, limit=limit,
    )
    return [_to_response(row) for row in rows]


@router.get("/unacknowledged-count", response_model=NotificationCountResponse)
async def get_unacknowledged_count(account_id: uuid.UUID) -> NotificationCountResponse:
    """Unacknowledged notification count -- what a bell badge renders."""
    await _require_support()
    repo = get_sync_notification_repo()
    count = await repo.unacknowledged_count(account_id)
    return NotificationCountResponse(unacknowledged=count)


async def _announce_notifications_changed(account_id: uuid.UUID) -> None:
    """
    Push notification.new -- the same event a new notification's own
    PostIMAP trigger fires, reused here for the opposite direction.

    PostIMAP's own contract fires this only on insert, never on the
    acknowledged_at update this endpoint makes (that column is a
    consumer's own read state, not something PostIMAP's contract
    considers worth a NOTIFY). Acknowledgement is explicitly account-wide
    rather than per-person, so a second person or device looking at the
    same mailbox's bell badge is exactly the case a push here is for --
    reusing "notification.new" costs nothing, since the client's own
    handler for it already does no more than re-query the list and count.
    """
    event_ring = get_event_ring()
    if event_ring is not None:
        await event_ring.add(account_id, "notification.new", {"account_id": str(account_id)})
    # An unacknowledged notification counts in the owner's badge
    # (alerts/badge.py); their phones hear of the lower number through the
    # same silent read-sync push a resolved alert sends.
    relay = get_relay_client_if_ready()
    if relay is not None:
        db = get_db_connection()
        async with db.session() as session:
            owner = await owner_of_account(session, account_id)
        if owner is not None:
            relay.schedule_read_sync(db, str(owner))


@router.post("/{notification_id}/ack", status_code=204)
async def acknowledge(account_id: uuid.UUID, notification_id: int) -> None:
    """Acknowledge one notification."""
    await _require_support()
    db = get_db_connection()
    async with db.session() as session:
        await acknowledge_notification(session, account_id, notification_id)
    await _announce_notifications_changed(account_id)


@router.post("/ack-all", status_code=204)
async def acknowledge_all(account_id: uuid.UUID) -> None:
    """Acknowledge every unacknowledged notification for the account."""
    await _require_support()
    db = get_db_connection()
    async with db.session() as session:
        await acknowledge_all_notifications(session, account_id)
    await _announce_notifications_changed(account_id)
