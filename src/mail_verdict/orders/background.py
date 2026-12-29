"""Orders: their queue, mail that joins one, and what is tidied up."""

from __future__ import annotations

from collections.abc import Sequence

from mail_verdict.auth.scope import Scope
from mail_verdict.background.registry import Background
from mail_verdict.orders.auto_close import build_auto_close_timer
from mail_verdict.orders.documents import close_extraction_pool
from mail_verdict.orders.file_prune import build_file_prune_timer
from mail_verdict.orders.intake import enqueue_thread_follow_up
from mail_verdict.orders.worker import register_orders
from mail_verdict.postimap.listener import PostimapEvent


class _ExtractionPool:
    """The process pool attachments are read in, made on first use."""

    async def start(self) -> None:
        """Nothing to do."""

    async def stop(self) -> None:
        """End its processes."""
        close_extraction_pool()


def register(background: Background) -> None:
    """Plug orders in."""
    services = background.services

    async def handle(_scope: Scope, changes: Sequence[PostimapEvent]) -> None:
        for change in changes:
            if change.op == "insert" and change.origin == "sync":
                await enqueue_thread_follow_up(services.db, change)

    background.journal("orders", handle, types=["message"])
    if background.process == "web":
        register_orders(
            services.queues, services.db, services.credentials, services.settings,
            services.event_ring,
        )
    background.service(
        build_auto_close_timer(services.db, services.settings, services.event_ring)
    )
    background.service(
        build_file_prune_timer(services.db, services.config.order_files.failed_retention_days)
    )
    background.service(_ExtractionPool())
