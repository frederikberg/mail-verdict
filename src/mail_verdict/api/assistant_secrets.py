"""
The secrets of a chat.

GET /api/assistant/chats/{chat_id}/secrets
    the chat's secrets: names and states
PUT /api/assistant/chats/{chat_id}/secrets/{name}
    set a secret's value
DELETE /api/assistant/chats/{chat_id}/secrets/{name}
    remove one

`PUT` is one of the two requests that carry a secret's value (the other
is `secrets` of `POST /assistant/chats`); it goes straight to
assistant/secrets.py. Nothing here returns one.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Path

from mail_verdict.api.assistant import _not_implemented, owned_chat
from mail_verdict.api.assistant_schemas import ChatSecret, SecretSetRequest

router = APIRouter(prefix="/assistant", tags=["assistant"])

_SECRET_NAME = r"^[a-z0-9][a-z0-9_-]{0,63}$"


@router.get(
    "/chats/{chat_id}/secrets", response_model=list[ChatSecret],
    dependencies=[Depends(owned_chat)],
)
async def list_secrets(chat_id: uuid.UUID) -> list[ChatSecret]:
    """The chat's secrets: names and states."""
    _not_implemented()


@router.put(
    "/chats/{chat_id}/secrets/{name}", response_model=ChatSecret,
    dependencies=[Depends(owned_chat)],
    responses={503: {"description": "the server has no encryption key to store a secret with"}},
)
async def set_secret(
    chat_id: uuid.UUID, body: SecretSetRequest,
    name: str = Path(pattern=_SECRET_NAME),
) -> ChatSecret:
    """Store a secret's value, replacing an earlier one of that name. A
    secret request waiting for this name turns `filled` and the assistant
    carries on."""
    _not_implemented()


@router.delete(
    "/chats/{chat_id}/secrets/{name}", status_code=204, dependencies=[Depends(owned_chat)],
)
async def delete_secret(chat_id: uuid.UUID, name: str = Path(pattern=_SECRET_NAME)) -> None:
    """Forget a secret's value. An account already using it keeps its own
    copy."""
    _not_implemented()
