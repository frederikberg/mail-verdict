"""Sending: mail held back until its time, and mail that does not leave."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import timedelta

from sqlalchemy import select

from mail_verdict.auth.scope import Scope
from mail_verdict.background.registry import Background
from mail_verdict.database.models import Outbox
from mail_verdict.outbox.pending import build_pending_send_timer, build_taken_back_timer
from mail_verdict.outbox.stalled import (
    POLL_INTERVAL_SECONDS,
    STALLED_LOCK_KEY,
    raise_stalled_outbox_alerts_once,
    resolve_stalled_for_outbox_event,
)
from mail_verdict.postimap.commands import request_sync_now
from mail_verdict.postimap.listener import PostimapEvent


def register(background: Background) -> None:
    """Plug the outbox in."""
    services = background.services
    db = services.db

    async def handle(_scope: Scope, changes: Sequence[PostimapEvent]) -> None:
        sent = False
        for change in changes:
            async with db.session() as session:
                status = await session.scalar(
                    select(Outbox.status).where(Outbox.id == uuid.UUID(change.id))
                )
            if status == "sent":
                sent = True
                await resolve_stalled_for_outbox_event(db, services.event_ring, change.id)
        if sent:
            # The copy PostIMAP appended to Sent (or Drafts) reaches the mirror
            # only on that folder's next sync, a periodic cycle away for
            # anything but the inbox. Asking for one now lands it -- and the
            # open conversation's refresh with it -- in seconds.
            await request_sync_now(db, uuid.UUID(changes[0].account_id))

    background.journal("outbox", handle, types=["outbox"])
    background.service(build_pending_send_timer(db))
    background.service(build_taken_back_timer(
        db, timedelta(days=services.config.outbox.keep_taken_back_days),
    ))
    background.person_timer(
        "outbox-stalled", STALLED_LOCK_KEY,
        lambda scope: raise_stalled_outbox_alerts_once(
            db, scope, services.event_ring, services.vapid,
            threshold=timedelta(seconds=services.config.outbox.stalled_alert_after_seconds),
        ),
        every_seconds=POLL_INTERVAL_SECONDS,
    )
