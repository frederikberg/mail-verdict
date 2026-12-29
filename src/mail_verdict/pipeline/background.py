"""The pipeline: new mail is queued for it, and its queue is worked."""

from __future__ import annotations

from collections.abc import Sequence

from mail_verdict.auth.scope import Scope
from mail_verdict.background.registry import Background
from mail_verdict.database.repository import AccountPrefsRepository
from mail_verdict.pipeline.enqueue import (
    RECONCILE_INTERVAL_SECONDS,
    RECONCILE_LOCK_KEY,
    enqueue_live_arrival,
    reconcile_once,
    record_folder_watermark,
)
from mail_verdict.pipeline.runner import PipelineRunner
from mail_verdict.postimap.listener import PostimapEvent


def register(background: Background) -> None:
    """Plug the pipeline in."""
    services = background.services
    if background.process == "web":
        PipelineRunner(
            services.db, services.settings, services.credentials,
            AccountPrefsRepository(services.db), services.event_ring, services.notifier,
        ).register(services.queues)

    async def handle(_scope: Scope, changes: Sequence[PostimapEvent]) -> None:
        for change in changes:
            if change.type == "folder":
                if change.op == "sync_complete":
                    await record_folder_watermark(services.db, change)
            elif change.op == "insert" and change.origin == "sync":
                await enqueue_live_arrival(services.db, change, services.settings)

    background.journal("pipeline", handle, types=["message", "folder"])
    background.person_timer(
        "pipeline", RECONCILE_LOCK_KEY,
        lambda scope: reconcile_once(services.db, services.settings, scope),
        every_seconds=RECONCILE_INTERVAL_SECONDS,
    )
