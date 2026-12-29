"""
What happens when a scoped access key asks for something its grant does not
cover (auth/grants.py).

A key that suddenly asks for mail is the sign of a stolen credential, so a
refusal is recorded twice. The audit trail (`access_key_events`, kind
`refused`) keeps one row per key and route and hour, counting repeats in
`detail.count`; a key probing many different routes is capped at
MAX_ROWS_PER_HOUR rows, further refusals only raising `detail.suppressed` on
the newest. And the key's user gets one `access_key_refused` alert per key
and day, through the ordinary alert and push path.

Called by both gates, on the refusal path: a failure here is logged and never
becomes the answer to the request. A gate runs before any keys are bound, so
the key's user is named here. While they are locked nothing about the request
can be sealed for them: one row per key and hour says that something was
refused, and `tell_what_was_kept` raises its alert once they are unlocked.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from sqlalchemy import select, text

from mail_verdict.alerts.dispatch import deliver_alert
from mail_verdict.api.events import get_event_ring
from mail_verdict.auth.access_events import record_access_key_event
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import AccessKeyEvent, UserIdentity
from mail_verdict.database.repository import AlertRepository
from mail_verdict.push.vapid import get_vapid_key_repo
from mail_verdict.seal.keys import ring_for, unsealed

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mail_verdict.auth.grants import Refusal
    from mail_verdict.auth.principal import Principal

logger = logging.getLogger(__name__)

ALERT_KIND = "access_key_refused"
MAX_ROWS_PER_HOUR = 50
_WINDOW = timedelta(hours=1)
MAX_WHAT_LENGTH = 200


async def record_refusal(principal: Principal, refusal: Refusal) -> None:
    """Write the audit row and raise the day's alert for one refusal. Never
    raises: the request is refused whether or not this works."""
    try:
        await _record(principal, refusal.what[:MAX_WHAT_LENGTH], refusal)
    except Exception:
        logger.exception("Could not record a refused access key request")


async def _bump(session: AsyncSession, event_id: uuid.UUID, counter: str) -> None:
    """Add one to a counter of an event's detail."""
    event = await session.get(AccessKeyEvent, event_id)
    assert event is not None
    detail, start = event.detail or {}, 1 if counter == "count" else 0
    event.detail = {**detail, counter: detail.get(counter, start) + 1}


async def _record(principal: Principal, what: str, refusal: Refusal) -> None:
    ring = ring_for(principal.user_id, frozenset())
    now = datetime.now(timezone.utc)
    with unsealed(ring):
        async with get_db_connection().session() as session:
            await session.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtext('access_key_refusal'), hashtext(:key))"
                ),
                {"key": principal.subject},
            )
            recent = select(AccessKeyEvent.id).where(
                AccessKeyEvent.subject == principal.subject,
                AccessKeyEvent.kind == "refused",
                AccessKeyEvent.at >= now - _WINDOW,
            ).order_by(AccessKeyEvent.at.desc())
            if ring is None:
                kept = await session.scalar(recent.where(AccessKeyEvent.detail.is_(None)).limit(1))
                if kept is None:
                    await record_access_key_event(
                        session, principal.subject, principal.user_id, "refused",
                    )
                return
            rows = (await session.execute(recent.add_columns(AccessKeyEvent.detail))).all()
            same = next((row.id for row in rows if (row.detail or {}).get("what") == what), None)
            if same is not None:
                await _bump(session, same, "count")
            elif len(rows) >= MAX_ROWS_PER_HOUR:
                await _bump(session, rows[0].id, "suppressed")
            else:
                await record_access_key_event(
                    session, principal.subject, principal.user_id, "refused",
                    detail={"what": what, "scope": refusal.scope, "count": 1},
                )
        await _alert(
            principal.user_id, principal.subject, now,
            f"asked for {what}, which its scopes do not allow.",
        )


async def tell_what_was_kept(user_id: uuid.UUID) -> None:
    """Raise the alerts for what was refused while a person was locked. Called
    with their keys bound."""
    async with get_db_connection().session() as session:
        kept = (await session.scalars(
            select(AccessKeyEvent).where(
                AccessKeyEvent.user_id == user_id, AccessKeyEvent.kind == "refused",
                AccessKeyEvent.detail.is_(None),
            ).order_by(AccessKeyEvent.at).with_for_update()
        )).all()
        for event in kept:
            event.detail = {"what": None, "scope": None, "count": 1, "while_locked": True}
    for event in kept:
        await _alert(
            user_id, event.subject, event.at,
            "asked for something its scopes do not allow while your mail was locked.",
        )


async def _alert(user_id: uuid.UUID, subject: str, at: datetime, asked: str) -> None:
    """The one alert a person gets per key and day."""
    db = get_db_connection()
    async with db.session() as session:
        label = await session.scalar(
            select(UserIdentity.label).where(UserIdentity.subject == subject)
        )
    alert = await AlertRepository(db).create_user_alert(
        user_id=user_id,
        kind=ALERT_KIND,
        dedupe_key=f"access-key-refused:{subject}:{at.date().isoformat()}",
        title="Access key refused",
        body=f"The access key “{label or subject}” {asked}",
    )
    if alert is None:
        return
    try:
        vapid_repo = get_vapid_key_repo()
    except RuntimeError:
        vapid_repo = None
    await deliver_alert(db, get_event_ring(), vapid_repo, alert)
