"""
The alert for a chat that waits for its person: a confirmation card, a send
preview, a rule proposal, or the question whether to go on after the step
limit.

It is raised when a chat's status turns `waiting` and resolved -- dismissed,
as a click on it would -- when the status turns to anything else: the card
was answered on any device, it expired, the run was stopped or failed. A
deleted chat resolves its alert too. assistant/store.py's chat_write sees
every status change and calls these two; nothing else does.

Each wait is its own alert (the dedupe key carries the chat's version at the
moment it began), so answering one of two cards and waiting again for the
other raises a new one. Its url opens the chat, `/assistant?chat=<chat id>`,
and the chat's id is its object_id. It is pushed on the System channel
(push/channels.py) to the chat's owner. A client showing that chat leaves the
notification out; the alert still counts until the chat stops waiting.

Never raises: a chat is answered whether or not its alert could be written.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import update

from mail_verdict.alerts.dispatch import deliver_alert
from mail_verdict.alerts.resolve import announce_alerts_dismissed
from mail_verdict.api.events import get_event_ring
from mail_verdict.database.models import Alert
from mail_verdict.database.repository import AlertRepository
from mail_verdict.push.vapid import get_vapid_key_repo

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

logger = logging.getLogger(__name__)

ALERT_KIND = "assistant_waiting"
_BODY_MAX_LEN = 120


def chat_url(chat_id: uuid.UUID) -> str:
    """Where the alert opens: the chat, on whichever client."""
    return f"/assistant?chat={chat_id}"


async def raise_waiting(
    db: DatabaseConnection, *, user_id: uuid.UUID, chat_id: uuid.UUID, version: int,
    chat_title: str | None, waiting_text: str | None,
) -> None:
    """
    Alert the chat's owner that it waits for them.

    Args:
        db: Database connection
        user_id: The chat's owner
        chat_id: The chat
        version: The chat's version when it began to wait
        chat_title: The chat's name, if it has one
        waiting_text: What the first waiting item asks, in plain words
    """
    try:
        body = (waiting_text or "").strip().split("\n", 1)[0]
        if len(body) > _BODY_MAX_LEN:
            body = body[:_BODY_MAX_LEN] + "…"
        alert = await AlertRepository(db).create_user_alert(
            user_id=user_id,
            kind=ALERT_KIND,
            dedupe_key=f"assistant-waiting:{chat_id}:{version}",
            title=f"Waiting for your answer: {chat_title}" if chat_title
            else "The assistant waits for your answer",
            body=body or "Open the chat to answer.",
            url=chat_url(chat_id),
            object_id=chat_id,
        )
        if alert is None:
            return
        try:
            vapid_repo = get_vapid_key_repo()
        except RuntimeError:
            vapid_repo = None
        await deliver_alert(db, get_event_ring(), vapid_repo, alert)
    except Exception:
        logger.exception("Could not alert a waiting chat", extra={"chat_id": str(chat_id)})


async def resolve_waiting(db: DatabaseConnection, chat_id: uuid.UUID) -> None:
    """Dismiss the chat's open waiting alerts and tell its owner's devices."""
    try:
        async with db.session() as session:
            dismissed = list((await session.execute(
                update(Alert)
                .where(
                    Alert.kind == ALERT_KIND, Alert.object_id == chat_id,
                    Alert.dismissed_at.is_(None),
                )
                .values(dismissed_at=datetime.now(UTC))
                .returning(Alert.id)
            )).scalars().all())
        if dismissed:
            await announce_alerts_dismissed(db, get_event_ring(), dismissed)
    except Exception:
        logger.exception(
            "Could not resolve a waiting chat's alert", extra={"chat_id": str(chat_id)},
        )
