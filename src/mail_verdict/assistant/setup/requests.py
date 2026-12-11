"""
Asking the person for a secret in the chat, and noticing the answer.

A secret request is a card with a key field: Save stores the value through
`PUT .../secrets/{name}` like any other secret. Once a value arrives under
the name an open request waits for, the request turns `filled` and the
assistant carries on by itself, so the person never has to say "done".
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import select

from mail_verdict.assistant.setup import chat
from mail_verdict.assistant.setup.providers import HelpLink
from mail_verdict.database.models import AssistantItem

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

_KIND = "secret_request"


async def ask(
    *, chat_id: uuid.UUID, run_id: uuid.UUID | None, name: str, prompt: str,
    field_label: str, help_link: HelpLink | None,
) -> uuid.UUID:
    """Put a secret request card into the chat. Returns its item id."""
    return await chat.writer().add_item(chat_id, run_id, {
        "kind": _KIND,
        "state": "open",
        "prompt": prompt,
        "secret_name": name,
        "field_label": field_label,
        "help_url": help_link.url if help_link else None,
        "help_label": help_link.label if help_link else None,
        "actions": [{"id": "cancel", "label": "Cancel", "style": "secondary"}],
        "fallback_text": f"{prompt} (enter it as the key “{name}”)",
    })


async def _open_requests(
    db: DatabaseConnection, chat_id: uuid.UUID, name: str,
) -> list[uuid.UUID]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(AssistantItem.id).where(
                        AssistantItem.chat_id == chat_id,
                        AssistantItem.kind == _KIND,
                        AssistantItem.payload["state"].astext == "open",
                        AssistantItem.payload["secret_name"].astext == name,
                    )
                )
            ).scalars().all()
        )


async def secret_saved(db: DatabaseConnection, chat_id: uuid.UUID, name: str) -> None:
    """A value was stored under `name`: fill every request waiting for it
    and let the assistant carry on. Nothing happens when none waits."""
    waiting = await _open_requests(db, chat_id, name)
    if not waiting:
        return
    writer = chat.writer()
    for item_id in waiting:
        await writer.update_item(chat_id, item_id, {"state": "filled", "actions": []})
    await writer.carry_on(
        chat_id, f"The person saved the secret “{name}”. Carry on with the setup.",
    )
