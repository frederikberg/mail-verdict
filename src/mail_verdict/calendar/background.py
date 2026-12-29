"""Invitations that arrive by mail."""

from __future__ import annotations

from collections.abc import Sequence

from mail_verdict.auth.scope import Scope
from mail_verdict.background.registry import Background
from mail_verdict.calendar.intake import CalendarIntakeHandler
from mail_verdict.calendar.repository import (
    CalendarIntakeRepository,
    CalendarPrefsRepository,
    CollectionRepository,
    DavAccountRepository,
    DavObjectRepository,
)
from mail_verdict.postimap.listener import PostimapEvent


def register(background: Background) -> None:
    """Plug the intake in."""
    db = background.services.db
    intake = CalendarIntakeHandler(
        db, CalendarIntakeRepository(db), DavObjectRepository(db), CalendarPrefsRepository(db),
        CollectionRepository(db), DavAccountRepository(db),
    )

    async def handle(_scope: Scope, changes: Sequence[PostimapEvent]) -> None:
        for change in changes:
            if change.op == "insert" and change.origin == "sync":
                await intake.handle_message_event(change)

    background.journal("invitations", handle, types=["message"])
