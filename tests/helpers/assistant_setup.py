"""
A chat for account setup to work in, without the assistant's own loop: a
user and a chat row, a ChatWriter that stores items the way the chat does
(one assistant_items row each, payload = the item's fields), and the
ToolContext a tool call would get.

A test that signs in for real takes `signing_in` as its database: PostIMAP runs
beside it, and both fetch keys from a real keeper.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import func, select, update

from mail_verdict.api.event_ring import EventRing
from mail_verdict.api.events import get_event_ring, init_event_ring
from mail_verdict.assistant.setup import chat
from mail_verdict.assistant.tools.base import ToolContext
from mail_verdict.auth.scope import Scope
from mail_verdict.content import CURRENT_VERSION
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import AssistantChat, AssistantItem, User
from mail_verdict.seal.keeper import KeyService, get_key_service, set_key_service
from mail_verdict.seal.keys import KeyRing, KeySet, Vault, set_unlocked, unlocked, unsealed
from mail_verdict.settings.service import init_settings_service, reset_settings_service
from tests.helpers.enrolment import enrol, key_service
from tests.helpers.sealed_pg import AnyAccount
from tests.setup.keeper import RunningKeeper

# A 64-hex-character AES key for tests only.
TEST_ENCRYPTION_KEY = "0f" * 32


@dataclass
class RecordingWriter:
    """A ChatWriter that writes items into assistant_items and records
    every call."""

    db: DatabaseConnection
    added: list[dict[str, Any]] = field(default_factory=list)
    updated: list[dict[str, Any]] = field(default_factory=list)
    notes: list[tuple[uuid.UUID, str]] = field(default_factory=list)

    async def add_item(
        self, chat_id: uuid.UUID, run_id: uuid.UUID | None, fields: dict[str, Any],
    ) -> uuid.UUID:
        self.added.append(fields)
        payload = {k: v for k, v in fields.items() if k not in ("kind", "fallback_text")}
        item_id = uuid.uuid4()
        async with self.db.session() as session:
            seq = (
                await session.scalar(
                    select(func.coalesce(func.max(AssistantItem.seq), 0))
                    .where(AssistantItem.chat_id == chat_id)
                )
            ) + 1
            session.add(AssistantItem(
                id=item_id, chat_id=chat_id, seq=seq, version=seq, kind=fields["kind"],
                user_id=select(AssistantChat.user_id).where(AssistantChat.id == chat_id)
                .scalar_subquery(),
                run_id=run_id, state=fields.get("state"),
                fallback_text=fields.get("fallback_text", ""), payload=payload,
            ))
        return item_id

    async def update_item(
        self, chat_id: uuid.UUID, item_id: uuid.UUID, fields: dict[str, Any],
    ) -> None:
        self.updated.append({"item_id": item_id, **fields})
        async with self.db.session() as session:
            item = await session.get(AssistantItem, item_id)
            assert item is not None and item.chat_id == chat_id
            changes = {k: v for k, v in fields.items() if k not in ("kind", "fallback_text")}
            item.payload = {**item.payload, **changes}
            item.updated_at = func.now()
            if "state" in fields:
                item.state = fields["state"]
            if "fallback_text" in fields:
                item.fallback_text = fields["fallback_text"]

    async def carry_on(self, chat_id: uuid.UUID, note: str) -> None:
        self.notes.append((chat_id, note))

    def cards(self) -> list[dict[str, Any]]:
        """Each connection test card as it stands after every update."""
        return [fields for fields in self.added if fields["kind"] == "connection_test"]


class RecordingRing(EventRing):
    """An EventRing that also keeps every event added."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    async def add(self, key: uuid.UUID | str, event_type: str, data: dict[str, Any]) -> int:
        self.events.append((str(key), event_type, data))
        return await super().add(key, event_type, data)


class ChatKeys(Vault):
    """The keys of whoever a test's chat belongs to. Bound before the person
    exists, since only a plain fixture can bind for the test's own task, and
    filled in by `give_keys`."""

    def __init__(self) -> None:
        self.of: Vault | None = None

    @property
    def person(self) -> KeySet | None:  # type: ignore[override]
        return self.of.person if self.of else None

    @property
    def accounts(self) -> Mapping[uuid.UUID, KeySet]:  # type: ignore[override]
        return self.of.accounts if self.of else {}

    @property
    def search_file_key(self) -> bytes | None:  # type: ignore[override]
        return self.of.search_file_key if self.of else None


@pytest.fixture()
def chat_keys() -> Iterator[ChatKeys]:
    """Opens the content of the person `give_keys` names, in the whole test."""
    keys = ChatKeys()
    with unsealed(KeyRing(keys, AnyAccount())):
        yield keys


async def give_keys(user_id: uuid.UUID, chat_keys: ChatKeys | None = None) -> None:
    """Give a person keys: at the keeper where the test has one, else
    `TEST_KEYS`'s."""
    service = get_key_service()
    if isinstance(service, KeyService):
        await enrol(service, user_id)
    if chat_keys is not None:
        chat_keys.of = unlocked().vault_of(user_id)


@pytest_asyncio.fixture()
async def signing_in(
    synced_db: DatabaseConnection, postgres_url: str, keepers: RunningKeeper,
) -> AsyncIterator[DatabaseConnection]:
    """A database with PostIMAP at work beside it, and the keeper they share."""
    async with key_service(synced_db, postgres_url, keepers) as (service, held):
        set_key_service(service)
        set_unlocked(held)
        yield synced_db


@pytest.fixture()
def setup_env(monkeypatch: pytest.MonkeyPatch, postgres_url: str) -> Iterator[None]:
    """The configuration secrets need: a database url for get_config and an
    encryption key."""
    from mail_verdict.config.loader import reset_config

    monkeypatch.setenv("MAIL_VERDICT_DATABASE_URL", postgres_url)
    monkeypatch.setenv("ENCRYPTION_KEY", TEST_ENCRYPTION_KEY)
    reset_config()
    yield
    reset_config()


@dataclass
class SetupChat:
    """One user's chat, the writer it records into and the ring events land on."""

    db: DatabaseConnection
    user_id: uuid.UUID
    chat_id: uuid.UUID
    writer: RecordingWriter
    ring: RecordingRing
    keys: ChatKeys

    def act(self) -> None:
        """Open this chat's person's content from here on, in a test with
        several chats."""
        self.keys.of = unlocked().vault_of(self.user_id)

    async def ctx(self) -> ToolContext:
        """A tool call's context, its scope read now."""
        return ToolContext(
            db=self.db, scope=await Scope.for_user(self.db, self.user_id), owner_is_admin=False,
            chat_id=self.chat_id, run_id=uuid.uuid4(),
        )


async def new_setup_chat(
    db: DatabaseConnection, chat_keys: ChatKeys, starter: dict[str, Any] | None = None,
) -> SetupChat:
    """A fresh user with a chat (a setup chat unless `starter` says
    otherwise), a connected RecordingWriter and a RecordingRing as the
    process's event ring. Call `close_setup_chat` afterwards."""
    starter = starter or {"kind": "setup_mail"}
    await init_settings_service(db)
    user_id, chat_id = uuid.uuid4(), uuid.uuid4()
    async with db.session() as session:
        session.add(User(
            id=user_id, display_name=f"setup-{user_id.hex[:6]}", content_version=CURRENT_VERSION,
        ))
    await give_keys(user_id, chat_keys)
    async with db.session() as session:
        session.add(AssistantChat(
            id=chat_id, user_id=user_id, starter_kind=starter["kind"], starter=starter,
        ))
    writer = RecordingWriter(db)
    chat.connect(writer)
    ring = RecordingRing()
    init_event_ring(ring)
    return SetupChat(
        db=db, user_id=user_id, chat_id=chat_id, writer=writer, ring=ring, keys=chat_keys,
    )


async def open_for_repair(sc: SetupChat, account_id: uuid.UUID) -> None:
    """Make the chat one opened to repair this mail account, as Fix with
    the assistant opens it."""
    starter = {"kind": "fix_account", "account_id": str(account_id)}
    async with sc.db.session() as session:
        await session.execute(
            update(AssistantChat).where(AssistantChat.id == sc.chat_id)
            .values(starter_kind="fix_account", starter=starter)
            .execution_options(synchronize_session=False)
        )


def close_setup_chat() -> None:
    """Undo what new_setup_chat installed process-wide."""
    chat.disconnect()
    if isinstance(get_event_ring(), RecordingRing):
        init_event_ring(None)  # type: ignore[arg-type]
    reset_settings_service()
