"""
Asking the person for a secret in the chat, and noticing the answer.

A secret request is a card with a key field: Save stores the value through
`PUT .../secrets/{name}` like any other secret. Once a value arrives under
the name an open request waits for, the request turns `filled` and the
assistant carries on by itself, so the person never has to say "done".

A person who types the value into the message field instead, while a
request is open, has it caught before it becomes a message (looks_like_secret):
api/assistant.py keeps it as the secret asked for and the model never reads
it.
"""

from __future__ import annotations

import re
import uuid
from typing import TYPE_CHECKING

from sqlalchemy import select

from mail_verdict.assistant.setup import chat
from mail_verdict.assistant.setup.providers import HelpLink
from mail_verdict.database.models import AssistantItem

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

_KIND = "secret_request"
# A Google app password as Google shows it: four groups of four letters.
_APP_PASSWORD = re.compile(r"^[a-z]{4}( ?[a-z]{4}){3}$")
# A server name, which a person may well type while a key field is open.
_HOST_NAME = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$", re.IGNORECASE)


def looks_like_secret(text: str) -> bool:
    """
    Whether a message sent while a key field is open is the value it asks
    for rather than words: one word of 8 to 128 characters mixing letters
    with digits or symbols, not an address or a server name, or a Google
    app password. A sentence, a single plain word ("Nextcloud") or a port
    is left a message.
    """
    word = text.strip()
    if _APP_PASSWORD.match(word):
        return True
    if not 8 <= len(word) <= 128 or any(ch.isspace() for ch in word):
        return False
    if "@" in word or "://" in word or _HOST_NAME.match(word):
        return False
    return any(ch.isalpha() for ch in word) and any(not ch.isalpha() for ch in word)


async def open_request_name(db: DatabaseConnection, chat_id: uuid.UUID) -> str | None:
    """The secret name the chat's newest open request waits for, if any."""
    async with db.session() as session:
        found: str | None = await session.scalar(
            select(AssistantItem.payload["secret_name"].astext)
            .where(
                AssistantItem.chat_id == chat_id, AssistantItem.kind == _KIND,
                AssistantItem.payload["state"].astext == "open",
            )
            .order_by(AssistantItem.seq.desc())
            .limit(1)
        )
    return found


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
