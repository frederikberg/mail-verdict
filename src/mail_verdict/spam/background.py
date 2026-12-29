"""Learning from mail a person moves into or out of the junk folder."""

from __future__ import annotations

from collections.abc import Sequence

from mail_verdict.auth.scope import Scope
from mail_verdict.background.registry import Background
from mail_verdict.database.repository import FolderRepository, VerdictRepository
from mail_verdict.postimap.listener import PostimapEvent
from mail_verdict.spam.feedback import SpamFeedbackHandler
from mail_verdict.spam.processor import SpamFeedbackListener, set_spam_processor


def register(background: Background) -> None:
    """Plug the feedback in."""
    services = background.services
    listener = SpamFeedbackListener(
        feedback=SpamFeedbackHandler(
            services.db, VerdictRepository(services.db), services.event_ring,
        ),
        folder_repo=FolderRepository(services.db),
    )
    set_spam_processor(listener)

    async def handle(_scope: Scope, changes: Sequence[PostimapEvent]) -> None:
        for change in changes:
            await listener.handle_message_event(change)

    background.journal("spam", handle, types=["message"])
