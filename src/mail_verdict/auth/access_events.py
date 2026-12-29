"""
The audit trail of access keys (`access_key_events`): a key was created,
changed, revoked, or refused something.

Rows are written in the transaction of the change they record. A row names
its subject without a foreign key, so the history of a removed key stays; it
goes with its user.

`detail` is sealed with the key of the person the access key belongs to,
whoever acts. While they are locked the row is written without it: when and
which key is known, what exactly is not.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.database.models import AccessKeyEvent
from mail_verdict.seal.keys import ring_for, unsealed

AccessKeyEventKind = Literal["created", "changed", "revoked", "refused"]


async def record_access_key_event(
    session: AsyncSession,
    subject: str,
    user_id: uuid.UUID,
    kind: AccessKeyEventKind,
    *,
    actor_user_id: uuid.UUID | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """Write one event in `session`; it is stored when the session commits.

    Args:
        subject: The token subject the key signs in as.
        user_id: The user the subject belongs to.
        kind: What happened.
        actor_user_id: Who did it, when a person did.
        detail: What changed or was refused, JSON-serialisable.
    """
    # What the caller has pending is sealed with the keys the caller bound.
    await session.flush()
    ring = ring_for(user_id, frozenset())
    with unsealed(ring):
        session.add(
            AccessKeyEvent(
                subject=subject, user_id=user_id, kind=kind, actor_user_id=actor_user_id,
                detail=None if ring is None else detail or {},
            )
        )
        await session.flush()
