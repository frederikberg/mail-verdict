"""The assistant: its runs, its timers, and chips of what was deleted."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import select

from mail_verdict.assistant.runner import (
    AssistantRunner,
    StoreChatWriter,
    init_runner,
    reset_runner,
)
from mail_verdict.assistant.setup import chat as setup_chat
from mail_verdict.assistant.setup.timers import create_timers
from mail_verdict.assistant.store import mark_dav_chips_missing
from mail_verdict.auth.scope import Scope
from mail_verdict.background.registry import Background, Services
from mail_verdict.database.models import DavCollection, DavObject
from mail_verdict.postimap.listener import PostimapEvent


class _Runner:
    """The runner, known to the routes that hand it chats."""

    def __init__(self, services: Services) -> None:
        self._services = services
        self._runner = AssistantRunner(services.db, services.config.assistant)

    async def start(self) -> None:
        """Take on runs."""
        init_runner(self._runner)
        setup_chat.connect(StoreChatWriter(self._services.db))
        await self._runner.start()

    async def stop(self) -> None:
        """Stop the runs at hand."""
        await self._runner.stop()
        reset_runner()


def register(background: Background) -> None:
    """Plug the assistant in."""
    services = background.services

    async def handle(_scope: Scope, changes: Sequence[PostimapEvent]) -> None:
        for change in changes:
            if change.op == "delete" or "deleted_at" in change.changed:
                await _chips_of_deleted(services, change)

    background.journal("assistant", handle, types=["dav_object"])
    background.service(_Runner(services))
    for timer in create_timers(services.db):
        background.service(timer)


async def _chips_of_deleted(services: Services, change: PostimapEvent) -> None:
    """An update that names `deleted_at` can also be a restore: only an object
    that is gone or carries the mark counts."""
    object_id = uuid.UUID(change.id)
    async with services.db.session() as session:
        found = (await session.execute(
            select(DavObject.deleted_at).where(DavObject.id == object_id)
        )).one_or_none()
        kind = await session.scalar(
            select(DavCollection.kind).where(
                DavCollection.id == uuid.UUID(change.collection_id)
            )
        ) if change.collection_id else None
    if found is None or found.deleted_at is not None:
        await mark_dav_chips_missing(
            services.db, uuid.UUID(change.account_id), kind, object_id,
        )
