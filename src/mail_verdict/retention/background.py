"""Trash and Junk are emptied when overdue."""

from __future__ import annotations

from mail_verdict.background.registry import Background
from mail_verdict.retention.sweep import build_retention_timer


def register(background: Background) -> None:
    """Plug it in."""
    services = background.services
    background.service(build_retention_timer(services.db))
