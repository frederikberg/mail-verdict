"""
A secret's value goes into the account it was typed for and nowhere else.

Distinct values are planted as secrets and pushed through every path that
handles one: a sign-in that works, one the server refuses, a sign-in probe
and an account insert the database refuses (whose error texts carry the
statement's parameters), a new password for an existing account that does
not sign in, a secret replaced, one expired, one removed, and the two
requests that carry a value, each also sent in shapes that fail
validation. Then none of the values may appear in what the model is told
(every tool result, plan and activity line), in any text or JSON column of
any assistant_* table, in any event put on the ring, in any response body,
in any log record, exception text included, or in any sign_in_probes row
left behind, password columns included. The encrypted column is checked to
hold ciphertext.
"""

from __future__ import annotations

import logging
import secrets as stdlib_secrets
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from pydantic import SecretStr
from sqlalchemy import select, text, update
from testcontainers.core.container import DockerContainer

from mail_verdict.api.assistant import owned_chat
from mail_verdict.api.assistant import router as assistant_router
from mail_verdict.api.assistant_secrets import router as secrets_router
from mail_verdict.api.deps import current_scope
from mail_verdict.assistant import secrets
from mail_verdict.assistant.setup import apply, requests
from mail_verdict.assistant.tools import setup as tools
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import AssistantSecret, Base
from mail_verdict.seal.keys import bind_keys
from mail_verdict.seal.types import stored
from tests.helpers.assistant_setup import (
    ChatKeys,
    SetupChat,
    chat_keys,
    close_setup_chat,
    new_setup_chat,
    open_for_repair,
    setup_env,
    signing_in,
)
from tests.setup.containers import (
    DOVECOT_ALIAS,
    DOVECOT_IMAP_PORT,
    DOVECOT_PASSWORD,
    MAILPIT_ALIAS,
    MAILPIT_SMTP_PORT,
)

__all__ = ["chat_keys", "setup_env", "signing_in"]


def _sentinel() -> str:
    return f"S3NT1NEL-{stdlib_secrets.token_hex(16)}"


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.texts: list[str] = []
        self._formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")

    def emit(self, record: logging.LogRecord) -> None:
        # The formatted record with its traceback and every extra field.
        self.texts.append(self._formatter.format(record) + repr(record.__dict__))


@pytest.fixture()
def log_records() -> Iterator[_Records]:
    """Every log record of the run, from every logger. Running the
    migrations disables the loggers that existed then (fileConfig), so each
    is switched back on for the test and restored after."""
    handler = _Records()
    root = logging.getLogger()
    loggers = [root] + [
        lg for lg in logging.root.manager.loggerDict.values() if isinstance(lg, logging.Logger)
    ]
    saved = [(lg, lg.disabled) for lg in loggers]
    app_logger = logging.getLogger("mail_verdict")
    app_level = app_logger.level
    for lg in loggers:
        lg.disabled = False
    app_logger.setLevel(logging.DEBUG)
    root.addHandler(handler)
    try:
        yield handler
    finally:
        root.removeHandler(handler)
        app_logger.setLevel(app_level)
        for lg, disabled in saved:
            lg.disabled = disabled


@pytest_asyncio.fixture()
async def setup_chat(
    signing_in: DatabaseConnection, chat_keys: ChatKeys, setup_env: None,
    dovecot_container: DockerContainer, mailpit_container: DockerContainer,
) -> AsyncIterator[SetupChat]:
    yield await new_setup_chat(signing_in, chat_keys)
    close_setup_chat()


def _app(sc: SetupChat) -> FastAPI:
    app = FastAPI()
    app.include_router(assistant_router, prefix="/api")
    app.include_router(secrets_router, prefix="/api")

    async def mine(chat_id: uuid.UUID) -> uuid.UUID:
        if chat_id != sc.chat_id:
            raise HTTPException(status_code=404, detail="no such chat")
        return chat_id

    async def scope() -> Scope:
        mine = await Scope.for_user(sc.db, sc.user_id)
        bind_keys(mine.keys)
        return mine

    app.dependency_overrides[owned_chat] = mine
    app.dependency_overrides[current_scope] = scope
    return app


async def _column_texts(db: DatabaseConnection, user_id: uuid.UUID) -> list[str]:
    """Everything the assistant_* tables hold of a person, opened, but for the
    one column a value belongs in."""
    texts: list[str] = []
    with (await Scope.for_user(db, user_id)).unsealed():
        async with db.session() as session:
            for table in Base.metadata.sorted_tables:
                if not table.name.startswith("assistant_"):
                    continue
                for column in table.columns:
                    if column is not AssistantSecret.__table__.c.value:
                        texts.extend(repr(v) for v in await session.scalars(
                            select(column).where(table.c.user_id == user_id)
                        ) if v is not None)
    return texts


async def _probe_rows(db: DatabaseConnection) -> list[str]:
    """Every sign_in_probes row, every column, password columns included
    (this connection owns the table), as text: a bytea column shows as hex."""
    async with db.session() as session:
        return list(
            (await session.execute(text("SELECT row_to_json(p)::text FROM sign_in_probes p")))
            .scalars().all()
        )


@pytest.mark.asyncio
async def test_no_secret_value_reaches_the_model_the_chat_events_responses_or_logs(
    setup_chat: SetupChat, log_records: _Records, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sc = setup_chat
    planted: list[str] = [DOVECOT_PASSWORD]
    model_input: list[Any] = []
    bodies: list[str] = []

    async def store(name: str, value: str | None = None) -> str:
        value = value or _sentinel()
        if value not in planted:
            planted.append(value)
        await secrets.store(sc.db, chat_id=sc.chat_id, name=name, value=SecretStr(value))
        return value

    async def call(spec_name: str, args: Any) -> None:
        spec = next(s for s in tools.TOOLS if s.name == spec_name)
        ctx = await sc.ctx()
        if spec.plan is not None:
            model_input.append(await spec.plan(ctx, args))
        if spec.starting is not None:
            model_input.append(spec.starting(args))
        model_input.append(await spec.run(ctx, args, None))

    def mail(email: str, **overrides: Any) -> tools.MailAccountArgs:
        return tools.MailAccountArgs(**{
            "email": email, "display_name": f"Leak {email[:14]}", "imap_host": DOVECOT_ALIAS,
            "imap_port": DOVECOT_IMAP_PORT, "smtp_host": MAILPIT_ALIAS,
            "smtp_port": MAILPIT_SMTP_PORT,
            "smtp_password_secret": "smtp_password", **overrides,
        })

    # A sign-in that works, incoming and outgoing.
    await store("password", DOVECOT_PASSWORD)
    await store("smtp_password")
    first = mail(f"leak-{uuid.uuid4().hex[:8]}@example.com")
    await call("test_mail_account", first)
    passed_card = sc.writer.cards()[-1]
    assert sc.writer.updated[-1]["state"] == "passed", "the working sign-in must have passed"
    account_id = uuid.UUID(sc.writer.updated[-1]["account"]["id"])

    # One the server refuses.
    await store("password")
    await store("smtp_password")
    await call("test_mail_account", mail(f"leak-{uuid.uuid4().hex[:8]}@example.com"))
    assert sc.writer.updated[-1]["state"] == "failed"

    async def refused(*args: Any, **values: Any) -> None:
        """A write that fails with everything it was given in the message."""
        raise RuntimeError(f"refused: {args} {values}")

    # A probe that cannot be written.
    await store("password")
    await store("smtp_password")
    with monkeypatch.context() as broken:
        broken.setattr(apply, "create_sign_in_probe", refused)
        await call("test_mail_account", mail(f"leak-{uuid.uuid4().hex[:8]}@example.com"))
    assert model_input[-1].is_error, "the probe insert must have been refused"

    # An account that cannot be written after a probe that passed.
    monkeypatch.setattr(apply, "create_mail_account", refused)
    await store("password", DOVECOT_PASSWORD)
    await store("smtp_password")
    await call(
        "test_mail_account",
        mail(f"leak-{uuid.uuid4().hex[:8]}@example.com"),
    )
    assert model_input[-1].is_error, "the account insert must have been refused"
    assert "could not be created" in model_input[-1].content

    # A new password for the existing account, refused by the server.
    await open_for_repair(sc, account_id)
    await store("password")
    await call("replace_account_password", tools.ReplacePasswordArgs(account_id=account_id))
    await call("check_account", tools.AccountRef(account_id=account_id))

    # Replaced, expired and removed secrets, and what the model may list.
    await store("spare")
    await store("spare")
    expiring = await store("expiring")
    async with sc.db.session() as session:
        await session.execute(
            update(AssistantSecret)
            .where(AssistantSecret.chat_id == sc.chat_id, AssistantSecret.name == "expiring")
            .values(expires_at=AssistantSecret.created_at)
            .execution_options(synchronize_session=False)
        )
    await secrets.expire_secrets_once(sc.db)
    await requests.ask(
        chat_id=sc.chat_id, run_id=None, name="later", prompt="Enter it", field_label="Password",
        help_link=None,
    )
    await call("list_secrets", tools._NoArgs())

    # The two requests that carry a value, well-formed and not.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(sc), raise_app_exceptions=False),
        base_url="http://t",
    ) as client:
        base = f"/api/assistant/chats/{sc.chat_id}/secrets"
        well_formed, too_long, not_object, as_list, chat_value = (
            _sentinel(), _sentinel() * 200, _sentinel(), _sentinel(), _sentinel(),
        )
        planted.extend([well_formed, too_long, not_object, as_list, chat_value])
        responses = [
            await client.put(f"{base}/later", json={"value": well_formed}),
            await client.put(f"{base}/x", json={"value": too_long}),
            await client.put(f"{base}/x", json=not_object),
            await client.post("/api/assistant/chats", json={"secrets": as_list}),
            await client.post(
                "/api/assistant/chats",
                json={"secrets": [{"name": "password", "value": chat_value}], "starter": 5},
            ),
            await client.get(base),
            await client.delete(f"{base}/spare"),
        ]
        bodies.extend(r.text for r in responses)
    assert [r.status_code for r in responses[1:5]] == [422, 422, 422, 422]

    assert expiring in planted and passed_card["kind"] == "connection_test"
    surfaces = {
        "what the model is told": [repr(item) for item in model_input],
        "the chat's items": [repr(fields) for fields in sc.writer.added + sc.writer.updated],
        "assistant_* columns": await _column_texts(sc.db, sc.user_id),
        "events": [repr(event) for event in sc.ring.events],
        "response bodies": bodies,
        "logs": log_records.texts,
        "sign_in_probes rows": await _probe_rows(sc.db),
    }
    assert all(surfaces[name] for name in ("what the model is told", "the chat's items",
                                           "assistant_* columns", "events", "response bodies"))
    for name, texts in surfaces.items():
        for value in planted:
            leaked = [
                t[:200] for t in texts if value in t or value.encode().hex() in t
            ]
            assert not leaked, f"a secret's value is in {name}: {leaked}"

    async with sc.db.session() as session:
        blobs = (
            await session.execute(
                select(stored(AssistantSecret.value))
                .where(AssistantSecret.value.is_not(None))
            )
        ).scalars().all()
    assert blobs
    for blob in blobs:
        assert not any(value.encode() in blob for value in planted)
