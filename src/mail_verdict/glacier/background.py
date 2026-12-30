"""The archive: mail is moved off the provider and looked after."""

from __future__ import annotations

from mail_verdict.background.registry import Background
from mail_verdict.glacier.operations import ThreadCursors
from mail_verdict.glacier.sweep import SWEEP_LOCK_KEY, sweep_once


def register(background: Background) -> None:
    """Plug the archive in."""
    services = background.services
    cursors: ThreadCursors = {}
    background.person_timer(
        "archive", SWEEP_LOCK_KEY,
        lambda scope: sweep_once(
            services.db, scope, event_ring=services.event_ring, cfg=services.config.glacier,
            vapid_repo=services.vapid, cursors=cursors,
        ),
        every_seconds=services.config.glacier.interval_seconds,
    )
