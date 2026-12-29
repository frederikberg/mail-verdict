"""Deliveries of webhooks."""

from __future__ import annotations

from mail_verdict.auth.scope import Scope
from mail_verdict.background.registry import Background
from mail_verdict.webhooks.worker import fail_exhausted_deliveries, register_webhooks

_SWEEP_LOCK_KEY = 761_042_000


def register(background: Background) -> None:
    """Plug webhooks in."""
    services = background.services
    cfg = services.config.webhooks
    if background.process == "web":
        register_webhooks(
            services.queues, services.db, services.secrets, cfg, services.event_ring,
            services.vapid,
        )

    async def sweep(scope: Scope) -> None:
        await fail_exhausted_deliveries(
            services.db, scope, cfg, services.event_ring, services.vapid,
        )

    background.person_timer(
        "webhooks-exhausted", _SWEEP_LOCK_KEY, sweep, every_seconds=cfg.lease_seconds,
    )
