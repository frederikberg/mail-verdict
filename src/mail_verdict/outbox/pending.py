"""
The undo-send staging table: hold a composed send for its grace window,
move it into outbox once the window passes uncancelled.

Inserting into PostIMAP's outbox table is itself the instruction to send
-- there is no consumer-writable column expressing a delay or a hold (see
outbox_attachments' own docstring in database/models.py). A send with a
nonzero undo window is therefore composed and written here first; the
periodic worker below moves a due, uncancelled row into outbox in the
transaction that removes it from this table, so a row is never
simultaneously live in outbox and still cancellable. It keeps its id there,
so a caller who accepted the send at staging time can keep resolving it --
see api/outbox.py's list_outbox(), which lists a still-staged row alongside
real outbox rows for exactly this reason.

The content is sealed the same way in both tables, so the worker needs
nobody's keys: a mail whose person was locked during the window still moves,
and PostIMAP sends it as soon as it can open it.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Collection
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.database.models import PendingSend, PendingSendAttachment
from mail_verdict.database.owner import owner_of
from mail_verdict.postimap.actions import draft_content, release_pending_send
from mail_verdict.queue.notify import ReconciliationTimer
from mail_verdict.seal.keys import sealing_for

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

logger = logging.getLogger(__name__)

_PENDING_SEND_LOCK_KEY = 761_034_500
_TAKEN_BACK_LOCK_KEY = 761_039_800
_CLEAR_INTERVAL_SECONDS = 3600.0

# A row's own grace window is measured in single-digit seconds, so the
# worker checking for one that has passed needs a poll far tighter than
# the pipeline reconciler's 30-second interval -- this is an
# implementation constant, not something a person would tune, unlike
# settings.outbox.undo_send_seconds itself.
_POLL_INTERVAL_SECONDS = 1.0

_BATCH_SIZE = 20

PendingAttachment = tuple[str, str | None, bytes, str | None]


async def stage_send(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    from_addr: str | None,
    to_addrs: list[str] | None,
    cc_addrs: list[str] | None,
    bcc_addrs: list[str] | None,
    subject: str | None,
    body_text: str | None,
    body_html: str | None,
    in_reply_to: str | None,
    references: list[str] | None,
    replaces_message_id: uuid.UUID | None,
    attachments: list[PendingAttachment],
    undo_seconds: float,
) -> PendingSend:
    """
    Insert a PendingSend row (and its attachments), due `undo_seconds` from now.

    Args:
        session: Active AsyncSession (caller commits)
        account_id: Account to send from
        from_addr: Sender address, already resolved -- the same value
            insert_outbox() would eventually be called with
        to_addrs: Recipient addresses
        cc_addrs: CC addresses
        bcc_addrs: BCC addresses
        subject: Message subject
        body_text: Plain text body
        body_html: HTML body, optional
        in_reply_to: The replied-to message's Message-ID header value
        references: Full References chain for threading
        replaces_message_id: The messages.id of the draft this row replaces
        attachments: (filename, content_type, data, content_id) tuples
        undo_seconds: Grace window before this becomes a real send

    Returns:
        The inserted PendingSend row (flushed, not yet committed)
    """
    row = PendingSend(
        account_id=account_id,
        user_id=owner_of(account_id),
        draft=draft_content(
            from_addr=from_addr, to_addrs=to_addrs, cc_addrs=cc_addrs, bcc_addrs=bcc_addrs,
            subject=subject, body_text=body_text, body_html=body_html,
            in_reply_to=in_reply_to, references=references,
        ),
        replaces_message_id=replaces_message_id,
        send_after=datetime.now(timezone.utc) + timedelta(seconds=undo_seconds),
    )
    with sealing_for(account_id):
        session.add(row)
        await session.flush()
        for filename, content_type, data, content_id in attachments:
            session.add(
                PendingSendAttachment(
                    pending_send_id=row.id,
                    meta={
                        "filename": filename, "content_type": content_type,
                        "content_id": content_id,
                    },
                    data=data,
                )
            )
        await session.flush()
    await session.refresh(row)
    return row


async def cancel_pending_send(session: AsyncSession, pending_send_id: uuid.UUID) -> bool:
    """
    Cancel a pending send, if it has not already been claimed by the worker.

    A single UPDATE is the whole race resolution: the worker's own claim
    query below locks a due row with SELECT ... FOR UPDATE inside the same
    transaction it deletes the row in, so this UPDATE either lands first
    (the worker's claim then excludes the row, since cancelled_at is no
    longer NULL) or blocks until the worker's transaction commits and the
    row is simply gone -- either way the two can never both believe they
    won.

    Args:
        session: Active AsyncSession (caller commits)
        pending_send_id: The PendingSend row to cancel

    Returns:
        True if this call cancelled it; False if it no longer exists or
        was already cancelled -- either means it is too late
    """
    result = await session.execute(
        update(PendingSend)
        .where(PendingSend.id == pending_send_id, PendingSend.cancelled_at.is_(None))
        .values(cancelled_at=func.now())
    )
    return (result.rowcount or 0) > 0  # type: ignore[attr-defined]


async def list_pending_sends(
    session: AsyncSession, account_ids: Collection[uuid.UUID],
) -> list[PendingSend]:
    """Uncancelled pending sends of these accounts, soonest first -- for
    the undo banner to rehydrate from on a fresh page load."""
    stmt = (
        select(PendingSend)
        .where(PendingSend.cancelled_at.is_(None), PendingSend.account_id.in_(account_ids))
        .order_by(PendingSend.send_after)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def _process_due_sends(db: DatabaseConnection) -> None:
    """One tick: move every due, uncancelled row into outbox, each in a
    transaction of its own, so that one that cannot move holds up none of the
    others. It stays where it is, and the stalled pass (stalled.py) tells its
    person."""
    async with db.session() as session:
        due = (
            await session.scalars(
                select(PendingSend.id)
                .where(PendingSend.cancelled_at.is_(None), PendingSend.send_after <= func.now())
                .order_by(PendingSend.send_after)
                .limit(_BATCH_SIZE)
            )
        ).all()
    for pending_send_id in due:
        try:
            async with db.session() as session:
                claimed = await session.scalar(
                    select(PendingSend.id)
                    .where(PendingSend.id == pending_send_id, PendingSend.cancelled_at.is_(None))
                    .with_for_update(skip_locked=True)
                )
                if claimed is not None:
                    await release_pending_send(session, claimed)
        except Exception:
            logger.exception(
                "Failed to move a due pending send into outbox",
                extra={"pending_send_id": str(pending_send_id)},
            )


async def clear_taken_back_once(db: DatabaseConnection, retention: timedelta) -> int:
    """
    Delete the sends taken back longer ago than `retention`, files included.
    The person has had the text back in a composer since then. Their keys stay
    (outbox/submissions.py), so a repeated request still sends nothing.

    Returns:
        How many were deleted
    """
    async with db.session() as session:
        result = await session.execute(
            delete(PendingSend).where(PendingSend.cancelled_at < func.now() - retention)
            .execution_options(synchronize_session=False)
        )
    deleted = int(getattr(result, "rowcount", 0) or 0)
    if deleted:
        logger.info("Cleared sends that were taken back", extra={"deleted": deleted})
    return deleted


def build_taken_back_timer(db: DatabaseConnection, retention: timedelta) -> ReconciliationTimer:
    """The advisory-locked periodic pass of clear_taken_back_once."""

    async def _callback() -> None:
        await clear_taken_back_once(db, retention)

    return ReconciliationTimer(db, _TAKEN_BACK_LOCK_KEY, _callback, _CLEAR_INTERVAL_SECONDS)


def build_pending_send_timer(db: DatabaseConnection) -> ReconciliationTimer:
    """The periodic pass that turns a due, uncancelled pending send into a
    real outbox row -- advisory-locked so only one replica runs it."""

    async def _callback() -> None:
        await _process_due_sends(db)

    return ReconciliationTimer(db, _PENDING_SEND_LOCK_KEY, _callback, _POLL_INTERVAL_SECONDS)
