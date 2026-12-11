"""
Asking the person for a secret in the chat, and noticing the answer.

A secret request is a card with a key field: Save stores the value through
`PUT .../secrets/{name}` like any other secret. Once a value arrives under
the name an open request waits for, the request turns `filled` and the
assistant carries on by itself, so the person never has to say "done".

A person who types the value into the message field instead, while a
request is open and is what the chat waits on (awaited_secret_name), has it
caught before it becomes a message (looks_like_secret): api/assistant.py
keeps it as the secret asked for and the model never reads it. The notice
saying so offers to take it back (typed_secret_taken_back).
"""

from __future__ import annotations

import re
import uuid
from typing import TYPE_CHECKING

from sqlalchemy import select

from mail_verdict.assistant import secrets
from mail_verdict.assistant.setup import chat
from mail_verdict.assistant.setup.providers import HelpLink
from mail_verdict.database.models import AssistantItem

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

_KIND = "secret_request"
# The one action of an open request.
_CANCEL = [{"id": "cancel", "label": "Cancel", "style": "secondary"}]
# A Google app password as Google shows it: four groups of four letters.
_APP_PASSWORD = re.compile(r"^[a-z]{4}( ?[a-z]{4}){3}$")
# A server name, with a port or a path or neither, which a person may well
# type while a key field is open.
_SERVER = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+(:\d{1,5})?(/\S*)?$", re.IGNORECASE)
# A sign-in name: lowercase parts joined by dots, underscores or hyphens.
_SIGN_IN_NAME = re.compile(r"^[a-z]+([._-][a-z0-9]+)+$")
# The action of the notice that says a typed message was kept as a secret.
NOT_THE_PASSWORD = "not_password"


def looks_like_secret(text: str) -> bool:
    """
    Whether a message sent while a key field is open is the value it asks
    for rather than words: one word of 8 to 128 characters mixing letters
    with digits or symbols, not an address, a server (with a port or a
    path) or a lowercase sign-in name, or a Google app password. A
    sentence, a single plain word ("Nextcloud") or a port is left a message.
    """
    word = text.strip()
    if _APP_PASSWORD.match(word):
        return True
    if not 8 <= len(word) <= 128 or any(ch.isspace() for ch in word):
        return False
    if "@" in word or "://" in word or _SERVER.match(word) or _SIGN_IN_NAME.match(word):
        return False
    return any(ch.isalpha() for ch in word) and any(not ch.isalpha() for ch in word)


async def awaited_secret_name(db: DatabaseConnection, chat_id: uuid.UUID) -> str | None:
    """
    The secret name the chat's newest open request waits for, while that
    request is what the chat waits on: nothing of the person's came after
    it, and no text of the assistant's after it asks them a question,
    whose answer would otherwise be taken for the value.
    """
    async with db.session() as session:
        request = (await session.execute(
            select(AssistantItem.seq, AssistantItem.payload["secret_name"].astext.label("name"))
            .where(
                AssistantItem.chat_id == chat_id, AssistantItem.kind == _KIND,
                AssistantItem.payload["state"].astext == "open",
            )
            .order_by(AssistantItem.seq.desc())
            .limit(1)
        )).first()
        if request is None:
            return None
        later = (await session.execute(
            select(AssistantItem.kind, AssistantItem.payload["text"].astext.label("text"))
            .where(
                AssistantItem.chat_id == chat_id, AssistantItem.seq > request.seq,
                AssistantItem.kind.in_(("user_message", "assistant_text")),
            )
        )).all()
    if any(i.kind == "user_message" or "?" in (i.text or "") for i in later):
        return None
    name: str = request.name
    return name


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
        "actions": _CANCEL,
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


async def typed_secret_taken_back(db: DatabaseConnection, chat_id: uuid.UUID, name: str) -> None:
    """
    The person says the message kept as the secret `name` was not it: its
    value is dropped, the newest request for it opens again, and the
    assistant is told to ask for what they meant. Nothing happens once an
    account signed in with it or it was removed.
    """
    state = next((s.state for s in await secrets.list_for_chat(db, chat_id) if s.name == name),
                 None)
    if state not in ("set", "refused"):
        return
    await secrets.forget(db, chat_id=chat_id, name=name)
    async with db.session() as session:
        request = await session.scalar(
            select(AssistantItem.id)
            .where(
                AssistantItem.chat_id == chat_id, AssistantItem.kind == _KIND,
                AssistantItem.payload["secret_name"].astext == name,
            )
            .order_by(AssistantItem.seq.desc())
            .limit(1)
        )
    writer = chat.writer()
    if request is not None:
        await writer.update_item(chat_id, request, {
            "state": "open",
            "actions": _CANCEL,
        })
    await writer.carry_on(
        chat_id,
        f"What the person typed into the message field and was kept as the secret “{name}” "
        "was not that secret, so it was dropped and its key field is open again. You never saw "
        "it: ask them in words what they meant to tell you.",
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
