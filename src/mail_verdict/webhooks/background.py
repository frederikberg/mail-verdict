"""Deliveries of webhooks."""

from __future__ import annotations

from mail_verdict.background.registry import Background
from mail_verdict.webhooks.worker import register_webhooks


def register(background: Background) -> None:
    """Plug webhooks in."""
    services = background.services
    if background.process == "web":
        register_webhooks(
            services.queues, services.db, services.secrets, services.config.webhooks,
            services.event_ring, services.vapid,
        )
