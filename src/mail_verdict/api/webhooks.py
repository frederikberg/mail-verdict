"""
Webhook delivery API: what a rule's webhook action has queued, retrying a
failed delivery, and the backfill over existing mail. Each covers the caller's
own mail only: a delivery carries the message it was queued for, so somebody
else's deliveries are neither listed nor sent anywhere by a retry.

POST /api/webhooks/deliveries               -- list, newest first; body name, status, limit
POST /api/webhooks/deliveries/{id}/retry    -- re-queue a failed delivery
POST /api/webhooks/retry-failed             -- re-queue every failed delivery of one webhook
POST /api/webhooks/backfill                 -- queue the webhook for existing mail

A webhook goes by the name its person gave it, which therefore travels in bodies
and never in an address.

Deliveries are made by the webhooks queue's worker (webhooks/worker.py);
nothing here makes a request to a webhook's URL. A delivery shows its
status and the last HTTP status or error class, never a header value or a
response body.

The URL a webhook posts to is whatever the rule says. Where it may lead is
decided when the request is made (webhooks/worker.py): to public addresses,
and for an administrator's rule also to those only the server can reach.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from mail_verdict.api.deps import current_scope
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import WebhookDelivery
from mail_verdict.pipeline.revisions import PipelineRevisionRepository
from mail_verdict.pipeline.template import current_or_template
from mail_verdict.webhooks import repository
from mail_verdict.webhooks.backfill import (
    BackfillCursor,
    WebhookNotConfiguredError,
    backfill_webhook,
    find_webhook,
)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

_MAX_BACKFILL_MESSAGES = 5000


class WebhookDeliveryOut(BaseModel):
    """One queued or finished delivery."""

    id: uuid.UUID
    name: str
    account_id: uuid.UUID
    message_id: uuid.UUID | None
    origin: str
    status: str
    attempts: int
    http_status: int | None
    last_error: str | None
    next_attempt_at: datetime
    delivered_at: datetime | None
    created_at: datetime


class WebhookBackfillCursor(BaseModel):
    """Where a truncated backfill stopped."""

    received_at: datetime
    message_id: uuid.UUID


class WebhookDeliveriesRequest(BaseModel):
    """Which deliveries to list; every one without a name and a status."""

    name: str | None = None
    status: str | None = None
    limit: int = Field(default=100, ge=1, le=500)


class WebhookNamed(BaseModel):
    """The webhook meant, by the name it has in the caller's rules."""

    name: str


class WebhookBackfillRequest(WebhookNamed):
    """Which existing mail to queue the webhook for. `cursor` is the previous
    call's `next_cursor`; the same `since`, `until` and `limit` go with it."""

    since: datetime
    until: datetime | None = None
    limit: int = Field(default=1000, ge=1, le=_MAX_BACKFILL_MESSAGES)
    dry_run: bool = False
    cursor: WebhookBackfillCursor | None = None


class WebhookBackfillResponse(BaseModel):
    """What a backfill call found. When `truncated`, `next_cursor` goes into
    the next request to continue with the mail this call did not reach."""

    scanned: int
    matched: int
    queued: int
    already_queued: int
    truncated: bool
    next_cursor: WebhookBackfillCursor | None


async def _current_effect(scope: Scope, name: str) -> Any:
    """The webhook action `name` as the caller's own rules define it, or None
    when no enabled rule of theirs carries it (a retry then keeps the queued
    snapshot)."""
    definition = await PipelineRevisionRepository(get_db_connection()).current(
        scope.require_user()
    )
    if definition is None:
        return None
    try:
        return find_webhook(definition.stages, name)[1]
    except WebhookNotConfiguredError:
        return None


def _to_out(row: Any) -> WebhookDeliveryOut:
    return WebhookDeliveryOut.model_validate(row, from_attributes=True)


@router.post("/deliveries", response_model=list[WebhookDeliveryOut])
async def list_deliveries(
    request: WebhookDeliveriesRequest, scope: Scope = Depends(current_scope),
) -> list[WebhookDeliveryOut]:
    """List deliveries of the caller's mail, newest first."""
    async with get_db_connection().session() as session:
        rows = await repository.list_deliveries(
            session, account_ids=scope.account_ids, name=request.name, status=request.status,
            limit=request.limit,
        )
    return [_to_out(r) for r in rows]


@router.post("/deliveries/{delivery_id}/retry", status_code=202)
async def retry_delivery(
    delivery_id: uuid.UUID, scope: Scope = Depends(current_scope),
) -> dict[str, str]:
    """Re-queue a failed delivery with a fresh attempt budget, aimed at the
    rule's current URL, method and headers. Only a failed delivery moves; a
    delivered one is never sent again."""
    async with get_db_connection().session() as session:
        # Whose it is comes first: somebody else's name does not open.
        account_id = await session.scalar(
            select(WebhookDelivery.account_id).where(WebhookDelivery.id == delivery_id)
        )
        if account_id is None:
            raise HTTPException(status_code=409, detail="no failed delivery with that id")
        scope.require_account(account_id)
        name = (await session.execute(
            select(WebhookDelivery.name).where(WebhookDelivery.id == delivery_id)
        )).scalar_one()
    effect = await _current_effect(scope, name)
    async with get_db_connection().session() as session:
        if not await repository.requeue_failed(session, delivery_id, effect=effect):
            raise HTTPException(status_code=409, detail="no failed delivery with that id")
    return {"status": "queued"}


@router.post("/retry-failed", status_code=202)
async def retry_failed(
    request: WebhookNamed, scope: Scope = Depends(current_scope),
) -> dict[str, int]:
    """Re-queue every failed delivery of one webhook for the caller's mail,
    as the single retry does for one. Returns how many moved."""
    effect = await _current_effect(scope, request.name)
    async with get_db_connection().session() as session:
        return {
            "requeued": await repository.requeue_all_failed(
                session, request.name, account_ids=scope.account_ids, effect=effect,
            ),
        }


@router.post("/backfill", response_model=WebhookBackfillResponse)
async def backfill(
    request: WebhookBackfillRequest, scope: Scope = Depends(current_scope),
) -> WebhookBackfillResponse:
    """Queue the named webhook for existing mail its rule matches, oldest
    first, skipping mail that already has a delivery."""
    db = get_db_connection()
    definition = await current_or_template(PipelineRevisionRepository(db), scope.require_user())
    if not definition.enabled:
        raise HTTPException(status_code=409, detail="the pipeline is not enabled")
    try:
        result = await backfill_webhook(
            db, definition.stages, request.name, account_ids=scope.account_ids,
            since=request.since, until=request.until,
            limit=request.limit, dry_run=request.dry_run,
            after=(
                BackfillCursor(request.cursor.received_at, request.cursor.message_id)
                if request.cursor else None
            ),
        )
    except WebhookNotConfiguredError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return WebhookBackfillResponse(
        scanned=result.scanned, matched=result.matched, queued=result.queued,
        already_queued=result.already_queued, truncated=result.truncated,
        next_cursor=(
            WebhookBackfillCursor(
                received_at=result.next_cursor.received_at,
                message_id=result.next_cursor.message_id,
            ) if result.next_cursor else None
        ),
    )
