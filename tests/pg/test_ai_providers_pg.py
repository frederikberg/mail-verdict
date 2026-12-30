"""
A person's mail goes to an AI provider only once they agreed to its address.

The provider is a local server that writes down what it receives, so "nothing
was sent" is what it saw and not what a mock was told.
"""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select, text

from mail_verdict.api.ai_providers import admin_router, router
from mail_verdict.assistant.model import AssistantUnavailable, build_model
from mail_verdict.core.retry import RetryConfig
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Folder, Message, MessageEmbedding, PipelineRun
from mail_verdict.database.repository import AccountPrefsRepository
from mail_verdict.embeddings.query import SemanticUnavailableError, embed_search_query
from mail_verdict.embeddings.worker import register_embeddings
from mail_verdict.pipeline.context import ModelGateway
from mail_verdict.pipeline.contracts import StageNotAgreed
from mail_verdict.pipeline.enqueue import enqueue_live_arrival, reconcile_once
from mail_verdict.pipeline.revisions import PipelineRevisionRepository
from mail_verdict.pipeline.runner import PipelineRunner
from mail_verdict.queue.circuit import CircuitBreaker, CircuitState
from mail_verdict.queue.manager import QueueManager
from mail_verdict.queue.work_queue import WorkQueue
from mail_verdict.queue.worker_loop import run_claimed
from mail_verdict.seal.errors import PersonLocked
from mail_verdict.settings import agreements
from mail_verdict.settings.credentials import ProviderCredentialRepository
from mail_verdict.settings.service import SettingsService
from tests.helpers.auth import act_as, user_scope
from tests.helpers.mail_rows import insert_row
from tests.helpers.orders_pg import keys_of
from tests.helpers.pipeline_pg import insert_user
from tests.helpers.sealed_pg import TEST_KEYS
from tests.pg.test_pipeline_runner import _seed_account_and_folders

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def everybody_agreed() -> None:
    """Nobody has: this file is about that."""


class _Provider:
    """An OpenAI-compatible server that calls every mail spam."""

    def __init__(self, status: int = 200, location: str | None = None) -> None:
        self.received: list[dict[str, Any]] = []
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                provider.received.append({"path": self.path, **json.loads(raw)})
                usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
                if self.path.endswith("/embeddings"):
                    answer: dict[str, Any] = {
                        "object": "list", "model": "m", "usage": usage,
                        "data": [{"object": "embedding", "index": 0, "embedding": [0.1] * 1536}],
                    }
                else:
                    verdict = {"verdict": "spam", "reasoning": "It sells pills."}
                    answer = {
                        "id": "1", "object": "chat.completion", "created": 1, "model": "m",
                        "usage": usage, "choices": [{
                            "index": 0, "finish_reason": "stop",
                            "message": {"role": "assistant", "content": json.dumps(verdict)},
                        }],
                    }
                body = json.dumps(answer).encode()
                self.send_response(status)
                if location is not None:
                    self.send_header("Location", location)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.base_url = f"{self.address}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture()
def make_provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("CUSTOM_AI_API_KEY", "key")
    monkeypatch.setenv("EMBEDDING_FALLBACK_API_KEY", "key")
    made: list[_Provider] = []

    def make(**options: Any) -> _Provider:
        made.append(_Provider(**options))
        return made[-1]

    yield make
    for provider in made:
        provider.server.shutdown()
        provider.server.server_close()


class _World:
    """The settings under test and the things that read them."""

    def __init__(self, db: DatabaseConnection, settings: SettingsService) -> None:
        self.db, self.settings = db, settings
        self.creds = ProviderCredentialRepository(db, "")

    async def use(self, category: str, provider: _Provider | None, **values: Any) -> None:
        """Point a category at a provider, or at nothing."""
        await self.settings.update(category, {
            "provider": "custom" if provider else "fake",
            "base_url": provider.base_url if provider else None, **values,
        })

    async def answer(self, person: uuid.UUID, **answers: bool) -> None:
        with keys_of(person):
            await agreements.answer(self.db, person, answers)

    async def ask(self, person: uuid.UUID, provider: _Provider, *, model: str = "m") -> Any:
        """One spam check of this person's mail."""
        gateway = ModelGateway(
            self.db, self.creds, RetryConfig(max_retries=0, base_delay=0, max_delay=0, exp_base=2),
            user_id=person,
        )
        with keys_of(person):
            return await gateway.structured_call(
                provider="custom", category="agreement-test", model=model, effort=None,
                max_tokens=50, schema_name="s", system_prompt="s", user_prompt="the mail",
                schema={}, base_url=provider.base_url,
            )

    async def seed_mail(self, person: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
        """An account with spam check on and one mail that has just come in.
        Returns (mail id, account id, Junk folder id)."""
        mail_id = uuid.uuid4()
        async with self.db.session() as session:
            account_id, inbox, junk = await _seed_account_and_folders(session)
            await session.execute(
                text("UPDATE account_owners SET user_id = :u WHERE account_id = :a"),
                {"u": person, "a": account_id},
            )
            await insert_row(
                session, Message, id=mail_id, account_id=account_id, folder_id=inbox, imap_uid=1,
                thread_id=uuid.uuid4(), message_id=f"<{mail_id}@example.com>",
                from_addr="shop@example.com", subject="Pills", body_text="Buy pills.",
                received_at=datetime.now(timezone.utc), size_bytes=10, is_seen=False,
            )
            await session.execute(
                text(
                    "INSERT INTO pipeline_folder_state (folder_id, user_id, account_id, "
                    "backfill_completed_at) VALUES (:f, :u, :a, now() - interval '1 day')"
                ),
                {"f": inbox, "u": person, "a": account_id},
            )
        TEST_KEYS.vault_of(person)
        await AccountPrefsRepository(self.db).update(account_id, spam_enabled=True)
        return mail_id, account_id, junk


@pytest_asyncio.fixture()
async def world(migrated_db: DatabaseConnection) -> Any:
    settings = SettingsService(migrated_db)
    await settings.load()
    before = {c: settings.get(c) for c in ("ai", "semantic", "orders", "assistant")}
    made = _World(migrated_db, settings)
    for category in ("ai", "semantic", "assistant"):
        await made.use(category, None)
    await settings.update("orders", {f"{t}_provider": "fake" for t in ("decide", "write", "read")})
    yield made
    for category, values in before.items():
        await settings.update(category, values)


async def _person(world: _World, **options: Any) -> uuid.UUID:
    return await insert_user(world.db, **options)


async def test_a_call_waits_for_its_own_persons_agreement_and_leaves_the_breaker_alone(
    world: _World, make_provider: Any,
) -> None:
    provider = make_provider()
    anna, ben = await _person(world), await _person(world)
    await world.answer(ben, **{provider.address: True})

    with pytest.raises(StageNotAgreed):
        await world.ask(anna, provider)
    assert provider.received == []
    status = await CircuitBreaker(world.db, "custom:agreement-test").status()
    assert status.state is CircuitState.CLOSED

    await world.ask(ben, provider)
    await world.answer(anna, **{provider.address: False})
    with pytest.raises(StageNotAgreed):
        await world.ask(anna, provider)
    assert len(provider.received) == 1


async def test_another_address_asks_again_and_another_model_does_not(
    world: _World, make_provider: Any,
) -> None:
    agreed_to, swapped_in = make_provider(), make_provider()
    anna = await _person(world)
    await world.answer(anna, **{agreed_to.address: True})

    await world.ask(anna, agreed_to, model="one")
    await world.ask(anna, agreed_to, model="another")
    with pytest.raises(StageNotAgreed):
        await world.ask(anna, swapped_in)
    assert (len(agreed_to.received), swapped_in.received) == (2, [])


async def test_a_provider_cannot_pass_mail_on_by_a_redirect(
    world: _World, make_provider: Any,
) -> None:
    target = make_provider()
    provider = make_provider(status=307, location=f"{target.base_url}/chat/completions")
    anna = await _person(world)
    await world.answer(anna, **{provider.address: True})

    with pytest.raises(Exception):  # noqa: B017, PT011 -- which failure it is does not matter
        await world.ask(anna, provider)
    assert len(provider.received) == 1
    assert target.received == []


async def test_a_row_somebody_else_wrote_into_the_database_agrees_to_nothing(
    world: _World, make_provider: Any,
) -> None:
    mine, theirs = make_provider(), make_provider()
    anna, ben = await _person(world), await _person(world)
    await world.answer(anna, **{theirs.address: True})
    await world.answer(ben, **{mine.address: True})
    async with world.db.session() as session:
        # Anna's own answer to another address, and Ben's answer to this one.
        for source in (anna, ben):
            await session.execute(
                text(
                    "INSERT INTO provider_agreements (user_id, address, answer) "
                    "SELECT :anna, :address, answer FROM provider_agreements WHERE user_id = :s "
                    "ON CONFLICT (user_id, address) DO UPDATE SET answer = excluded.answer"
                ),
                {"anna": anna, "address": mine.address, "s": source},
            )
            await session.commit()
            with pytest.raises(StageNotAgreed):
                await world.ask(anna, mine)
    assert mine.received == []


async def test_a_locked_person_is_not_taken_to_have_agreed(
    world: _World, make_provider: Any,
) -> None:
    provider = make_provider()
    anna = await _person(world)
    await world.answer(anna, **{provider.address: True})
    TEST_KEYS.lock(anna)
    try:
        with pytest.raises(PersonLocked):
            await agreements.agreed_by(world.db, anna)
        assert anna not in await agreements.ready_and_agreed(world.db, [provider.address])
    finally:
        TEST_KEYS.unlock(anna)


async def _work_run(world: _World, person: uuid.UUID, mail_id: uuid.UUID) -> Any:
    """Work the mail's run as the worker would. Returns the run's row."""
    runner = PipelineRunner(
        world.db, world.settings, world.creds, AccountPrefsRepository(world.db), event_ring=None,
    )
    queue = WorkQueue(world.db, PipelineRun.__table__)  # type: ignore[arg-type]
    for row in await queue.claim_batch(
        worker_id="t", batch_size=5, lease_seconds=60, people=[person],
    ):
        await run_claimed(
            queue, row, worker_id="t", lease_seconds=60, handle_item=runner._handle_item,
        )
    with keys_of(person):
        async with world.db.session() as session:
            return (await session.execute(
                select(PipelineRun.status, PipelineRun.awaits_agreement, PipelineRun.trace)
                .where(PipelineRun.message_id == mail_id)
            )).one()


@pytest.mark.parametrize("filed", [False, True])
async def test_mail_is_sorted_by_the_rules_at_once_and_checked_for_spam_after_the_agreement(
    world: _World, make_provider: Any, filed: bool,
) -> None:
    """`filed`: the person put the mail into a folder before they agreed, so
    the check that is made up for leaves it there."""
    provider = make_provider()
    await world.use("ai", provider)
    await world.use("semantic", provider)
    anna = await _person(world)
    mail_id, account_id, junk = await world.seed_mail(anna)
    with keys_of(anna):
        await PipelineRevisionRepository(world.db).append(anna, {"enabled": True, "stages": [
            {"stage_id": "check", "type": "classify", "config": {}},
            {"stage_id": "star", "type": "match", "config": {
                "when": {"subject_contains": "pills"},
                "effects": [{"set_flags": {"flagged": True}}],
            }},
            {"stage_id": "spam", "type": "match", "config": {
                "when": {"verdict_is": "spam"}, "effects": [{"move": {"special_use": "junk"}}],
            }},
        ]}, note="rules")

    event = type("Event", (), {
        "id": str(mail_id), "account_id": str(account_id), "replay": False, "folder_id": None,
    })()
    with keys_of(anna):
        await enqueue_live_arrival(world.db, event, world.settings)
    run = await _work_run(world, anna, mail_id)
    assert (run.status, run.awaits_agreement) == ("done", True)
    assert await _mail(world, mail_id) != (junk, True) and (await _mail(world, mail_id))[1]
    assert provider.received == []

    # They take the star off again: making up for the check must not put it back.
    async with world.db.session() as session:
        await session.execute(
            text("UPDATE messages SET is_flagged = false WHERE id = :m"), {"m": mail_id},
        )
        ends_in = junk
        if filed:
            ends_in = uuid.uuid4()
            await insert_row(
                session, Folder, id=ends_in, account_id=account_id, imap_name="Projects",
            )
            await session.execute(
                text("UPDATE messages SET folder_id = :f WHERE id = :m"),
                {"f": ends_in, "m": mail_id},
            )
        await session.execute(
            text("UPDATE message_embeddings SET status = 'skipped' WHERE account_id = :a"),
            {"a": account_id},
        )
    await world.answer(anna, **{provider.address: True})
    with keys_of(anna):
        await reconcile_once(world.db, world.settings, user_scope(anna, [account_id]))
    run = await _work_run(world, anna, mail_id)

    assert (run.status, run.awaits_agreement) == ("done", False)
    assert await _mail(world, mail_id) == (ends_in, False)
    assert len(provider.received) == 1
    star = next(entry for entry in run.trace if entry["stage_id"] == "star")
    assert star["applied"], "what the rule did on arrival is gone from the record"


async def _mail(world: _World, mail_id: uuid.UUID) -> tuple[uuid.UUID, bool]:
    async with world.db.session() as session:
        row = (await session.execute(
            text("SELECT folder_id, is_flagged FROM messages WHERE id = :m"), {"m": mail_id},
        )).one()
    return row.folder_id, row.is_flagged


async def test_embedding_goes_on_for_those_who_agreed_and_never_to_a_fallback_they_did_not(
    world: _World, make_provider: Any,
) -> None:
    broken, fallback = make_provider(status=500), make_provider()
    await world.use(
        "semantic", broken, model="m", fallback_base_url=fallback.base_url, fallback_model="m",
        max_attempts=1,
    )
    anna, ben, cleo = [await _person(world) for _ in range(3)]
    await world.answer(anna, **{broken.address: True})
    await world.answer(ben, **{broken.address: True, fallback.address: True})
    async with world.db.session() as session:
        await session.execute(text("DELETE FROM message_embeddings"))
        await session.execute(text("DELETE FROM circuit_breakers"))
    for person in (cleo, anna, ben):
        mail_id, account_id, _ = await world.seed_mail(person)
        async with world.db.session() as session:
            await insert_row(
                session, MessageEmbedding, id=uuid.uuid4(), account_id=account_id,
                message_id=mail_id, model="m", status="pending", user_id=person,
                msg_key=await session.scalar(select(Message.msg_key).where(Message.id == mail_id)),
            )
    manager = QueueManager(world.db)
    register_embeddings(manager, world.db, world.creds, world.settings)

    async def states() -> dict[uuid.UUID, str]:
        async with world.db.session() as session:
            return dict((await session.execute(
                text("SELECT user_id, status FROM message_embeddings")
            )).tuples().all())

    await manager.start()
    try:
        async with asyncio.timeout(20):
            while (now := await states())[ben] != "done" or now[anna] in ("pending", "claimed"):
                # A failure rests the provider for everybody; do not wait it out.
                async with world.db.session() as session:
                    await session.execute(text("DELETE FROM circuit_breakers"))
                await asyncio.sleep(0.2)
    finally:
        await manager.stop()

    assert await states() == {cleo: "pending", anna: "failed", ben: "done"}
    assert len(fallback.received) == 1


async def test_a_search_by_meaning_is_not_sent_before_the_agreement(
    world: _World, make_provider: Any,
) -> None:
    provider = make_provider()
    await world.use("semantic", provider, model="m", active_model="m",
                    active_provider="custom", active_base_url=provider.base_url)
    anna = await _person(world)
    with (
        patch("mail_verdict.embeddings.query.get_settings_service", return_value=world.settings),
        patch(
            "mail_verdict.embeddings.query.get_provider_credential_repo", return_value=world.creds,
        ),
    ):
        with pytest.raises(SemanticUnavailableError):
            await embed_search_query(anna, "that thing about my knee")
        assert provider.received == []
        await world.answer(anna, **{provider.address: True})
        await embed_search_query(anna, "that thing about my knee")
    assert len(provider.received) == 1


async def test_the_assistant_waits_too_but_not_for_a_key_of_the_persons_own(
    world: _World, make_provider: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = make_provider()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "the-servers")
    anna = await _person(world)
    custom = {**world.settings.get("assistant"), "provider": "custom",
              "base_url": provider.base_url}
    anthropic = {**custom, "provider": "anthropic"}
    with (
        patch("mail_verdict.assistant.model.get_provider_credential_repo",
              return_value=world.creds),
        keys_of(anna),
    ):
        for settings in (custom, anthropic):
            with pytest.raises(AssistantUnavailable, match="not_agreed"):
                await build_model(settings, anna)
        with patch("mail_verdict.assistant.own_key.stored_key", return_value="her-own"):
            assert (await build_model(anthropic, anna)).own_key
            # Pointed elsewhere, her key is not used and the address is new to her.
            with pytest.raises(AssistantUnavailable, match="not_agreed"):
                await build_model(custom, anna)


def _app(world: _World) -> Any:
    app = FastAPI()
    app.include_router(router)
    app.include_router(admin_router)
    return app


async def test_the_question_its_answer_and_what_whoever_runs_the_server_sees(
    world: _World, make_provider: Any,
) -> None:
    provider, planned = make_provider(), make_provider()
    await world.use("semantic", provider)
    app = _app(world)
    with (
        patch("mail_verdict.api.ai_providers.get_db_connection", return_value=world.db),
        patch("mail_verdict.api.ai_providers.get_settings_service", return_value=world.settings),
        patch("mail_verdict.api.ai_providers.get_provider_credential_repo",
              return_value=world.creds),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            admin = await _person(world, role="admin")
            act_as(app, user_scope(admin, is_admin=True))
            before = (await client.get("/admin/ai-providers")).json()[0]["unanswered"]

            anna = await _person(world)
            async with world.db.session() as session:
                await session.execute(
                    text("INSERT INTO key_holders (id, generation, key_id) VALUES (:u, 1, 'x') "
                         "ON CONFLICT DO NOTHING"), {"u": anna},
                )
            assert (await client.get("/admin/ai-providers")).json()[0]["unanswered"] == before + 1

            act_as(app, user_scope(anna))
            assert (await client.get("/me/ai-providers")).json() == [{
                "address": provider.address, "name": None, "purposes": ["search"], "agreed": None,
            }]
            wrong = await client.put(
                "/me/ai-providers", json={"answers": {planned.address: True}},
            )
            assert (wrong.status_code, wrong.json()["detail"]) == (409, "provider_changed")
            said = await client.put(
                "/me/ai-providers", json={"answers": {provider.address: False}},
            )
            assert said.json()[0]["agreed"] is False
            assert (await client.get("/admin/ai-providers")).status_code == 403

            act_as(app, user_scope(admin, is_admin=True))
            now = (await client.get("/admin/ai-providers")).json()
            assert now == [{
                "address": provider.address, "name": None, "purposes": ["search"],
                "unanswered": before,
            }]
            preview = (await client.post("/admin/ai-providers/preview", json={"changes": {
                "semantic": {"provider": "custom", "base_url": planned.base_url},
            }})).json()
            assert [(p["address"], p["unanswered"] > before) for p in preview] == [
                (planned.address, True),
            ]


async def test_somebody_in_custody_is_asked_once_they_have_a_device(world: _World) -> None:
    anna = await _person(world)

    async def add_way_in(kind: str) -> None:
        async with world.db.session() as session:
            await session.execute(
                text(
                    "INSERT INTO openers (id, user_id, kind, public, sealed, tag, held_secret) "
                    "VALUES (:i, :u, CAST(:k AS text), 'x', 'x', 'x', "
                    "CASE WHEN CAST(:k AS text) = 'custody' THEN CAST('x' AS bytea) END)"
                ),
                {"i": uuid.uuid4(), "u": anna, "k": kind},
            )

    await add_way_in("custody")
    assert "ai.example.org" in await agreements.agreed_by(world.db, anna)
    # An answer to one address, as the upgrade writes it, says nothing about another.
    await world.answer(anna, **{"other.example.org": True, "refused.example.org": False})
    agreed = await agreements.agreed_by(world.db, anna)
    assert "ai.example.org" in agreed and "refused.example.org" not in agreed
    await add_way_in("browser")
    assert "ai.example.org" not in await agreements.agreed_by(world.db, anna)
