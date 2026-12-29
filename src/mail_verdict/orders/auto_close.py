"""
The automatic close: an open order whose open/closed state still belongs
to the model is closed once nothing is expected of it any more.

Two rules, by whether the write call estimated an end date
(orders.expected_until -- an event, a trip's last day, a pickup deadline,
about a week after a parcel shipped):
- with a date: orders.auto_close_grace_days after the later of that date
  and the last activity (mail or file);
- without one: orders.auto_close_days after the last activity.
orders.auto_close_days = 0 turns the whole sweep off; a grace of 0 closes
as soon as the date has passed. Both settings are each user's own: an order
is judged by its owner's.

It runs for each unlocked person (orders/background.py): their settings are
theirs to read only then.

Skipped: an order a person opened or closed (open_set_by <> 'ai' -- a
reopen stays open until the next mail hands the decision back to the
model), an order never written, and an order whose text is stale (its
rewrite is queued and may still change expected_until).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from sqlalchemy import text

from mail_verdict.orders.announce import announce
from mail_verdict.orders.repository import OPEN_SET_BY_AUTO, OPEN_SET_BY_MODEL
from mail_verdict.orders.worker import ORDERS_LOCK_KEY

if TYPE_CHECKING:
    import uuid

    from mail_verdict.api.event_ring import EventRing
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.settings.service import SettingsService

logger = logging.getLogger(__name__)


async def close_overdue_orders(
    db: DatabaseConnection, *, user_id: uuid.UUID, days: int, grace_days: int,
) -> list[uuid.UUID]:
    """
    Close every open, model-owned, written, non-stale order of `user_id`
    that is overdue by the rules in this module's docstring.

    Returns:
        The ids of the orders closed
    """
    async with db.session() as session:
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": ORDERS_LOCK_KEY})
        result = await session.execute(
            text(
                """
                UPDATE orders
                SET is_open = false, open_set_by = :auto, updated_at = now()
                WHERE user_id = :user_id
                  AND is_open
                  AND open_set_by = :model
                  AND written_at IS NOT NULL
                  AND NOT text_stale
                  AND last_activity_at IS NOT NULL
                  AND CASE
                        WHEN expected_until IS NULL
                          THEN last_activity_at < now() - make_interval(days => :days)
                        ELSE greatest(last_activity_at, expected_until::timestamptz)
                          < now() - make_interval(days => :grace)
                      END
                RETURNING id
                """
            ),
            {
                "auto": OPEN_SET_BY_AUTO, "model": OPEN_SET_BY_MODEL, "user_id": user_id,
                "days": days, "grace": grace_days,
            },
        )
        return [row[0] for row in result.all()]


async def auto_close(
    db: DatabaseConnection, settings_service: SettingsService, event_ring: EventRing | None,
    *, user_id: uuid.UUID,
) -> None:
    """One person's pass: close what is overdue under their own settings
    (nothing when theirs is 0) and announce each closed order to them."""
    settings = settings_service.get_for_user("orders", user_id)
    days = int(settings["auto_close_days"])
    if days <= 0:
        return
    closed = await close_overdue_orders(
        db, user_id=user_id, days=days, grace_days=int(settings["auto_close_grace_days"]),
    )
    if not closed:
        return
    logger.info("Closed %d overdue orders of one user", len(closed))
    for order_id in closed:
        await announce(event_ring, user_id, order_id, "updated")
