"""Where mail lands: folder defaults, and mail that is read on arrival."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import select

from mail_verdict.auth.scope import Scope
from mail_verdict.background.registry import Background
from mail_verdict.database.models import Folder
from mail_verdict.filing.read_state import (
    RECONCILE_INTERVAL_SECONDS,
    RECONCILE_LOCK_KEY,
    Cursors,
    mark_read_on_landing,
    reconcile_read_state_once,
)
from mail_verdict.postimap.listener import PostimapEvent
from mail_verdict.providers import apply_folder_defaults, apply_folder_defaults_for_event


def register(background: Background) -> None:
    """Plug filing in."""
    services = background.services

    async def handle(_scope: Scope, changes: Sequence[PostimapEvent]) -> None:
        for change in changes:
            if change.type == "folder":
                if change.op in ("insert", "sync_complete"):
                    await apply_folder_defaults_for_event(services.db, change)
            elif (change.op == "insert" and change.origin == "sync") or (
                change.op == "update" and "folder_id" in change.changed
            ):
                await mark_read_on_landing(services.db, services.settings, change)

    async def catch_up(_scope: Scope, account_id: uuid.UUID) -> None:
        """A folder made during a gap gets its defaults; mail that landed in
        one is marked read by the timer."""
        async with services.db.session() as session:
            folder_ids = (
                await session.scalars(select(Folder.id).where(Folder.account_id == account_id))
            ).all()
            for folder_id in folder_ids:
                await apply_folder_defaults(session, account_id=account_id, folder_id=folder_id)

    background.journal("filing", handle, types=["message", "folder"], catch_up=catch_up)
    cursors: Cursors = {}

    async def reconcile(scope: Scope) -> None:
        await reconcile_read_state_once(
            services.db, scope, services.event_ring, services.settings, cursors,
        )

    background.person_timer(
        "read-state", RECONCILE_LOCK_KEY, reconcile, every_seconds=RECONCILE_INTERVAL_SECONDS,
    )
