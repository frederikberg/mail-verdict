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
GET /api/assistant/notes
    what the assistant keeps in mind about the caller
PUT /api/assistant/notes
    replace it
PUT /api/me/assistant-key
    store the caller's own Anthropic key
DELETE /api/me/assistant-key
    remove it
GET /api/admin/assistant/users
    every user's allowance and use (admin)
PATCH /api/admin/assistant/users/{user_id}
    switch it on or off, set an allowance (admin)

A chat belongs to one user. Every route naming a chat states that as a
route dependency (`owned_chat`): a chat of someone else's answers 404, the
same as one that does not exist, so its id says nothing.

Nothing here runs the model. Saying something stores the message and
queues a run (assistant/runner.py), which the server works on whether or
not a client stays connected; what the run produces arrives as items, over
the event stream (`assistant.item`) and from the items route.

The only requests that ever carry a secret's value are `POST
/assistant/chats` (`secrets`), `PUT .../secrets/{name}`
(api/assistant_secrets.py) and `PUT /me/assistant-key` (the person's own
Anthropic key). No response, item or event carries one, and a request
failing validation is answered without the values it sent
(api/quiet_validation.py).
"""

from __future__ import annotations

import dataclasses
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy import and_, delete, func, or_, select

from mail_verdict.alerts.assistant_waiting import resolve_waiting
from mail_verdict.api.assistant_schemas import (
    AdminAssistantUser,
    AdminAssistantUserUpdate,
    AssistantAllowance,
    AssistantKeyStatus,
    AssistantKeyUpdate,
    AssistantNotes,
    AssistantNotesUpdate,
    AssistantSetupUnavailable,
    AssistantState,
    AttachmentInfo,
    ChatCreateRequest,
    ChatDetail,
    ChatItem,
    ChatList,
    ChatStarter,
    ChatSummary,
    ChatUpdateRequest,
    Chip,
    ItemAction,
    ItemAnswerRequest,
    ItemDetails,
    ItemsPage,
    ItemUndoRequest,
    MessageAccepted,
    MessageCreateRequest,
    ToolCallDetail,
)
from mail_verdict.api.deps import current_scope, require_admin
from mail_verdict.api.quiet_validation import QuietValidationRoute
from mail_verdict.assistant import chips as chip_builder
from mail_verdict.assistant import own_key
from mail_verdict.assistant import runner as runs
from mail_verdict.assistant.announce import announce_chat_deleted, announce_notes
from mail_verdict.assistant.loop import (
    SETUP_STARTERS,
    queue_note_run,
    setup_exempt,
    setup_runs_left,
)
from mail_verdict.assistant.model import AssistantUnavailable, build_model, searches_web
from mail_verdict.assistant.store import chat_summary, chat_write, item_out, waiting_item_id
from mail_verdict.assistant.tools.base import ToolContext
from mail_verdict.assistant.tools.notes import locked_notes
from mail_verdict.auth.principal import current_principal
from mail_verdict.auth.scope import Scope
from mail_verdict.config.loader import get_config
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import (
    AssistantAttachment,
    AssistantChat,
    AssistantItem,
    AssistantRun,
    AssistantSecret,
    GlacierMessage,
    Message,
    SignIn,
    User,
)
from mail_verdict.database.models import AssistantNotes as NotesRow
from mail_verdict.settings.credentials import EncryptionUnavailableError
from mail_verdict.settings.service import get_settings_service
from mail_verdict.usage.allowance import (
    allowance_for,
    effective_allowance,
    month_bounds,
    used_tokens,
)
from mail_verdict.usage.cost import cost_eur
from mail_verdict.usage.recorder import ASSISTANT_CHAT_PURPOSE, ASSISTANT_OWN_KEY_PURPOSE

router = APIRouter(prefix="/assistant", tags=["assistant"], route_class=QuietValidationRoute)
admin_router = APIRouter(
    prefix="/admin/assistant", tags=["assistant"], dependencies=[Depends(require_admin)],
)
# The person's own key lives with the person (/api/me), not with a chat.
key_router = APIRouter(prefix="/me", tags=["assistant"], route_class=QuietValidationRoute)

# The kinds of item whose stored calls are ToolCallDetail rows.
_DETAIL_KINDS = frozenset({"activity", "receipt"})

# What the model reads when a setup chat is opened without a message: the
# chat's opening carries what it was opened for.
SETUP_BEGINS = "The person opened this chat and waits for you to begin."
# What a message reads as when it was a password typed into the message field.
KEPT_AS_SECRET = "(a password, kept in the key field as “{name}”)"
# The name of the company each provider sends the person's words to; a
# `custom` server is named by its host.
_PROVIDER_NAMES = {"anthropic": "Anthropic", "openai": "OpenAI"}


def _provider_name(settings: dict[str, Any]) -> str | None:
    """Who the person's words and mail are sent to, for the notice before
    the first chat; None for the keyless stand-in."""
    provider = str(settings["provider"]).lower()
    if provider == "custom":
        return urlsplit(str(settings.get("base_url") or "")).hostname or None
    return _PROVIDER_NAMES.get(provider)


def _provider_notice_pending(settings: dict[str, Any], provider: str | None) -> bool:
    """Whether the person has yet to read where their words and mail go:
    there is a provider, and the one they acknowledged is another. An
    acknowledgement from before the provider was recorded (a bare true)
    stands for Anthropic."""
    if provider is None:
        return False
    acknowledged = str(settings["provider_notice_acknowledged_provider"])
    if not acknowledged and settings["provider_notice_acknowledged"]:
        acknowledged = _PROVIDER_NAMES["anthropic"]
    return acknowledged != provider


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


def _settings(user_id: uuid.UUID) -> dict[str, Any]:
    return get_settings_service().get_for_user("assistant", user_id)


async def _enabled_for(user_id: uuid.UUID) -> bool:
    """Whether the assistant is switched on for this user."""
    async with get_db_connection().session() as session:
        return bool(
            await session.scalar(select(User.assistant_enabled).where(User.id == user_id))
        )


async def _unavailable_reason(user_id: uuid.UUID) -> str | None:
    """Why the assistant cannot answer this user, or None."""
    if not await _enabled_for(user_id):
        return "disabled_for_user"
    try:
        await build_model(_settings(user_id), user_id)
    except AssistantUnavailable as exc:
        return exc.reason
    return None


async def _may_take_message(
    user_id: uuid.UUID, starter_kind: str, chat_id: uuid.UUID | None = None,
) -> None:
    """Refuse work the assistant would not do: switched off for the user
    (403), no model (503), the month's allowance used up (429; not for a
    setup chat still setting up, loop.setup_exempt). `chat_id` is the chat
    the work is for; None for a chat not created yet."""
    reason = await _unavailable_reason(user_id)
    if reason == "disabled_for_user":
        raise HTTPException(status_code=403, detail="assistant_disabled")
    if reason is not None:
        raise HTTPException(status_code=503, detail="assistant_unavailable")
    async with get_db_connection().session() as session:
        if chat_id is None:
            exempt = starter_kind in SETUP_STARTERS and await setup_runs_left(session, user_id)
        else:
            chat = await session.get(AssistantChat, chat_id)
            exempt = chat is not None and await setup_exempt(session, chat)
    if not exempt:
        allowance = await allowance_for(get_db_connection(), user_id)
        if allowance.exhausted:
            raise HTTPException(status_code=429, detail="allowance_exhausted")


async def _warn_allowance_low(chat_id: uuid.UUID, user_id: uuid.UUID, starter_kind: str) -> None:
    """Once a month per chat, a quiet line when four fifths of the
    allowance are used."""
    if starter_kind in SETUP_STARTERS:
        return
    db = get_db_connection()
    allowance = await allowance_for(db, user_id)
    if not allowance.limited or allowance.used_fraction < 0.8 or allowance.exhausted:
        return
    start, _ = month_bounds(datetime.now(UTC))
    async with chat_write(db, chat_id) as write:
        warned = await write.session.scalar(
            select(AssistantItem.id).where(
                AssistantItem.chat_id == chat_id, AssistantItem.kind == "notice",
                AssistantItem.payload["code"].astext == "allowance_low",
                AssistantItem.created_at >= start,
            ).limit(1)
        )
        if warned is None:
            write.add_item("notice", {
                "level": "info", "code": "allowance_low",
                "text": "Most of this month's allowance for the assistant is used.",
            })


async def _origin(scope: Scope, starter: dict[str, Any]) -> Chip | None:
    """The chip of what a chat was opened on."""
    async with get_db_connection().session() as session:
        if starter.get("message_id"):
            return await chip_builder.mail_chip(session, scope, uuid.UUID(starter["message_id"]))
        if starter.get("account_id"):
            return await chip_builder.account_chip(
                session, scope, uuid.UUID(starter["account_id"]),
            )
    return None


async def _secrets_of(chat_id: uuid.UUID) -> list[Any]:
    async with get_db_connection().session() as session:
        has_any = await session.scalar(
            select(AssistantSecret.id).where(AssistantSecret.chat_id == chat_id).limit(1)
        )
    if has_any is None:
        return []
    from mail_verdict.assistant import secrets

    return await secrets.list_for_chat(get_db_connection(), chat_id)


async def _detail(chat_id: uuid.UUID, scope: Scope) -> ChatDetail:
    async with get_db_connection().session() as session:
        chat = await session.get(AssistantChat, chat_id)
        if chat is None:
            raise HTTPException(status_code=404, detail="no such chat")
        summary = chat_summary(chat, await waiting_item_id(session, chat_id))
    return ChatDetail(
        **summary.model_dump(),
        starter=ChatStarter.model_validate(chat.starter or {}),
        origin=await _origin(scope, chat.starter or {}),
        secrets=await _secrets_of(chat_id),
        context_tokens=chat.context_tokens,
        compact_at_tokens=int(_settings(chat.user_id)["compact_at_tokens"]),
    )


async def _check_starter(scope: Scope, starter: ChatStarter) -> None:
    """403 for a starter naming a mail (live or in the glacier) or an
    account that is not the caller's."""
    if starter.message_id is not None:
        async with get_db_connection().session() as session:
            account_id = await session.scalar(
                select(Message.account_id).where(Message.id == starter.message_id)
            )
            if account_id is None:
                account_id = await session.scalar(
                    select(GlacierMessage.account_id).where(
                        GlacierMessage.id == starter.message_id,
                        GlacierMessage.visible_at.is_not(None),
                    )
                )
        scope.require_account(account_id)
    if starter.account_id is not None:
        scope.require_account(starter.account_id)
    if starter.dav_account_id is not None:
        scope.require_dav_account(starter.dav_account_id)


def _setup_unavailable(scope: Scope) -> AssistantSetupUnavailable | None:
    """Why accounts cannot be added through the assistant, or None. A setup
    chat keeps the passwords it is given only encrypted, so it needs the
    server's encryption key."""
    if get_config().security.encryption_key:
        return None
    text = (
        "Adding accounts through the assistant needs an encryption key on the server: set "
        "ENCRYPTION_KEY (security.encryption_key) and restart."
        if scope.is_admin
        else "Adding accounts through the assistant is not set up on this server. Your "
        "administrator has been told."
    )
    return AssistantSetupUnavailable(reason="no_encryption_key", text=text)


@router.get("", response_model=AssistantState)
async def get_state(scope: Scope = Depends(current_scope)) -> AssistantState:
    """Whether the assistant can answer the caller, and how much of this
    month's allowance they have used."""
    user_id = scope.require_user()
    settings = _settings(user_id)
    reason = await _unavailable_reason(user_id)
    allowance = await allowance_for(get_db_connection(), user_id)
    async with get_db_connection().session() as session:
        waiting = int(await session.scalar(
            select(func.count()).select_from(AssistantChat).where(
                AssistantChat.user_id == user_id, AssistantChat.status == "waiting",
            )
        ) or 0)
    config = get_config().assistant
    provider = _provider_name(settings)
    return AssistantState(
        available=reason is None,
        unavailable_reason=reason,  # type: ignore[arg-type]
        setup_unavailable=_setup_unavailable(scope),
        provider=provider,
        provider_notice_pending=_provider_notice_pending(settings, provider),
        web_lookup=searches_web(settings),
        allowance=AssistantAllowance(
            limited=allowance.limited, used_fraction=allowance.used_fraction,
            exhausted=allowance.exhausted, resets_at=allowance.resets_at,
            used_eur=allowance.used_eur,
        ),
        own_key=await _key_status(user_id),
        waiting_chats=waiting,
        max_attachment_bytes=config.max_attachment_bytes,
        attachment_content_types=list(config.attachment_content_types),
    )


def _cursor(chat: AssistantChat) -> str:
    return f"{chat.updated_at.isoformat()}|{chat.id}"


@router.get("/chats", response_model=ChatList)
async def list_chats(
    q: str | None = Query(default=None, max_length=200),
    cursor: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=50, ge=1, le=200),
    scope: Scope = Depends(current_scope),
) -> ChatList:
    """The caller's chats, newest activity first. `q` keeps those whose
    title contains it."""
    user_id = scope.require_user()
    query = select(AssistantChat).where(AssistantChat.user_id == user_id)
    if q:
        query = query.where(AssistantChat.title.ilike(f"%{q}%"))
    if cursor:
        try:
            at_text, id_text = cursor.split("|", 1)
            at, last_id = datetime.fromisoformat(at_text), uuid.UUID(id_text)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="bad cursor") from exc
        query = query.where(or_(
            AssistantChat.updated_at < at,
            and_(AssistantChat.updated_at == at, AssistantChat.id < last_id),
        ))
    query = query.order_by(AssistantChat.updated_at.desc(), AssistantChat.id.desc()).limit(
        limit + 1,
    )
    async with get_db_connection().session() as session:
        chats = list((await session.scalars(query)).all())
        page = chats[:limit]
        summaries = [
            chat_summary(c, await waiting_item_id(session, c.id) if c.status == "waiting" else None)
            for c in page
        ]
    return ChatList(
        chats=summaries, next_cursor=_cursor(page[-1]) if len(chats) > limit else None,
    )


@router.post(
    "/chats", response_model=ChatDetail, status_code=201,
    responses={
        403: {"description": "`assistant_disabled`: switched off for this user; or the "
                             "starter names a mail or account that is not the caller's"},
        429: {"description": "`allowance_exhausted`: this month's allowance is used up "
                             "(for a setup chat only once the caller's free setup runs "
                             "of the day are used)"},
        503: {"description": "`assistant_unavailable`: no usable model provider; "
                             "`no_encryption_key`: a setup chat on a server without an "
                             "encryption key (`setup_unavailable` in the state)"},
    },
)
async def create_chat(
    body: ChatCreateRequest, scope: Scope = Depends(current_scope),
) -> ChatDetail:
    """Open a chat from a starter. With `text`, the message is stored and
    the assistant starts on it; a setup chat starts without one, the
    assistant speaking first. The refusals above apply only when the
    assistant starts, except a setup chat's `no_encryption_key`."""
    user_id = scope.require_user()
    await _check_starter(scope, body.starter)
    if body.starter.kind in SETUP_STARTERS and _setup_unavailable(scope) is not None:
        raise HTTPException(status_code=503, detail="no_encryption_key")
    db = get_db_connection()
    if body.text is not None and body.client_id is not None:
        async with db.session() as session:
            earlier = await session.scalar(
                select(AssistantItem.chat_id)
                .join(AssistantChat, AssistantChat.id == AssistantItem.chat_id)
                .where(AssistantChat.user_id == user_id,
                       AssistantItem.client_id == body.client_id)
                .limit(1)
            )
        if earlier is not None:
            return await _detail(earlier, scope)
    starts_alone = body.text is None and body.starter.kind in SETUP_STARTERS
    if body.text is not None or starts_alone:
        await _may_take_message(user_id, body.starter.kind)
    starter = body.starter.model_dump(mode="json", exclude_none=True)
    async with db.session() as session:
        chat = AssistantChat(
            id=uuid.uuid4(), user_id=user_id, starter_kind=body.starter.kind, starter=starter,
        )
        session.add(chat)
    if body.secrets:
        from mail_verdict.assistant import secrets
        from mail_verdict.settings.credentials import EncryptionUnavailableError

        try:
            for secret in body.secrets:
                await secrets.store(db, chat_id=chat.id, name=secret.name, value=secret.value)
        except EncryptionUnavailableError as exc:
            async with db.session() as session:
                await session.execute(delete(AssistantChat).where(AssistantChat.id == chat.id))
            raise HTTPException(status_code=503, detail="no_encryption_key") from exc
    origin = await _origin(scope, starter)
    if body.text is not None:
        await runs.queue_message(
            db, chat.id, text_=body.text, attachments=[], timezone=body.timezone,
            client_id=body.client_id,
            chips=[origin.model_dump(mode="json")] if origin is not None else [],
        )
    else:
        queued = False
        async with chat_write(db, chat.id) as write:
            if starts_alone:
                write.chat.title = _setup_title(body.starter)
                queued = await queue_note_run(db, write, SETUP_BEGINS)
            write.touch()
        if starts_alone and queued:
            runs.wake()
    return await _detail(chat.id, scope)


def _setup_title(starter: ChatStarter) -> str:
    """A setup chat's title until the assistant names it."""
    if starter.kind == "setup_mail" and starter.email:
        return f"Add {starter.email}"[:60]
    if starter.kind == "setup_dav":
        return "Add calendars and contacts"
    return "Fix an account"


@router.get("/chats/{chat_id}", response_model=ChatDetail, dependencies=[Depends(owned_chat)])
async def get_chat(chat_id: uuid.UUID, scope: Scope = Depends(current_scope)) -> ChatDetail:
    """One chat, with the names and states of its secrets."""
    return await _detail(chat_id, scope)


@router.patch("/chats/{chat_id}", response_model=ChatSummary, dependencies=[Depends(owned_chat)])
async def update_chat(chat_id: uuid.UUID, body: ChatUpdateRequest) -> ChatSummary:
    """Rename a chat. The title then stays as given."""
    async with chat_write(get_db_connection(), chat_id) as write:
        write.chat.title = body.title
        write.chat.title_source = "user"
        write.touch()
        await write.session.flush()
        return chat_summary(write.chat, await waiting_item_id(write.session, chat_id))


@router.delete("/chats/{chat_id}", status_code=204, dependencies=[Depends(owned_chat)])
async def delete_chat(chat_id: uuid.UUID) -> None:
    """Delete a chat with its items, secrets and attachments, ending a run
    in progress. What the assistant changed stays changed."""
    async with get_db_connection().session() as session:
        chat = await session.scalar(
            select(AssistantChat).where(AssistantChat.id == chat_id).with_for_update()
        )
        if chat is None:
            raise HTTPException(status_code=404, detail="no such chat")
        user_id = chat.user_id
        running = (await session.scalars(
            select(AssistantRun.id).where(
                AssistantRun.chat_id == chat_id, AssistantRun.status == "running",
            )
        )).all()
        await session.delete(chat)
    runner = runs.get_runner()
    for run_id in running:
        if runner is not None:
            runner.request_stop(run_id)
    await resolve_waiting(get_db_connection(), chat_id)
    await announce_chat_deleted(user_id, chat_id)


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
    async with get_db_connection().session() as session:
        # The version first: an item written after this read carries a
        # higher one and is fetched again by the next catch-up, never missed.
        version = int(await session.scalar(
            select(AssistantChat.version).where(AssistantChat.id == chat_id)
        ) or 0)
        query = select(AssistantItem).where(AssistantItem.chat_id == chat_id)
        if since_version is not None:
            rows = list((await session.scalars(
                query.where(AssistantItem.version > since_version).order_by(AssistantItem.seq)
            )).all())
            return ItemsPage(items=[item_out(r) for r in rows], version=version)
        if before_seq is not None:
            query = query.where(AssistantItem.seq < before_seq)
        rows = list((await session.scalars(
            query.order_by(AssistantItem.seq.desc()).limit(limit + 1)
        )).all())
    return ItemsPage(
        items=[item_out(r) for r in reversed(rows[:limit])], version=version,
        has_more=len(rows) > limit,
    )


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
    db = get_db_connection()
    async with db.session() as session:
        chat = await session.get(AssistantChat, chat_id)
        assert chat is not None
        attachments = list((await session.scalars(
            select(AssistantAttachment).where(
                AssistantAttachment.chat_id == chat_id,
                AssistantAttachment.id.in_(body.attachment_ids),
            )
        )).all()) if body.attachment_ids else []
    if len(attachments) != len(set(body.attachment_ids)):
        raise HTTPException(status_code=422, detail="unknown attachment")
    if chat.starter_kind in SETUP_STARTERS and not attachments:
        kept = await _keep_typed_secret(chat_id, body)
        if kept is not None:
            return kept
    await _may_take_message(chat.user_id, chat.starter_kind, chat_id)
    try:
        summary, item = await runs.queue_message(
            db, chat_id, text_=body.text, attachments=attachments, timezone=body.timezone,
            client_id=body.client_id,
        )
    except runs.RunActive as exc:
        raise HTTPException(status_code=409, detail="run_active") from exc
    await _warn_allowance_low(chat_id, chat.user_id, chat.starter_kind)
    return MessageAccepted(chat=summary, item=item)  # type: ignore[arg-type]


async def _keep_typed_secret(
    chat_id: uuid.UUID, body: MessageCreateRequest,
) -> MessageAccepted | None:
    """
    A message that is the value an open key field asks for, typed into the
    message field instead: kept as that secret, never stored as words or
    sent to the model, and said so in a `secret_in_message` notice that
    offers to take it back. The request then turns `filled` and the
    assistant carries on, as after Save.

    Returns:
        What the message route answers, or None for an ordinary message
    """
    from pydantic import SecretStr

    from mail_verdict.assistant import secrets
    from mail_verdict.assistant.setup.requests import (
        NOT_THE_PASSWORD,
        awaited_secret_name,
        looks_like_secret,
        secret_saved,
    )
    from mail_verdict.settings.credentials import EncryptionUnavailableError

    db = get_db_connection()
    name = await awaited_secret_name(db, chat_id)
    if name is None or not looks_like_secret(body.text):
        return None
    if body.client_id is not None:
        async with chat_write(db, chat_id) as write:
            earlier = await write.session.scalar(
                select(AssistantItem).where(
                    AssistantItem.chat_id == chat_id, AssistantItem.client_id == body.client_id,
                )
            )
            if earlier is not None:  # a retry of a message already taken
                return MessageAccepted(
                    chat=chat_summary(write.chat, await waiting_item_id(write.session, chat_id)),
                    item=item_out(earlier),  # type: ignore[arg-type]
                )
    try:
        await secrets.store(db, chat_id=chat_id, name=name, value=SecretStr(body.text.strip()))
    except EncryptionUnavailableError as exc:
        raise HTTPException(status_code=503, detail="no_encryption_key") from exc
    async with chat_write(db, chat_id) as write:
        item = write.add_item(
            "user_message", {"text": KEPT_AS_SECRET.format(name=name)},
            client_id=body.client_id,
        )
        write.add_item("notice", {
            "level": "warning", "code": "secret_in_message",
            "text": "That looked like the password, so it went into the key field instead of "
                    "the chat. The assistant never saw it. If it was not the password, say so "
                    "and type it again.",
            "actions": [ItemAction(id=NOT_THE_PASSWORD, label="That was not the password")
                        .model_dump()],
        }, internal={"secret_name": name})
        await write.session.flush()
        accepted = MessageAccepted(
            chat=chat_summary(write.chat, await waiting_item_id(write.session, chat_id)),
            item=item_out(item),  # type: ignore[arg-type]
        )
    await secret_saved(db, chat_id, name)
    return accepted


@router.post(
    "/chats/{chat_id}/stop", response_model=ChatSummary, status_code=202,
    dependencies=[Depends(owned_chat)],
)
async def stop_run(chat_id: uuid.UUID) -> ChatSummary:
    """End the run in progress. Changes already made stay, listed as
    receipts; a waiting item is declined. Without a run, nothing happens."""
    return await runs.stop_chat(get_db_connection(), chat_id)


@router.post(
    "/chats/{chat_id}/compact", response_model=ChatSummary, status_code=202,
    dependencies=[Depends(owned_chat)],
    responses={
        403: {"description": "`assistant_disabled`: switched off for this user"},
        409: {"description": "`run_active`: the assistant is still working"},
        429: {"description": "`allowance_exhausted`: this month's allowance is used up"},
        503: {"description": "`assistant_unavailable`: no usable model provider"},
    },
)
async def compact_chat(chat_id: uuid.UUID) -> ChatSummary:
    """Summarise the chat's earlier messages for the assistant now. The
    transcript keeps every item and gains a summary divider."""
    async with get_db_connection().session() as session:
        chat = await session.get(AssistantChat, chat_id)
        assert chat is not None
    await _may_take_message(chat.user_id, chat.starter_kind, chat_id)
    try:
        return await runs.queue_compaction(get_db_connection(), chat_id)
    except runs.RunActive as exc:
        raise HTTPException(status_code=409, detail="run_active") from exc


async def _device_label() -> str | None:
    """The label of the sign-in the request came from."""
    principal = current_principal()
    if principal is None or principal.sign_in_id is None:
        return None
    async with get_db_connection().session() as session:
        name: str | None = await session.scalar(
            select(SignIn.name).where(SignIn.id == principal.sign_in_id)
        )
    return name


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
) -> Any:
    """Press a button of a waiting item. The first answer wins, from
    whichever device; the run carries on with it. Each thing an approval
    covers is checked against how it is now, and one changed meanwhile is
    left alone and reported in its row."""
    try:
        return await runs.answer_item(
            get_db_connection(), chat_id, item_id, decision=body.decision,
            row_ids=body.row_ids, from_identity_id=body.from_identity_id,
            device=await _device_label(),
        )
    except runs.ItemNotFound as exc:
        raise HTTPException(status_code=404, detail="no such item") from exc
    except runs.InvalidDecision as exc:
        raise HTTPException(status_code=422, detail=f"invalid {exc}") from exc
    except runs.AlreadyAnswered as exc:
        return JSONResponse(status_code=409, content={
            "detail": "already_answered", "item": exc.item.model_dump(mode="json"),
        })


def _tools() -> dict[str, Any]:
    runner = runs.get_runner()
    if runner is not None:
        return runner.tools
    from mail_verdict.assistant.tools.registry import all_tools

    return all_tools()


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
    db = get_db_connection()
    wanted = {str(r) for r in body.row_ids} if body.row_ids is not None else None
    # Claimed under the chat's lock, so two requests never undo one row twice.
    async with chat_write(db, chat_id) as write:
        item = await write.item(item_id)
        if item is None or item.kind != "receipt":
            raise HTTPException(status_code=404, detail="no such receipt")
        undo = item.internal.get("undo", {})
        claimed = [
            r["id"] for r in item.payload["rows"]
            if r.get("can_undo") and r["id"] in undo and (wanted is None or r["id"] in wanted)
        ]
        if claimed:
            write.update_item(item, {"rows": [
                {**r, "can_undo": False} if r["id"] in claimed else r
                for r in item.payload["rows"]
            ]})
        user_id, run_id = write.chat.user_id, item.run_id
    owner = await Scope.for_user(db, user_id)
    context = ToolContext(
        db=db, scope=dataclasses.replace(owner, is_admin=False), owner_is_admin=owner.is_admin,
        chat_id=chat_id, run_id=run_id or uuid.uuid4(),
    )
    tools = _tools()
    undone = set()
    for row_id in claimed:
        entry = undo[row_id]
        spec = tools.get(entry["tool"])
        if spec is None or spec.undo is None:
            continue
        try:
            if await spec.undo(context, entry["data"]):
                undone.add(row_id)
        except Exception:  # an undo that fails leaves the row as it was
            continue
    for row_id in undone:
        pending_send_id = (undo[row_id]["data"] or {}).get("pending_send_id")
        if pending_send_id:
            await runs.mark_send_cancelled(db, uuid.UUID(pending_send_id))
    async with chat_write(db, chat_id) as write:
        item = await write.item(item_id)
        assert item is not None
        if undone:
            write.update_item(item, {"rows": [
                {**r, "status": "undone"} if r["id"] in undone else r
                for r in item.payload["rows"]
            ]})
        return item_out(item)


@router.get(
    "/chats/{chat_id}/items/{item_id}/details", response_model=ItemDetails,
    dependencies=[Depends(owned_chat)],
)
async def get_item_details(chat_id: uuid.UUID, item_id: uuid.UUID) -> ItemDetails:
    """The calls behind an item, the model and its token counts."""
    async with get_db_connection().session() as session:
        item = await session.scalar(
            select(AssistantItem).where(
                AssistantItem.id == item_id, AssistantItem.chat_id == chat_id,
            )
        )
    if item is None:
        raise HTTPException(status_code=404, detail="no such item")
    internal = item.internal
    # A card that waits for a yes keeps its calls as records for carrying
    # them out, not as details; only these kinds hold ToolCallDetail rows.
    calls = internal.get("calls", []) if item.kind in _DETAIL_KINDS else []
    return ItemDetails(
        item_id=item.id, model=internal.get("model"),
        input_tokens=internal.get("input_tokens"), output_tokens=internal.get("output_tokens"),
        calls=[ToolCallDetail.model_validate(c) for c in calls],
    )


@router.post(
    "/chats/{chat_id}/attachments", response_model=AttachmentInfo, status_code=201,
    dependencies=[Depends(owned_chat)],
    responses={
        403: {"description": "`assistant_disabled`: switched off for this user"},
        413: {"description": "larger than `max_attachment_bytes`, or the chat already holds "
                             "`assistant.max_attachments_per_chat` files"},
        415: {"description": "not one of `attachment_content_types`"},
    },
)
async def upload_attachment(
    chat_id: uuid.UUID, file: UploadFile = File(...), scope: Scope = Depends(current_scope),
) -> AttachmentInfo:
    """Upload an image or a PDF to name in a later message's
    `attachment_ids`."""
    from mail_verdict.api.outbox import _read_capped_attachment

    user_id = scope.require_user()
    if not await _enabled_for(user_id):
        raise HTTPException(status_code=403, detail="assistant_disabled")
    config = get_config().assistant
    content_type = (file.content_type or "").split(";")[0].strip().lower()
    if content_type not in config.attachment_content_types:
        raise HTTPException(status_code=415, detail="unsupported content type")
    data = await _read_capped_attachment(file, config.max_attachment_bytes)
    row = AssistantAttachment(
        id=uuid.uuid4(), chat_id=chat_id, filename=file.filename or "attachment",
        content_type=content_type, size_bytes=len(data), data=data,
    )
    async with get_db_connection().session() as session:
        # The chat's lock makes the count and the insert one step, so two
        # uploads at the limit cannot both pass.
        await session.execute(
            select(AssistantChat.id).where(AssistantChat.id == chat_id).with_for_update()
        )
        held = await session.scalar(
            select(func.count()).select_from(AssistantAttachment)
            .where(AssistantAttachment.chat_id == chat_id)
        )
        if int(held or 0) >= int(_settings(user_id)["max_attachments_per_chat"]):
            raise HTTPException(status_code=413, detail="too_many_attachments")
        session.add(row)
    return AttachmentInfo(
        id=row.id, filename=row.filename, content_type=row.content_type,
        size_bytes=row.size_bytes,
    )


@router.get(
    "/chats/{chat_id}/attachments/{attachment_id}", dependencies=[Depends(owned_chat)],
    response_class=Response,
)
async def download_attachment(chat_id: uuid.UUID, attachment_id: uuid.UUID) -> Response:
    """The bytes of a chat attachment."""
    from mail_verdict.core.content_disposition import content_disposition

    async with get_db_connection().session() as session:
        row = (await session.execute(
            select(AssistantAttachment.filename, AssistantAttachment.content_type,
                   AssistantAttachment.data)
            .where(AssistantAttachment.id == attachment_id,
                   AssistantAttachment.chat_id == chat_id)
        )).first()
    if row is None:
        raise HTTPException(status_code=404, detail="no such attachment")
    return Response(
        content=row.data, media_type=row.content_type,
        headers={"Content-Disposition": content_disposition(row.filename)},
    )


@router.get("/notes", response_model=AssistantNotes)
async def get_notes(scope: Scope = Depends(current_scope)) -> AssistantNotes:
    """What the assistant keeps in mind about the caller: what they wrote,
    and what the assistant wrote down itself."""
    user_id = scope.require_user()
    async with get_db_connection().session() as session:
        row = await session.get(NotesRow, user_id)
    if row is None:
        return AssistantNotes(body="", assistant_body="", updated_at=None)
    return AssistantNotes(
        body=row.body, assistant_body=row.assistant_body, updated_at=row.updated_at,
    )


@router.put("/notes", response_model=AssistantNotes)
async def put_notes(
    body: AssistantNotesUpdate, scope: Scope = Depends(current_scope),
) -> AssistantNotes:
    """Replace the caller's notes, each part only when given."""
    user_id = scope.require_user()
    now = datetime.now(UTC)
    async with get_db_connection().session() as session:
        row = await locked_notes(session, user_id)
        if body.body is not None:
            row.body = body.body
        if body.assistant_body is not None:
            row.assistant_body = body.assistant_body
        row.updated_at = now
        out = AssistantNotes(body=row.body, assistant_body=row.assistant_body, updated_at=now)
    await announce_notes(user_id, now)
    return out


async def _admin_rows(user_ids: list[uuid.UUID] | None = None) -> list[AdminAssistantUser]:
    db = get_db_connection()
    query = select(User).order_by(User.display_name)
    if user_ids is not None:
        query = query.where(User.id.in_(user_ids))
    async with db.session() as session:
        users = list((await session.scalars(query)).all())
    now = datetime.now(UTC)
    this_start, this_end = month_bounds(now)
    last_start, _ = month_bounds(this_start - timedelta(days=1))
    ids = [u.id for u in users]
    this_month = await used_tokens(db, ids, this_start, this_end)
    last_month = await used_tokens(db, ids, last_start, this_start)
    counted = [ASSISTANT_CHAT_PURPOSE]
    this_eur = await cost_eur(db, ids, counted, this_start, this_end)
    last_eur = await cost_eur(db, ids, counted, last_start, this_start)
    return [
        AdminAssistantUser(
            user_id=u.id, display_name=u.display_name, enabled=u.assistant_enabled,
            monthly_allowance_tokens=u.assistant_monthly_allowance_tokens,
            effective_allowance_tokens=effective_allowance(u.assistant_monthly_allowance_tokens),
            used_tokens_this_month=this_month.get(u.id, 0),
            used_tokens_last_month=last_month.get(u.id, 0),
            used_eur_this_month=this_eur.get(u.id, 0.0),
            used_eur_last_month=last_eur.get(u.id, 0.0),
            own_key=u.assistant_api_key_encrypted is not None,
        )
        for u in users
    ]


@admin_router.get("/users", response_model=list[AdminAssistantUser])
async def list_assistant_users() -> list[AdminAssistantUser]:
    """Every user's allowance and what their chats used this month and
    last. Amounts only."""
    return await _admin_rows()


@admin_router.patch("/users/{user_id}", response_model=AdminAssistantUser)
async def update_assistant_user(
    user_id: uuid.UUID, body: AdminAssistantUserUpdate,
) -> AdminAssistantUser:
    """Switch the assistant on or off for a user, or set their monthly
    allowance."""
    async with get_db_connection().session() as session:
        user = await session.get(User, user_id, with_for_update=True)
        if user is None:
            raise HTTPException(status_code=404, detail="no such user")
        if body.enabled is not None:
            user.assistant_enabled = body.enabled
        if body.use_default:
            user.assistant_monthly_allowance_tokens = None
        elif body.monthly_allowance_tokens is not None:
            user.assistant_monthly_allowance_tokens = body.monthly_allowance_tokens
    return (await _admin_rows([user_id]))[0]


async def _key_status(user_id: uuid.UUID) -> AssistantKeyStatus:
    """The person's own key as a client may see it, with this month's use."""
    db = get_db_connection()
    status = await own_key.key_status(db, user_id)
    used_eur: float | None = 0.0
    if status.configured:
        start, end = month_bounds(datetime.now(UTC))
        used_eur = (await cost_eur(
            db, [user_id], [ASSISTANT_OWN_KEY_PURPOSE], start, end,
        )).get(user_id, 0.0)
    return AssistantKeyStatus(
        configured=status.configured, hint=status.hint, used_eur=used_eur,
        applies=own_key.applies(str(_settings(user_id)["provider"])),
    )


@key_router.put("/assistant-key", response_model=AssistantKeyStatus)
async def put_assistant_key(
    body: AssistantKeyUpdate, scope: Scope = Depends(current_scope),
) -> AssistantKeyStatus:
    """Store the caller's own Anthropic key: their chats are billed to it
    and the monthly allowance no longer applies to them. Anthropic is asked
    first whether the key may use the assistant's model; a refused key is
    not stored (422 `key_refused`, the provider's words in `provider_said`;
    a key containing whitespace or a control character is refused the same
    way, `provider_said` null, without asking). 429 `rate_limited` past
    `assistant.own_key_checks_per_minute` checks in a minute. 409
    `own_key_not_used` while the assistant runs on a provider that does not
    use one (AssistantKeyStatus.applies). 503 `no_encryption_key` without
    the server's encryption key."""
    user_id = scope.require_user()
    key = body.key.get_secret_value()
    settings = _settings(user_id)
    if not own_key.applies(str(settings["provider"])):
        raise HTTPException(status_code=409, detail="own_key_not_used")
    if own_key.has_unusable_characters(key):
        return JSONResponse(  # type: ignore[return-value]
            status_code=422, content={"detail": "key_refused", "provider_said": None},
        )
    if str(settings["provider"]).lower() == "anthropic":
        if not own_key.allow_check(user_id, get_config().assistant.own_key_checks_per_minute):
            raise HTTPException(
                status_code=429, detail="rate_limited", headers={"Retry-After": "60"},
            )
        try:
            await own_key.check_key(key, str(settings["model"]))
        except own_key.KeyRefused as exc:
            return JSONResponse(  # type: ignore[return-value]
                status_code=422,
                content={"detail": "key_refused", "provider_said": exc.provider_said},
            )
    try:
        await own_key.store_key(get_db_connection(), user_id, key)
    except EncryptionUnavailableError as exc:
        raise HTTPException(status_code=503, detail="no_encryption_key") from exc
    return await _key_status(user_id)


@key_router.delete("/assistant-key", response_model=AssistantKeyStatus)
async def delete_assistant_key(scope: Scope = Depends(current_scope)) -> AssistantKeyStatus:
    """Remove the caller's own key: their chats go back to this instance's
    key and their monthly allowance."""
    user_id = scope.require_user()
    await own_key.clear_key(get_db_connection(), user_id)
    return await _key_status(user_id)
