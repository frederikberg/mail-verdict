"""
The embedding worker's circuit-breaker wiring: the breaker QueueManager
reports for the "embeddings" queue is the same one _handle_one actually
writes to, a suspended breaker recovers once the worker loop wins a probe,
and a persistently retryable failure reaches a terminal state instead of
retrying forever.
"""

from __future__ import annotations

import asyncio
import itertools
import types
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime as dt
from datetime import timedelta, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import MessageEmbedding
from mail_verdict.database.repository import MessageRepository
from mail_verdict.embeddings.provider import FakeEmbeddingProvider
from mail_verdict.embeddings.repository import EmbeddingRepository
from mail_verdict.embeddings.worker import (
    QUEUE_NAME,
    _handle_one,
    _run_worker,
    register_embeddings,
)
from mail_verdict.queue.circuit import CircuitBreaker, CircuitState
from mail_verdict.queue.manager import QueueManager
from mail_verdict.queue.work_queue import WorkQueue
from mail_verdict.settings.service import SettingsService

_imap_uid_counter = itertools.count(1)


def _unique_model() -> str:
    """migrated_db is shared across the file's tests -- see
    tests/pg/test_message_embeddings.py's identical helper for why."""
    return f"model-{uuid.uuid4().hex[:8]}"


@asynccontextmanager
async def _other_rows_parked(db: DatabaseConnection, model: str) -> AsyncIterator[None]:
    """
    Rows of other models left pending or claimed, made not due while the
    block runs and put back after. The worker loop claims any due row of the
    table, and migrated_db is shared by every module of the invocation: a
    row another module left pending (test_message_embeddings.py leaves
    some), or claimed under a lease the test's own reclaim pass returns to
    pending, would reach this test's provider, as an extra call and seconds
    of delay.
    """
    async with db.session() as session:
        parked = (await session.execute(
            text(
                "UPDATE message_embeddings e SET next_attempt_at = 'infinity' "
                "FROM (SELECT id, next_attempt_at FROM message_embeddings "
                "      WHERE status IN ('pending', 'claimed') AND model != :m FOR UPDATE) old "
                "WHERE e.id = old.id RETURNING e.id, old.next_attempt_at"
            ),
            {"m": model},
        )).all()
    try:
        yield
    finally:
        async with db.session() as session:
            await session.execute(
                text(
                    "UPDATE message_embeddings e SET next_attempt_at = v.due "
                    "FROM unnest(CAST(:ids AS uuid[]), CAST(:due AS timestamptz[])) AS v(id, due) "
                    "WHERE e.id = v.id AND e.next_attempt_at = 'infinity'"
                ),
                {"ids": [r.id for r in parked], "due": [r.next_attempt_at for r in parked]},
            )


async def _seed_account_and_folder(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID]:
    account_id = uuid.uuid4()
    folder_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO accounts (id, name, imap_host, imap_port, imap_user, imap_password) "
            "VALUES (:id, :name, 'imap.example.com', 993, 'user@example.com', "
            "'\\x00' || convert_to('pw', 'UTF8'))"
        ),
        {"id": account_id, "name": f"acct-{account_id}"},
    )
    await session.execute(
        text(
            "INSERT INTO folders (id, account_id, imap_name, initial_sync_done) "
            "VALUES (:id, :account_id, 'INBOX', true)"
        ),
        {"id": folder_id, "account_id": account_id},
    )
    return account_id, folder_id


async def _seed_message(
    session: AsyncSession, *, account_id: uuid.UUID, folder_id: uuid.UUID,
) -> uuid.UUID:
    mail_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO messages "
            "(id, account_id, folder_id, imap_uid, thread_id, message_id, from_addr, "
            "subject, body_text, received_at, size_bytes) "
            "VALUES (:id, :account_id, :folder_id, :imap_uid, :thread_id, :message_id, "
            "'sender@example.com', 'Hello', 'Body.', :received_at, 1024)"
        ),
        {
            "id": mail_id, "account_id": account_id, "folder_id": folder_id,
            "imap_uid": next(_imap_uid_counter), "thread_id": uuid.uuid4(),
            "message_id": f"<{uuid.uuid4()}@example.com>",
            "received_at": dt(2026, 1, 1, tzinfo=timezone.utc),
        },
    )
    return mail_id


async def _settings(db: DatabaseConnection) -> SettingsService:
    service = SettingsService(db)
    await service.load()
    return service


class _FakeSettings:
    """A minimal settings_service stand-in -- .load() is never needed
    since every value is fixed rather than read from the database."""

    def __init__(self, **overrides: object) -> None:
        self._values: dict[str, object] = {
            "content_chars": 2000, "provider": "fake", "batch_size": 10,
            "max_attempts": 2, "base_delay_seconds": 0.0, "max_delay_seconds": 0.0,
        }
        self._values.update(overrides)

    def get(self, category: str) -> dict[str, object]:
        return self._values

    def has_category(self, category: str) -> bool:
        return False


async def _claim_specific(
    db: DatabaseConnection, item_id: uuid.UUID, *, worker_id: str, lease_seconds: float = 30,
) -> dict[str, object]:
    """Claim exactly one row by id, mirroring WorkQueue.claim_batch's own
    UPDATE -- used instead of a batch claim so a test proving repeated
    claim/retry cycles for one row is never at the mercy of migrated_db's
    other, unrelated pending rows sorting ahead of it."""
    async with db.session() as session:
        result = await session.execute(
            text(
                "UPDATE message_embeddings SET status = 'claimed', claimed_by = :worker_id, "
                "claimed_at = now(), "
                "lease_expires_at = now() + make_interval(secs => :lease_seconds), "
                "attempts = attempts + 1 "
                "WHERE id = :id AND status = 'pending' "
                "RETURNING *"
            ),
            {"id": item_id, "worker_id": worker_id, "lease_seconds": lease_seconds},
        )
        return dict(result.mappings().one())


class _AlwaysConnectionError(FakeEmbeddingProvider):
    """Raises an exception named like openai's APIConnectionError on every
    call -- _is_retryable matches by class name alone (see
    embeddings/worker.py), so this need not import the real SDK type."""

    async def embed_batch(self, texts: list[str], *, model: str) -> list[list[float]]:
        raise APIConnectionError("connection dropped")


class APIConnectionError(Exception):
    pass


class _AlwaysRateLimitedWithHeader(FakeEmbeddingProvider):
    """Raises a RateLimitError-shaped exception carrying a real
    Retry-After header, like openai.RateLimitError's own `.response`
    attribute -- proves _handle_one reads it rather than backing off a
    blind 30s guess (core/structured_llm.py's retry_after_from_exception)."""

    async def embed_batch(self, texts: list[str], *, model: str) -> list[list[float]]:
        exc = RateLimitError("429")
        response = types.SimpleNamespace(headers={"retry-after": "7"})
        exc.response = response  # type: ignore[attr-defined]
        raise exc


class RateLimitError(Exception):
    pass


class _SlowFakeProvider(FakeEmbeddingProvider):
    """Succeeds like FakeEmbeddingProvider, but only after a delay --
    stands in for a provider call slower than a short lease, and records
    every text it was asked to embed so a test can catch the same message
    being sent twice."""

    def __init__(self, delay_seconds: float) -> None:
        self._delay_seconds = delay_seconds
        self.calls: list[str] = []

    async def embed_batch(self, texts: list[str], *, model: str) -> list[list[float]]:
        self.calls.extend(texts)
        await asyncio.sleep(self._delay_seconds)
        return await super().embed_batch(texts, model=model)


@pytest.mark.asyncio
async def test_registered_circuit_name_matches_the_provider_setting(
    migrated_db: DatabaseConnection,
) -> None:
    """QueueManager.register's circuit_name is a callable resolving
    settings.semantic.provider, not a fixed name -- it must be the same
    breaker _handle_one's CircuitBreaker actually writes to, or the
    observability surface reports one nobody ever trips while the real
    one goes unseen -- checked by moving it between two values this test
    controls, since migrated_db's settings row is shared across the whole
    pg session and another test may already have changed the "default"."""
    queue_manager = QueueManager(migrated_db)
    settings_service = await _settings(migrated_db)

    register_embeddings(
        queue_manager, migrated_db, cred_repo=None,  # type: ignore[arg-type]
        settings_service=settings_service,
    )

    await settings_service.update("semantic", {"provider": "openai"})
    summary = await queue_manager.summary(QUEUE_NAME)
    assert summary.circuit.name == "openai:semantic"

    await settings_service.update("semantic", {"provider": "custom"})
    summary = await queue_manager.summary(QUEUE_NAME)
    assert summary.circuit.name == "custom:semantic"


@pytest.mark.asyncio
async def test_suspended_worker_loop_recovers_once_it_wins_a_probe(
    migrated_db: DatabaseConnection,
) -> None:
    """The fresh-install reproduction: a breaker suspended (no key
    configured) that nothing ever probes stays suspended forever, even
    after the key is fixed. The worker loop must call try_probe itself."""
    # _run_worker builds its own CircuitBreaker(db, f"{provider_name}:semantic")
    # fresh every iteration from settings.semantic.provider -- this must be
    # the same name the pre-suspended breaker below uses, for this to be a
    # reproduction of a breaker nothing ever probes.
    circuit_name = f"provider-{uuid.uuid4().hex[:8]}"
    circuit = CircuitBreaker(migrated_db, f"{circuit_name}:semantic")
    await circuit.record_unavailable(
        reason="no key configured", probe_interval=timedelta(seconds=0),
    )
    assert await circuit.is_available() is False

    model = _unique_model()
    embedding_repo = EmbeddingRepository(migrated_db)
    message_repo = MessageRepository(migrated_db)
    async with migrated_db.session() as session:
        account_id, folder_id = await _seed_account_and_folder(session)
        await _seed_message(session, account_id=account_id, folder_id=folder_id)
        await session.commit()
    await embedding_repo.enqueue_missing_batch(model=model, batch_size=50, account_id=account_id)

    async def _unused_worker_body(worker_id: str, stop_event: asyncio.Event) -> None:
        """Never actually run -- _run_worker is driven directly below,
        never through the supervisor this would be registered for."""
        return None

    queue_manager = QueueManager(migrated_db)
    queue_manager.register(
        QUEUE_NAME, MessageEmbedding.__table__, _unused_worker_body, circuit_name=circuit_name,
    )

    import mail_verdict.embeddings.worker as worker_module

    original_resolve = worker_module.resolve_embedding_provider_for_model
    worker_module.resolve_embedding_provider_for_model = lambda *a, **k: FakeEmbeddingProvider()  # type: ignore[assignment]

    stop_event = asyncio.Event()
    async with _other_rows_parked(migrated_db, model):
        loop_task = asyncio.create_task(
            _run_worker(
                queue_manager, "recovery-worker", stop_event, migrated_db, embedding_repo,
                message_repo, cred_repo=None,  # type: ignore[arg-type]
                settings_service=_FakeSettings(provider=circuit_name),
            )
        )
        try:
            async def _done() -> bool:
                async with migrated_db.session() as session:
                    status = (
                        await session.execute(
                            text(
                                "SELECT status FROM message_embeddings "
                                "WHERE account_id = :a AND model = :m"
                            ),
                            {"a": account_id, "m": model},
                        )
                    ).scalar_one()
                return status == "done"

            deadline = asyncio.get_event_loop().time() + 5.0
            while asyncio.get_event_loop().time() < deadline:
                if await _done():
                    break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError(
                    "embedding never reached 'done' -- the probe never recovered it"
                )
        finally:
            stop_event.set()
            await asyncio.wait_for(loop_task, timeout=5.0)
            worker_module.resolve_embedding_provider_for_model = original_resolve

    status = await circuit.status()
    assert status.state == CircuitState.CLOSED


@pytest.mark.asyncio
async def test_a_persistently_retryable_failure_reaches_a_dead_letter(
    migrated_db: DatabaseConnection,
) -> None:
    """A connection-drop-shaped failure that recurs for one payload must
    reach 'failed' once it exceeds max_attempts, unlike a shared-resource
    throttle (RateLimitError), which is never capped."""
    embedding_repo = EmbeddingRepository(migrated_db)
    message_repo = MessageRepository(migrated_db)
    model = _unique_model()
    async with migrated_db.session() as session:
        account_id, folder_id = await _seed_account_and_folder(session)
        await _seed_message(session, account_id=account_id, folder_id=folder_id)
        await session.commit()
    await embedding_repo.enqueue_missing_batch(model=model, batch_size=50, account_id=account_id)

    async with migrated_db.session() as session:
        item_id = (
            await session.execute(
                text(
                    "SELECT id FROM message_embeddings WHERE model = :m AND account_id = :a"
                ),
                {"m": model, "a": account_id},
            )
        ).scalar_one()

    work_queue = WorkQueue(migrated_db, MessageEmbedding.__table__)
    circuit = CircuitBreaker(migrated_db, f"provider-{uuid.uuid4().hex[:8]}")
    settings_service = _FakeSettings(max_attempts=2)

    import mail_verdict.embeddings.worker as worker_module

    original_resolve = worker_module.resolve_embedding_provider_for_model
    worker_module.resolve_embedding_provider_for_model = lambda *a, **k: _AlwaysConnectionError()  # type: ignore[assignment]
    try:
        # max_attempts=2: the first claim (attempts=1) is still under the
        # cap and requeues; the second (attempts=2) reaches it and fails.
        first = await _claim_specific(migrated_db, item_id, worker_id="w1")
        assert first["attempts"] == 1
        await _handle_one(
            first, "w1", work_queue, embedding_repo, message_repo,
            cred_repo=None, settings_service=settings_service, circuit=circuit,  # type: ignore[arg-type]
            db=migrated_db,
        )

        async with migrated_db.session() as session:
            mid = (
                await session.execute(
                    text("SELECT status, attempts FROM message_embeddings WHERE id = :id"),
                    {"id": item_id},
                )
            ).one()
        assert mid.status == "pending"  # requeued, not yet at the cap
        assert mid.attempts == 1

        second = await _claim_specific(migrated_db, item_id, worker_id="w1")
        assert second["attempts"] == 2
        await _handle_one(
            second, "w1", work_queue, embedding_repo, message_repo,
            cred_repo=None, settings_service=settings_service, circuit=circuit,  # type: ignore[arg-type]
            db=migrated_db,
        )
    finally:
        worker_module.resolve_embedding_provider_for_model = original_resolve

    async with migrated_db.session() as session:
        final = (
            await session.execute(
                text("SELECT status FROM message_embeddings WHERE id = :id"), {"id": item_id},
            )
        ).one()
    assert final.status == "failed"


@pytest.mark.asyncio
async def test_a_slow_item_is_never_reclaimed_out_from_under_a_still_running_worker(
    migrated_db: DatabaseConnection,
) -> None:
    """One worker, several pending rows, and a provider call slower than
    the lease -- the exact reproduction: a batch claimed under one lease
    and processed serially must not leave the rows still waiting their
    turn to be reclaimed (and re-billed) while the worker that claimed
    them is still very much alive and working through the rest.

    Runs the reconciliation timer's own reclaim query on a tight poll
    alongside the worker loop, standing in for queue/manager.py's shared
    reclaim timer firing mid-run in production.
    """
    model = _unique_model()
    embedding_repo = EmbeddingRepository(migrated_db)
    message_repo = MessageRepository(migrated_db)
    async with migrated_db.session() as session:
        account_id, folder_id = await _seed_account_and_folder(session)
        for _ in range(3):
            await _seed_message(session, account_id=account_id, folder_id=folder_id)
        await session.commit()
    await embedding_repo.enqueue_missing_batch(model=model, batch_size=50, account_id=account_id)

    async def _unused_worker_body(worker_id: str, stop_event: asyncio.Event) -> None:
        return None

    queue_manager = QueueManager(migrated_db)
    queue_manager.register(
        QUEUE_NAME, MessageEmbedding.__table__, _unused_worker_body, circuit_name="fake",
    )
    work_queue = queue_manager.work_queue(QUEUE_NAME)

    import mail_verdict.embeddings.worker as worker_module

    provider = _SlowFakeProvider(delay_seconds=0.6)
    original_resolve = worker_module.resolve_embedding_provider_for_model
    original_lease = worker_module.LEASE_SECONDS
    worker_module.resolve_embedding_provider_for_model = lambda *a, **k: provider  # type: ignore[assignment]
    # A lease this short against a 0.6s-per-item provider is what puts
    # rows still waiting their turn on an already-expired lease --
    # matches the review's own numbers (per-item time exceeding
    # lease_seconds / batch_size).
    worker_module.LEASE_SECONDS = 1.0

    stop_event = asyncio.Event()
    async with _other_rows_parked(migrated_db, model):
        loop_task = asyncio.create_task(
            _run_worker(
                queue_manager, "w1", stop_event, migrated_db, embedding_repo, message_repo,
                cred_repo=None, settings_service=_FakeSettings(),  # type: ignore[arg-type]
            )
        )
        try:
            deadline = asyncio.get_event_loop().time() + 6.0
            while asyncio.get_event_loop().time() < deadline:
                # The reconciliation timer's own query (queue/manager.py's
                # _reclaim_all), run here directly rather than through a real
                # timer so the test controls its cadence precisely.
                await work_queue.reclaim_expired()
                async with migrated_db.session() as session:
                    remaining = (
                        await session.execute(
                            text(
                                "SELECT count(*) FROM message_embeddings "
                                "WHERE account_id = :a AND model = :m AND status != 'done'"
                            ),
                            {"a": account_id, "m": model},
                        )
                    ).scalar_one()
                if remaining == 0:
                    break
                await asyncio.sleep(0.1)
            else:
                raise AssertionError("not every embedding reached 'done' within the deadline")
        finally:
            stop_event.set()
            await asyncio.wait_for(loop_task, timeout=5.0)
            worker_module.resolve_embedding_provider_for_model = original_resolve
            worker_module.LEASE_SECONDS = original_lease

    # Every message embedded exactly once -- a reclaimed-and-re-run row
    # would call the provider a second time. (All three share the same
    # text, so this counts calls rather than distinct payloads.)
    assert len(provider.calls) == 3

    async with migrated_db.session() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT status, attempts FROM message_embeddings "
                    "WHERE account_id = :a AND model = :m"
                ),
                {"a": account_id, "m": model},
            )
        ).all()
    assert len(rows) == 3
    for row in rows:
        assert row.status == "done"
        # A row reclaimed mid-flight and re-claimed by the same worker is
        # claimed (and billed) twice, but only ever charged one attempt at
        # a time -- attempts == 1 is what a clean, single pass leaves
        # behind; a duplicated run also leaves this at 1 despite having
        # embedded the message twice, which is exactly why the call count
        # above, not this, is the assertion that actually catches it.
        assert row.attempts == 1


@pytest.mark.asyncio
async def test_a_rate_limit_backs_off_by_the_providers_own_retry_after(
    migrated_db: DatabaseConnection,
) -> None:
    """A 429 is refunded uncapped (never counted against attempts) and
    backs off the circuit by whatever the provider's own Retry-After
    header asked for -- not a blind 30s guess."""
    embedding_repo = EmbeddingRepository(migrated_db)
    message_repo = MessageRepository(migrated_db)
    model = _unique_model()
    async with migrated_db.session() as session:
        account_id, folder_id = await _seed_account_and_folder(session)
        await _seed_message(session, account_id=account_id, folder_id=folder_id)
        await session.commit()
    await embedding_repo.enqueue_missing_batch(model=model, batch_size=50, account_id=account_id)

    work_queue = WorkQueue(migrated_db, MessageEmbedding.__table__)
    circuit_name = f"provider-{uuid.uuid4().hex[:8]}"
    circuit = CircuitBreaker(migrated_db, circuit_name)
    settings_service = _FakeSettings()

    pending_ids = await _all_pending(migrated_db, model)
    row = await _claim_specific(migrated_db, next(iter(pending_ids)), worker_id="w1")
    import mail_verdict.embeddings.worker as worker_module

    original_resolve = worker_module.resolve_embedding_provider_for_model
    worker_module.resolve_embedding_provider_for_model = (  # type: ignore[assignment]
        lambda *a, **k: _AlwaysRateLimitedWithHeader()
    )
    try:
        await _handle_one(
            row, "w1", work_queue, embedding_repo, message_repo,
            cred_repo=None, settings_service=settings_service, circuit=circuit,  # type: ignore[arg-type]
            db=migrated_db,
        )
    finally:
        worker_module.resolve_embedding_provider_for_model = original_resolve

    async with migrated_db.session() as session:
        mid = (
            await session.execute(
                text("SELECT status, attempts FROM message_embeddings WHERE id = :id"),
                {"id": row["id"]},
            )
        ).one()
    # Refunded, uncapped -- release_untouched puts the claim itself back,
    # so attempts reads 0 again, never counted against the row the way a
    # persistently-retryable failure is (see _retry_or_fail's own test above).
    assert mid.status == "pending"
    assert mid.attempts == 0

    status = await circuit.status()
    assert status.state == CircuitState.OPEN
    assert status.retry_after is not None
    remaining = (status.retry_after - dt.now(timezone.utc)).total_seconds()
    # The header said 7 seconds; a hardcoded 30s default would fail this.
    assert 0 < remaining <= 7.5


async def _all_pending(db: DatabaseConnection, model: str) -> set[uuid.UUID]:
    async with db.session() as session:
        result = await session.execute(
            text("SELECT id FROM message_embeddings WHERE model = :m AND status = 'pending'"),
            {"m": model},
        )
        return {row[0] for row in result.all()}
