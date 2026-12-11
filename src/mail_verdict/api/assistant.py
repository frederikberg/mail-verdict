"""
The assistant's routes.

GET /api/assistant
    whether it can answer, the caller's allowance
GET /api/assistant/chats
    the caller's chats, newest activity first
POST /api/assistant/chats
    open a chat, optionally with a first message
GET /api/assistant/chats/{chat_id}
    one chat with its secrets' names
PATCH /api/assistant/chats/{chat_id}
    rename
DELETE /api/assistant/chats/{chat_id}
    delete, with everything in it
GET /api/assistant/chats/{chat_id}/items
    the transcript, or what changed since a version
POST /api/assistant/chats/{chat_id}/messages
    say something; the assistant starts working
POST /api/assistant/chats/{chat_id}/stop
    end the run in progress
POST /api/assistant/chats/{chat_id}/compact
    summarise earlier messages now
POST /api/assistant/chats/{chat_id}/items/{item_id}/answer
    press a button of a waiting item
POST /api/assistant/chats/{chat_id}/items/{item_id}/undo
    take back rows of a receipt
GET /api/assistant/chats/{chat_id}/items/{item_id}/details
    the calls behind an item
POST /api/assistant/chats/{chat_id}/attachments
    upload a file for a message
GET /api/assistant/chats/{chat_id}/attachments/{attachment_id}
    download it
GET /api/assistant/chats/{chat_id}/secrets
    the chat's secrets: names and states
PUT /api/assistant/chats/{chat_id}/secrets/{name}
    set a secret's value
DELETE /api/assistant/chats/{chat_id}/secrets/{name}
    remove one
GET /api/assistant/notes
    what the assistant keeps in mind about the caller
PUT /api/assistant/notes
    replace it
GET /api/admin/assistant/users
    every user's allowance and use (admin)
PATCH /api/admin/assistant/users/{user_id}
    switch it on or off, set an allowance (admin)

A chat belongs to one user. Every route naming a chat states that as a
route dependency (`owned_chat`): a chat of someone else's answers 404, the
same as one that does not exist, so its id says nothing.

Nothing here runs the model. Saying something stores the message and
queues a run, which the server works on whether or not a client stays
connected; what the run produces arrives as items, over the event stream
(`assistant.item`) and from the items route.

The only two requests that ever carry a secret's value are `POST
/assistant/chats` (`secrets`) and `PUT .../secrets/{name}`. No response,
item or event carries one.
"""

from __future__ import annotations

import uuid
from typing import NoReturn

from fastapi import APIRouter, Depends, File, HTTPException, Path, Query, Response, UploadFile
from sqlalchemy import select

from mail_verdict.api.assistant_schemas import (
    AdminAssistantUser,
    AdminAssistantUserUpdate,
    AssistantNotes,
    AssistantNotesUpdate,
    AssistantState,
    AttachmentInfo,
    ChatCreateRequest,
    ChatDetail,
    ChatItem,
    ChatList,
    ChatSecret,
    ChatSummary,
    ChatUpdateRequest,
    ItemAnswerRequest,
    ItemDetails,
    ItemsPage,
    ItemUndoRequest,
    MessageAccepted,
    MessageCreateRequest,
    SecretSetRequest,
)
from mail_verdict.api.deps import current_scope, require_admin
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import AssistantChat

router = APIRouter(prefix="/assistant", tags=["assistant"])
admin_router = APIRouter(
    prefix="/admin/assistant", tags=["assistant"], dependencies=[Depends(require_admin)],
)

_SECRET_NAME = r"^[a-z0-9][a-z0-9_-]{0,63}$"


async def owned_chat(chat_id: uuid.UUID, scope: Scope = Depends(current_scope)) -> uuid.UUID:
    """Dependency: 404 for a chat that is not the caller's own, whether it
    is someone else's or does not exist."""
    user_id = scope.require_user()
    async with get_db_connection().session() as session:
        owner = await session.scalar(
            select(AssistantChat.user_id).where(AssistantChat.id == chat_id)
        )
    if owner != user_id:
        raise HTTPException(status_code=404, detail="no such chat")
    return chat_id


def _not_implemented() -> NoReturn:
    """Answer 501: the route is declared and its access check runs, its
    work is not written."""
    raise HTTPException(status_code=501, detail="not_implemented")


@router.get("", response_model=AssistantState)
async def get_state(scope: Scope = Depends(current_scope)) -> AssistantState:
    """Whether the assistant can answer the caller, and how much of this
    month's allowance they have used."""
    scope.require_user()
    _not_implemented()


@router.get("/chats", response_model=ChatList)
async def list_chats(
    q: str | None = Query(default=None, max_length=200),
    cursor: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=50, ge=1, le=200),
    scope: Scope = Depends(current_scope),
) -> ChatList:
    """The caller's chats, newest activity first. `q` keeps those whose
    title contains it."""
    scope.require_user()
    _not_implemented()


@router.post(
    "/chats", response_model=ChatDetail, status_code=201,
    responses={
        403: {"description": "`assistant_disabled`: switched off for this user; or the "
                             "starter names a mail or account that is not the caller's"},
        429: {"description": "`allowance_exhausted`: this month's allowance is used up "
                             "(never for a setup chat)"},
        503: {"description": "`assistant_unavailable`: no usable model provider"},
    },
)
async def create_chat(
    body: ChatCreateRequest, scope: Scope = Depends(current_scope),
) -> ChatDetail:
    """Open a chat from a starter. With `text`, the message is stored and
    the assistant starts on it; the refusals above apply only then."""
    scope.require_user()
    _not_implemented()


@router.get("/chats/{chat_id}", response_model=ChatDetail, dependencies=[Depends(owned_chat)])
async def get_chat(chat_id: uuid.UUID) -> ChatDetail:
    """One chat, with the names and states of its secrets."""
    _not_implemented()


@router.patch("/chats/{chat_id}", response_model=ChatSummary, dependencies=[Depends(owned_chat)])
async def update_chat(chat_id: uuid.UUID, body: ChatUpdateRequest) -> ChatSummary:
    """Rename a chat. The title then stays as given."""
    _not_implemented()


@router.delete("/chats/{chat_id}", status_code=204, dependencies=[Depends(owned_chat)])
async def delete_chat(chat_id: uuid.UUID) -> None:
    """Delete a chat with its items, secrets and attachments, ending a run
    in progress. What the assistant changed stays changed."""
    _not_implemented()


@router.get(
    "/chats/{chat_id}/items", response_model=ItemsPage, dependencies=[Depends(owned_chat)],
)
async def list_items(
    chat_id: uuid.UUID,
    since_version: int | None = Query(default=None, ge=0),
    before_seq: int | None = Query(default=None, ge=1),
    limit: int = Query(default=100, ge=1, le=500),
) -> ItemsPage:
    """The chat's items in transcript order.

    With neither parameter: the newest `limit` items. `before_seq` pages
    back from there. `since_version` returns instead every item added or
    changed after that version, which is how a client catches up after a
    reconnect or a `resync` event."""
    _not_implemented()


@router.post(
    "/chats/{chat_id}/messages", response_model=MessageAccepted, status_code=202,
    dependencies=[Depends(owned_chat)],
    responses={
        403: {"description": "`assistant_disabled`: switched off for this user"},
        409: {"description": "`run_active`: the assistant is still working; stop it first"},
        429: {"description": "`allowance_exhausted`: this month's allowance is used up"},
        503: {"description": "`assistant_unavailable`: no usable model provider"},
    },
)
async def post_message(chat_id: uuid.UUID, body: MessageCreateRequest) -> MessageAccepted:
    """Say something in a chat. The message is stored and a run queued; the
    answer arrives as items. A waiting confirmation, send preview or rule
    proposal in the chat is declined first. A refused message is not
    stored."""
    _not_implemented()


@router.post(
    "/chats/{chat_id}/stop", response_model=ChatSummary, status_code=202,
    dependencies=[Depends(owned_chat)],
)
async def stop_run(chat_id: uuid.UUID) -> ChatSummary:
    """End the run in progress. Changes already made stay, listed as
    receipts; a waiting item is declined. Without a run, nothing happens."""
    _not_implemented()


@router.post(
    "/chats/{chat_id}/compact", response_model=ChatSummary, status_code=202,
    dependencies=[Depends(owned_chat)],
    responses={409: {"description": "`run_active`: the assistant is still working"}},
)
async def compact_chat(chat_id: uuid.UUID) -> ChatSummary:
    """Summarise the chat's earlier messages for the assistant now. The
    transcript keeps every item and gains a summary divider."""
    _not_implemented()


@router.post(
    "/chats/{chat_id}/items/{item_id}/answer", response_model=ChatItem,
    dependencies=[Depends(owned_chat)],
    responses={
        409: {"description": "`already_answered`: the item is no longer open; the "
                             "response's `item` is the item as it is now"},
        422: {"description": "`decision` is not one of the item's actions"},
    },
)
async def answer_item(
    chat_id: uuid.UUID, item_id: uuid.UUID, body: ItemAnswerRequest,
    scope: Scope = Depends(current_scope),
) -> ChatItem:
    """Press a button of a waiting item. The first answer wins, from
    whichever device; the run carries on with it. Each thing an approval
    covers is checked against how it is now, and one changed meanwhile is
    left alone and reported in its row."""
    _not_implemented()


@router.post(
    "/chats/{chat_id}/items/{item_id}/undo", response_model=ChatItem,
    dependencies=[Depends(owned_chat)],
)
async def undo_receipt(
    chat_id: uuid.UUID, item_id: uuid.UUID, body: ItemUndoRequest,
    scope: Scope = Depends(current_scope),
) -> ChatItem:
    """Take back rows of a receipt: a move, a flag, a tag, something the
    assistant created, a change to the rules. A row whose thing has
    changed since stays as it is, and keeps `can_undo` false."""
    _not_implemented()


@router.get(
    "/chats/{chat_id}/items/{item_id}/details", response_model=ItemDetails,
    dependencies=[Depends(owned_chat)],
)
async def get_item_details(chat_id: uuid.UUID, item_id: uuid.UUID) -> ItemDetails:
    """The calls behind an item, the model and its token counts."""
    _not_implemented()


@router.post(
    "/chats/{chat_id}/attachments", response_model=AttachmentInfo, status_code=201,
    dependencies=[Depends(owned_chat)],
    responses={
        413: {"description": "larger than `max_attachment_bytes`"},
        415: {"description": "not one of `attachment_content_types`"},
    },
)
async def upload_attachment(chat_id: uuid.UUID, file: UploadFile = File(...)) -> AttachmentInfo:
    """Upload an image or a PDF to name in a later message's
    `attachment_ids`."""
    _not_implemented()


@router.get(
    "/chats/{chat_id}/attachments/{attachment_id}", dependencies=[Depends(owned_chat)],
    response_class=Response,
)
async def download_attachment(chat_id: uuid.UUID, attachment_id: uuid.UUID) -> Response:
    """The bytes of a chat attachment."""
    _not_implemented()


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


@router.get("/notes", response_model=AssistantNotes)
async def get_notes(scope: Scope = Depends(current_scope)) -> AssistantNotes:
    """What the assistant keeps in mind about the caller."""
    scope.require_user()
    _not_implemented()


@router.put("/notes", response_model=AssistantNotes)
async def put_notes(
    body: AssistantNotesUpdate, scope: Scope = Depends(current_scope),
) -> AssistantNotes:
    """Replace the caller's notes."""
    scope.require_user()
    _not_implemented()


@admin_router.get("/users", response_model=list[AdminAssistantUser])
async def list_assistant_users() -> list[AdminAssistantUser]:
    """Every user's allowance and what their chats used this month and
    last. Amounts only."""
    _not_implemented()


@admin_router.patch("/users/{user_id}", response_model=AdminAssistantUser)
async def update_assistant_user(
    user_id: uuid.UUID, body: AdminAssistantUserUpdate,
) -> AdminAssistantUser:
    """Switch the assistant on or off for a user, or set their monthly
    allowance."""
    _not_implemented()
