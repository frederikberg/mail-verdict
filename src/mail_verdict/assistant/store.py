"""
Writing a chat: its items, its row, and the conversation the model reads.

Every write to a chat's items goes through ChatWrite, which holds the chat
row locked (SELECT ... FOR UPDATE) for its transaction. That lock is what
orders everything touching one chat: each insert or change of an item
takes the next value of the chat's `version` and stamps the item with it,
two answers to one confirmation are decided one after the other, and a
message and a stop cannot interleave. Lock order is always chat, then item.

What changed is announced once the transaction has committed
(assistant.item for each item at its newest version, assistant.chat for the
chat row), so a client that reads `?since_version=` after an event finds
what the event named. A chat whose status turns `waiting`, or stops being
it, raises or resolves its alert (alerts/assistant_waiting.py) then too.

An item's `payload` column is its kind's own fields exactly as the API
returns them; the fields every item has (id, seq, version, ...) live in
columns, and item_out() puts the two together.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.assistant_schemas import ChatItem, ChatSummary
from mail_verdict.assistant.announce import announce_chat, announce_item
from mail_verdict.database.models import AssistantChat, AssistantItem, AssistantModelMessage
from mail_verdict.seal.types import open_stored, stored

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

_ITEM = TypeAdapter(ChatItem)
_BASE_FIELDS = frozenset({
    "id", "chat_id", "seq", "version", "run_id", "created_at", "updated_at", "fallback_text",
    "kind",
})
# Kinds that hold a run until a person answers them.
WAITING_KINDS = ("confirmation", "send_preview", "rule_proposal", "notice")
_CHIP_MARKER = re.compile(r"\[\[chip:(\d+)\]\]")


class ChatGone(LookupError):
    """The chat was deleted."""


def _now() -> datetime:
    return datetime.now(UTC)


def fallback_text(kind: str, payload: dict[str, Any]) -> str:
    """An item in plain words, for a client that does not know its kind."""
    if kind == "assistant_text":
        chips = payload.get("chips") or []

        def label(match: re.Match[str]) -> str:
            index = int(match.group(1))
            return str(chips[index]["label"]) if index < len(chips) else ""

        return _CHIP_MARKER.sub(label, str(payload.get("text", "")))
    if kind == "user_message":
        return str(payload.get("text", ""))
    if kind == "activity":
        return str(payload.get("summary", ""))
    if kind == "receipt":
        return "\n".join(str(row["sentence"]) for row in payload.get("rows", []))
    if kind == "confirmation":
        lines = [str(payload.get("title", ""))]
        lines += [str(row["sentence"]) for row in payload.get("rows", [])]
        return "\n".join(lines)
    if kind == "send_preview":
        to = ", ".join(str(r["address"]) for r in payload.get("to", []))
        return f"Mail to {to}: {payload.get('subject', '')}"
    if kind == "secret_request":
        return str(payload.get("prompt", ""))
    if kind in ("rule_proposal", "connection_test"):
        return str(payload.get("title", ""))
    return str(payload.get("text", ""))


def item_out(row: AssistantItem) -> ChatItem:
    """An item row as the API returns it."""
    data = {
        **row.payload,
        "kind": row.kind, "id": row.id, "chat_id": row.chat_id, "seq": row.seq,
        "version": row.version, "run_id": row.run_id, "created_at": row.created_at,
        "updated_at": row.updated_at, "fallback_text": row.fallback_text,
    }
    return _ITEM.validate_python(data)


async def waiting_item_id(session: AsyncSession, chat_id: uuid.UUID) -> uuid.UUID | None:
    """The first item of the chat that waits for an answer, if any."""
    found: uuid.UUID | None = await session.scalar(
        select(AssistantItem.id)
        .where(
            AssistantItem.chat_id == chat_id, AssistantItem.state == "open",
            AssistantItem.kind.in_(WAITING_KINDS),
        )
        .order_by(AssistantItem.seq)
        .limit(1)
    )
    return found


def chat_summary(chat: AssistantChat, waiting: uuid.UUID | None) -> ChatSummary:
    """A chat row as its row in the list."""
    return ChatSummary(
        id=chat.id, title=chat.title, title_is_auto=chat.title_source == "auto",
        starter_kind=chat.starter_kind,  # type: ignore[arg-type]
        status=chat.status,  # type: ignore[arg-type]
        waiting_item_id=waiting if chat.status == "waiting" else None,
        preview=chat.preview, version=chat.version,
        created_at=chat.created_at, updated_at=chat.updated_at,
    )


class ChatWrite:
    """One transaction's writes to one chat, the chat row held locked."""

    def __init__(self, session: AsyncSession, chat: AssistantChat) -> None:
        self.session = session
        self.chat = chat
        self._items: dict[uuid.UUID, AssistantItem] = {}
        self._chat_changed = False

    def _stamp(self) -> int:
        self.chat.version += 1
        self.chat.updated_at = _now()
        self._chat_changed = True
        return self.chat.version

    def touch(self, *, status: str | None = None, preview: str | None = None) -> None:
        """Change the chat's row (and announce it)."""
        if status is not None:
            self.chat.status = status
        if preview is not None:
            self.chat.preview = " ".join(preview.split())[:200]
        self.chat.updated_at = _now()
        self._chat_changed = True

    def add_item(
        self, kind: str, payload: dict[str, Any], *,
        run_id: uuid.UUID | None = None, state: str | None = None,
        internal: dict[str, Any] | None = None, client_id: str | None = None,
        expires_at: datetime | None = None,
    ) -> AssistantItem:
        """
        Append an item to the transcript.

        Args:
            kind: One of ITEM_KINDS
            payload: The kind's own fields, as the API returns them
            run_id: The run it belongs to
            state: The payload's state, for the queries looking for open items
            internal: What only the server reads
            client_id: The id the client gave a message
            expires_at: When an open item expires
        """
        payload = {k: v for k, v in payload.items() if k not in _BASE_FIELDS}
        now = _now()
        row = AssistantItem(
            id=uuid.uuid4(), chat_id=self.chat.id, seq=self.chat.next_seq,
            version=self._stamp(), kind=kind, run_id=run_id, state=state,
            fallback_text=fallback_text(kind, payload), payload=payload,
            internal=internal or {}, client_id=client_id, expires_at=expires_at,
            created_at=now, updated_at=now,
        )
        item_out(row)  # refuses a payload its kind does not accept, before it is stored
        self.chat.next_seq += 1
        self.session.add(row)
        self._items[row.id] = row
        return row

    def update_item(
        self, row: AssistantItem, changes: dict[str, Any] | None = None, *,
        state: str | None = None, internal: dict[str, Any] | None = None,
        expires_at: datetime | None = None,
    ) -> AssistantItem:
        """
        Change an item: payload fields, its state, its internal data.

        Args:
            row: The item, loaded in this transaction
            changes: Payload fields to set
            state: The new state column value
            internal: Replaces the internal data
            expires_at: A new expiry
        """
        if changes:
            row.payload = {**row.payload, **changes}
            row.fallback_text = fallback_text(row.kind, row.payload)
        if state is not None:
            row.state = state
        if internal is not None:
            row.internal = internal
        if expires_at is not None:
            row.expires_at = expires_at
        row.version = self._stamp()
        row.updated_at = _now()
        item_out(row)
        self._items[row.id] = row
        return row

    async def item(self, item_id: uuid.UUID) -> AssistantItem | None:
        """An item of this chat, locked for this transaction."""
        row: AssistantItem | None = await self.session.scalar(
            select(AssistantItem)
            .where(AssistantItem.id == item_id, AssistantItem.chat_id == self.chat.id)
            .with_for_update()
        )
        return row

    async def append_model_message(self, role: str, content: Any) -> int:
        """
        Append a message to the conversation the model reads, in the chat's
        current epoch.

        Returns:
            Its seq within the epoch
        """
        seq = int(await self.session.scalar(
            select(func.coalesce(func.max(AssistantModelMessage.seq), 0)).where(
                AssistantModelMessage.chat_id == self.chat.id,
                AssistantModelMessage.epoch == self.chat.context_epoch,
            )
        ) or 0) + 1
        self.session.add(AssistantModelMessage(
            chat_id=self.chat.id, epoch=self.chat.context_epoch, seq=seq, role=role,
            content=content,
        ))
        return seq

    async def announcements(self) -> tuple[ChatSummary | None, list[ChatItem]]:
        """What to announce once committed."""
        items = [item_out(row) for row in sorted(self._items.values(), key=lambda r: r.seq)]
        summary = None
        if self._chat_changed:
            summary = chat_summary(self.chat, await waiting_item_id(self.session, self.chat.id))
        return summary, items


@asynccontextmanager
async def chat_write(db: DatabaseConnection, chat_id: uuid.UUID) -> AsyncIterator[ChatWrite]:
    """
    A transaction holding the chat row locked; commits on leaving and then
    announces what changed.

    Raises:
        ChatGone: The chat does not exist (any more)
    """
    async with db.session() as session:
        chat = await session.scalar(
            select(AssistantChat).where(AssistantChat.id == chat_id).with_for_update()
        )
        if chat is None:
            raise ChatGone(str(chat_id))
        was_waiting = chat.status == "waiting"
        write = ChatWrite(session, chat)
        yield write
        await session.flush()
        summary, items = await write.announcements()
        user_id = chat.user_id
        now_waiting = chat.status == "waiting"
        waiting_text = None
        if now_waiting and not was_waiting and summary is not None \
                and summary.waiting_item_id is not None:
            waiting_text = await session.scalar(
                select(AssistantItem.fallback_text)
                .where(AssistantItem.id == summary.waiting_item_id)
            )
        title, version = chat.title, chat.version
    for item in items:
        await announce_item(user_id, item)  # type: ignore[arg-type]
    if summary is not None:
        await announce_chat(user_id, summary)
    if now_waiting != was_waiting:
        from mail_verdict.alerts import assistant_waiting

        if now_waiting:
            await assistant_waiting.raise_waiting(
                db, user_id=user_id, chat_id=chat_id, version=version, chat_title=title,
                waiting_text=waiting_text,
            )
        else:
            await assistant_waiting.resolve_waiting(db, chat_id)


async def epoch_messages(
    session: AsyncSession, chat_id: uuid.UUID, epoch: int,
) -> list[dict[str, Any]]:
    """The conversation of one epoch, in order, as the Messages API takes it."""
    rows = (await session.execute(
        select(AssistantModelMessage.role, AssistantModelMessage.content)
        .where(AssistantModelMessage.chat_id == chat_id, AssistantModelMessage.epoch == epoch)
        .order_by(AssistantModelMessage.seq)
    )).all()
    return [{"role": role, "content": content} for role, content in rows]


def _with_missing(value: Any, kind: str, ident: str) -> tuple[Any, bool]:
    """`value` with every chip of `kind` naming `ident` marked missing, and
    whether any was."""
    if isinstance(value, list):
        out = [_with_missing(v, kind, ident) for v in value]
        return [v for v, _ in out], any(hit for _, hit in out)
    if not isinstance(value, dict):
        return value, False
    if value.get("kind") == kind and value.get("id") == ident and "label" in value:
        return {**value, "missing": True}, not value.get("missing")
    out_dict = {k: _with_missing(v, kind, ident) for k, v in value.items()}
    return {k: v for k, (v, _) in out_dict.items()}, any(hit for _, hit in out_dict.values())


async def mark_chips_missing(
    db: DatabaseConnection, user_id: uuid.UUID | None, kind: str, ident: uuid.UUID,
) -> None:
    """
    A thing was deleted for good: every chip naming it in the user's chats
    turns `missing` (drawn greyed, opening nothing), each item changed
    getting a new version and its announcement like any other change.

    Args:
        db: Database connection
        user_id: Whose chats; None for a caller that is no user, which has none
        kind: The chip kind, `event` or `contact`
        ident: The thing's id
    """
    if user_id is None:
        return
    async with db.session() as session:
        items = (await session.execute(
            select(
                AssistantItem.chat_id, AssistantItem.id,
                stored(AssistantItem.payload).label("payload"),
            )
            .join(AssistantChat, AssistantChat.id == AssistantItem.chat_id)
            .where(AssistantChat.user_id == user_id)
        )).all()

    def naming_it() -> dict[uuid.UUID, list[uuid.UUID]]:
        by_chat: dict[uuid.UUID, list[uuid.UUID]] = {}
        for chat_id, item_id, payload in items:
            if payload is not None and str(ident) in json.dumps(
                open_stored(AssistantItem.payload, payload)
            ):
                by_chat.setdefault(chat_id, []).append(item_id)
        return by_chat

    # On a thread: every item of every chat is opened for it.
    by_chat = await asyncio.to_thread(naming_it)
    for chat_id, item_ids in by_chat.items():
        try:
            async with chat_write(db, chat_id) as write:
                for item_id in item_ids:
                    row = await write.item(item_id)
                    if row is None:
                        continue
                    payload, changed = _with_missing(row.payload, kind, str(ident))
                    if changed:
                        write.update_item(row, payload)
        except ChatGone:
            continue


async def mark_dav_chips_missing(
    db: DatabaseConnection, dav_account_id: uuid.UUID, kind: str | None, ident: uuid.UUID,
) -> None:
    """
    An event or contact was deleted somewhere else and the deletion arrived
    through sync: its chips in the owner of the DAV account's chats turn
    `missing`, as when the deletion was made here.

    Args:
        db: Database connection
        dav_account_id: The DAV account the object belongs to
        kind: The object's collection kind, `calendar` or `addressbook`;
            None when the collection is already gone, which tries both chip kinds
        ident: The object's id
    """
    from mail_verdict.auth.ownership import owner_of_dav_account

    async with db.session() as session:
        owner = await owner_of_dav_account(session, dav_account_id)
    chip_kinds = {"addressbook": ["contact"], "calendar": ["event"]}.get(
        kind or "", ["event", "contact"],
    )
    for chip_kind in chip_kinds:
        await mark_chips_missing(db, owner, chip_kind, ident)
