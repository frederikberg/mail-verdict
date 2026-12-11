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
assistant/secrets.py. Nothing here returns one, and a request that fails
validation is answered without repeating what was sent
(api/quiet_validation.py).
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Path

from mail_verdict.api.assistant import owned_chat
from mail_verdict.api.assistant_schemas import ChatSecret, SecretSetRequest
from mail_verdict.api.quiet_validation import QuietValidationRoute
from mail_verdict.assistant import secrets
from mail_verdict.assistant.setup.requests import secret_saved
from mail_verdict.database.connection import get_db_connection
from mail_verdict.settings.credentials import EncryptionUnavailableError

router = APIRouter(prefix="/assistant", tags=["assistant"], route_class=QuietValidationRoute)

_SECRET_NAME = r"^[a-z0-9][a-z0-9_-]{0,63}$"


@router.get(
    "/chats/{chat_id}/secrets", response_model=list[ChatSecret],
    dependencies=[Depends(owned_chat)],
)
async def list_secrets(chat_id: uuid.UUID) -> list[ChatSecret]:
    """The chat's secrets: names and states."""
    return await secrets.list_for_chat(get_db_connection(), chat_id)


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
    db = get_db_connection()
    try:
        stored = await secrets.store(db, chat_id=chat_id, name=name, value=body.value)
    except EncryptionUnavailableError:
        raise HTTPException(
            status_code=503, detail="the server has no encryption key to store a secret with",
        ) from None
    await secret_saved(db, chat_id, name)
    return stored


@router.delete(
    "/chats/{chat_id}/secrets/{name}", status_code=204, dependencies=[Depends(owned_chat)],
)
async def delete_secret(chat_id: uuid.UUID, name: str = Path(pattern=_SECRET_NAME)) -> None:
    """Forget a secret's value. An account already using it keeps its own
    copy."""
    try:
        await secrets.forget(get_db_connection(), chat_id=chat_id, name=name)
    except secrets.SecretMissing:
        raise HTTPException(status_code=404, detail="no such secret") from None
