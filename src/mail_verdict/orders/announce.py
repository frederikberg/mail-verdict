"""
Telling a user's open clients that one of their orders changed.

An order belongs to one user, so its `order.updated` event goes on that
user's ring key (auth/scope.py's ring_keys) and reaches no one else.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mail_verdict.api.event_ring import EventRing


async def announce(
    event_ring: EventRing | None, user_id: uuid.UUID | None, order_id: uuid.UUID, change: str,
) -> None:
    """Push order.updated to the user the order belongs to (no one for an
    order nobody owns)."""
    if event_ring is None or user_id is None:
        return
    await event_ring.add(
        user_id, "order.updated", {"order_id": str(order_id), "change": change},
    )
