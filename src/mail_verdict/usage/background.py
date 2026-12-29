"""Token usage: exported and pruned."""

from __future__ import annotations

from mail_verdict.background.registry import Background
from mail_verdict.usage.export import build_usage_export_timer


def register(background: Background) -> None:
    """Plug it in."""
    services = background.services
    background.service(build_usage_export_timer(
        services.db, services.credentials, services.config.usage_export,
    ))
