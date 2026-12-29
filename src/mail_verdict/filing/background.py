"""Where mail lands: folder defaults, and mail that is read on arrival."""

from __future__ import annotations

from collections.abc import Sequence

from mail_verdict.auth.scope import Scope
from mail_verdict.background.registry import Background
from mail_verdict.filing.read_state import build_read_state_timer, mark_read_on_landing
from mail_verdict.postimap.listener import PostimapEvent
from mail_verdict.providers import apply_folder_defaults_for_event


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

    background.journal("filing", handle, types=["message", "folder"])
    background.service(
        build_read_state_timer(services.db, services.event_ring, services.settings)
    )
