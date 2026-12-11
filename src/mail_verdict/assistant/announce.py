"""
The assistant's live events. Each goes on the ring key of the user the chat
belongs to (api/events.py), so it reaches that user's streams and no one
else's. The payload models are api/assistant_schemas.py's EVENT_PAYLOADS.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel

from mail_verdict.api.assistant_schemas import (
    AssistantChatDeletedEvent,
    AssistantChatEvent,
    AssistantItemEvent,
    AssistantNotesEvent,
    AssistantSecretsEvent,
    ChatSecret,
    ChatSummary,
    _ItemBase,
)
from mail_verdict.api.events import get_event_ring


def _data(payload: BaseModel) -> dict[str, object]:
    return payload.model_dump(mode="json")


async def announce_chat(user_id: uuid.UUID, chat: ChatSummary) -> None:
    """A chat was opened, or its row changed: title, status, preview."""
    event_ring = get_event_ring()
    if event_ring is not None:
        await event_ring.add(user_id, "assistant.chat", _data(AssistantChatEvent(chat=chat)))


async def announce_chat_deleted(user_id: uuid.UUID, chat_id: uuid.UUID) -> None:
    """A chat was deleted."""
    event_ring = get_event_ring()
    if event_ring is not None:
        await event_ring.add(
            user_id, "assistant.chat_deleted", _data(AssistantChatDeletedEvent(chat_id=chat_id)),
        )


async def announce_item(user_id: uuid.UUID, item: _ItemBase) -> None:
    """An item was added to a chat or changed."""
    event_ring = get_event_ring()
    if event_ring is not None:
        payload = AssistantItemEvent(chat_id=item.chat_id, item=item)  # type: ignore[arg-type]
        await event_ring.add(user_id, "assistant.item", _data(payload))


async def announce_secrets(
    user_id: uuid.UUID, chat_id: uuid.UUID, secrets: list[ChatSecret],
) -> None:
    """The secrets of a chat changed. Carries names and states only: a
    ChatSecret has no field a value could sit in."""
    event_ring = get_event_ring()
    if event_ring is not None:
        payload = AssistantSecretsEvent(chat_id=chat_id, secrets=secrets)
        await event_ring.add(user_id, "assistant.secrets", _data(payload))


async def announce_notes(user_id: uuid.UUID, updated_at: datetime) -> None:
    """The user's notes changed."""
    event_ring = get_event_ring()
    if event_ring is not None:
        await event_ring.add(
            user_id, "assistant.notes", _data(AssistantNotesEvent(updated_at=updated_at)),
        )
