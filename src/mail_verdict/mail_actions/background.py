"""Remembered action keys are forgotten after a while."""

from __future__ import annotations

from datetime import timedelta

from mail_verdict.background.registry import Background
from mail_verdict.mail_actions.submissions import build_submission_prune_timer


def register(background: Background) -> None:
    """Plug it in."""
    services = background.services
    background.service(build_submission_prune_timer(
        services.db, timedelta(hours=services.config.mail_actions.submission_retention_hours),
    ))
