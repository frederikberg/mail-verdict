"""
What follows a mail account changing owner.

An order holds only mail of its own person, and everything it says is sealed
with that person's keys, so it never moves to somebody else: when an admin
gives an account away, the account's mail is taken out of the previous
owner's orders, and a catch-up of the new owner builds theirs from that mail.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import delete, select, text, update

from mail_verdict.database.models import Order, OrderDocument, OrderJob, OrderMail
from mail_verdict.orders import repository
from mail_verdict.orders.announce import OrderChange
from mail_verdict.orders.worker import ORDERS_LOCK_KEY

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def reassign_account(
    session: AsyncSession, account_id: uuid.UUID, new_user_id: uuid.UUID,
) -> list[OrderChange]:
    """
    Settle the orders that hold mail of an account whose owner is now
    `new_user_id`. Needs nobody's keys.

    This account's mail and its documents are taken out of every order of
    somebody else; an order left with no mail and no file is deleted, the
    rest is rewritten. The account's finished jobs go, so a catch-up of the
    new owner reads that mail again; jobs still waiting run for the new owner.

    The caller commits; the orders lock is taken here.

    Returns:
        (user_id, order_id, change) for each order to announce
    """
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": ORDERS_LOCK_KEY})
    affected = (
        await session.execute(
            select(Order.id, Order.user_id)
            .join(OrderMail, OrderMail.order_id == Order.id)
            .where(OrderMail.account_id == account_id, Order.user_id != new_user_id)
            .distinct()
        )
    ).all()

    changes: list[OrderChange] = []
    for order_id, previous_user_id in affected:
        await session.execute(
            delete(OrderDocument).where(
                OrderDocument.order_id == order_id, OrderDocument.source == "mail",
                OrderDocument.account_id == account_id,
            )
        )
        await session.execute(
            delete(OrderMail).where(
                OrderMail.order_id == order_id, OrderMail.account_id == account_id,
            )
        )
        remaining = await repository.recompute_aggregates(session, order_id)
        deleted = remaining == 0 and await repository.delete_order_if_empty(session, order_id)
        if not deleted:
            await repository.mark_text_stale(session, order_id)
            await repository.enqueue_write_job(session, order_id, priority=50)
        changes.append((previous_user_id, order_id, "deleted" if deleted else "updated"))

    # What a waiting job holds sealed is the previous owner's: it is dropped.
    await session.execute(
        update(OrderJob)
        .where(
            OrderJob.kind == "mail", OrderJob.account_id == account_id,
            OrderJob.outcome.is_(None),
        )
        .values(user_id=new_user_id, filter_reason=None, last_error=None)
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        delete(OrderJob).where(
            OrderJob.kind == "mail", OrderJob.account_id == account_id,
            OrderJob.outcome.is_not(None), OrderJob.user_id != new_user_id,
        )
    )
    return changes
