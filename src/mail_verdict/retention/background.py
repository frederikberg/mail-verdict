"""Trash and Junk are emptied when overdue."""

from __future__ import annotations

from mail_verdict.background.registry import Background
from mail_verdict.retention.sweep import (
    SWEEP_INTERVAL_SECONDS,
    SWEEP_LOCK_KEY,
    sweep_retention_once,
)


def register(background: Background) -> None:
    """Plug it in."""
    db = background.services.db
    background.person_timer(
        "retention", SWEEP_LOCK_KEY, lambda scope: sweep_retention_once(db, scope),
        every_seconds=SWEEP_INTERVAL_SECONDS,
    )
