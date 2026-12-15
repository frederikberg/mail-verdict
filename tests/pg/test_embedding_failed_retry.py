"""
Failed embeddings heal themselves: a failed row is put back in the queue
after its wait, embeds once the cause is gone, and is skipped, with its
last error as the reason, when it keeps failing through every round.
"""

from __future__ import annotations

import itertools
import uuid
from datetime import datetime as dt
from datetime import timezone

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import mail_verdict.embeddings.worker as worker_module
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import MessageEmbedding
from mail_verdict.database.repository import MessageRepository
from mail_verdict.embeddings.provider import FakeEmbeddingProvider
from mail_verdict.embeddings.repository import EmbeddingRepository
from mail_verdict.embeddings.worker import _handle_one, heal_failed
from mail_verdict.queue.circuit import CircuitBreaker
from mail_verdict.queue.work_queue import WorkQueue
from mail_verdict.settings.defaults import SETTING_DEFAULTS

_imap_uid_counter = itertools.count(10_000)


class _Settings:
    """Fixed semantic settings; the row-level retry is out of the way
    (one attempt) so a provider error goes straight to 'failed'."""

    def get(self, category: str) -> dict[str, object]:
        return {
            "content_chars": 2000, "provider": "fake", "max_attempts": 1,
            "base_delay_seconds": 0.0, "max_delay_seconds": 0.0,
        }

    def has_category(self, category: str) -> bool:
        return False


class _RefusesEveryText(FakeEmbeddingProvider):
    async def embed_batch(self, texts: list[str], *, model: str) -> list[list[float]]:
        raise ValueError("provider says no")


async def _seed_row(db: DatabaseConnection) -> tuple[uuid.UUID, uuid.UUID, str]:
    """One in-scope message with its pending embedding row, under a model of
    its own; returns (account id, row id, model)."""
    model = f"model-{uuid.uuid4().hex[:8]}"
    account_id, folder_id, mail_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with db.session() as session:
        await _insert_message(session, account_id, folder_id, mail_id)
    await EmbeddingRepository(db).enqueue_missing_batch(
        model=model, batch_size=50, account_id=account_id,
    )
    async with db.session() as session:
        item_id = (await session.execute(
            text("SELECT id FROM message_embeddings WHERE model = :m AND account_id = :a"),
            {"m": model, "a": account_id},
        )).scalar_one()
    return account_id, item_id, model


async def _insert_message(
    session: AsyncSession, account_id: uuid.UUID, folder_id: uuid.UUID, mail_id: uuid.UUID,
) -> None:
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


async def _process(
    db: DatabaseConnection, item_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch,
    *, provider: FakeEmbeddingProvider,
) -> None:
    """Claim the row and run the worker body on it with `provider`."""
    monkeypatch.setattr(
        worker_module, "resolve_embedding_provider_for_model", lambda *a, **k: provider,
    )
    async with db.session() as session:
        claimed = (await session.execute(
            text(
                "UPDATE message_embeddings SET status = 'claimed', claimed_by = 'w1', "
                "claimed_at = now(), lease_expires_at = now() + interval '30 seconds', "
                "attempts = attempts + 1 WHERE id = :id AND status = 'pending' RETURNING *"
            ),
            {"id": item_id},
        )).mappings().one()
    await _handle_one(
        dict(claimed), "w1", WorkQueue(db, MessageEmbedding.__table__),  # type: ignore[arg-type]
        EmbeddingRepository(db), MessageRepository(db),
        None, _Settings(), CircuitBreaker(db, f"p-{uuid.uuid4().hex[:8]}"), db,  # type: ignore[arg-type]
    )


async def _row(db: DatabaseConnection, item_id: uuid.UUID) -> dict[str, object]:
    async with db.session() as session:
        return dict((await session.execute(
            text(
                "SELECT status, attempts, retry_rounds, last_error "
                "FROM message_embeddings WHERE id = :id"
            ),
            {"id": item_id},
        )).mappings().one())


@pytest.mark.asyncio
async def test_a_row_that_keeps_failing_is_retried_in_rounds_then_skipped(
    migrated_db: DatabaseConnection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = EmbeddingRepository(migrated_db)
    account_id, item_id, model = await _seed_row(migrated_db)
    heal = {"model": model, "max_rounds": 2, "base_seconds": 0.0, "cap_seconds": 0.0}

    for expected_rounds in (1, 2):
        await _process(migrated_db, item_id, monkeypatch, provider=_RefusesEveryText())
        assert (await _row(migrated_db, item_id))["status"] == "failed"
        assert await repo.requeue_failed(**heal) == (1, 0)
        row = await _row(migrated_db, item_id)
        assert (row["status"], row["retry_rounds"], row["attempts"]) == (
            "pending", expected_rounds, 0,
        )

    await _process(migrated_db, item_id, monkeypatch, provider=_RefusesEveryText())
    assert await repo.requeue_failed(**heal) == (0, 1)
    row = await _row(migrated_db, item_id)
    assert row["status"] == "skipped"
    assert row["last_error"] == "provider says no"

    status = await repo.status(model=model, account_id=account_id)
    assert (status.failed, status.skipped, status.outstanding) == (0, 1, 0)
    assert await repo.requeue_failed(**heal) == (0, 0)


@pytest.mark.asyncio
async def test_the_reconciler_heals_with_the_semantic_settings(
    migrated_db: DatabaseConnection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, item_id, model = await _seed_row(migrated_db)
    await _process(migrated_db, item_id, monkeypatch, provider=_RefusesEveryText())
    settings = {
        **SETTING_DEFAULTS["semantic"], "failed_retry_rounds": 1, "failed_retry_base_seconds": 0,
    }

    await heal_failed(EmbeddingRepository(migrated_db), settings, model)
    assert (await _row(migrated_db, item_id))["status"] == "pending"
    await _process(migrated_db, item_id, monkeypatch, provider=_RefusesEveryText())
    await heal_failed(EmbeddingRepository(migrated_db), settings, model)

    assert (await _row(migrated_db, item_id))["status"] == "skipped"


@pytest.mark.asyncio
async def test_a_failed_row_embeds_once_the_cause_is_gone(
    migrated_db: DatabaseConnection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = EmbeddingRepository(migrated_db)
    _, item_id, model = await _seed_row(migrated_db)

    await _process(migrated_db, item_id, monkeypatch, provider=_RefusesEveryText())
    assert await repo.requeue_failed(
        model=model, max_rounds=3, base_seconds=0.0, cap_seconds=0.0,
    ) == (1, 0)
    await _process(migrated_db, item_id, monkeypatch, provider=FakeEmbeddingProvider())

    assert (await _row(migrated_db, item_id))["status"] == "done"


@pytest.mark.asyncio
async def test_a_failed_row_waits_before_its_next_round(
    migrated_db: DatabaseConnection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = EmbeddingRepository(migrated_db)
    _, item_id, model = await _seed_row(migrated_db)
    await _process(migrated_db, item_id, monkeypatch, provider=_RefusesEveryText())

    assert await repo.requeue_failed(
        model=model, max_rounds=3, base_seconds=3600.0, cap_seconds=86400.0,
    ) == (0, 0)
    assert (await _row(migrated_db, item_id))["status"] == "failed"

    # The wait is counted from the failure: the same row, failed an hour and
    # a bit ago, is due; at its second round the wait has doubled.
    async with migrated_db.session() as session:
        await session.execute(
            text("UPDATE message_embeddings SET updated_at = now() - interval '61 minutes' "
                 "WHERE id = :id"),
            {"id": item_id},
        )
    assert await repo.requeue_failed(
        model=model, max_rounds=3, base_seconds=3600.0, cap_seconds=86400.0,
    ) == (1, 0)
    await _process(migrated_db, item_id, monkeypatch, provider=_RefusesEveryText())
    async with migrated_db.session() as session:
        await session.execute(
            text("UPDATE message_embeddings SET updated_at = now() - interval '61 minutes' "
                 "WHERE id = :id"),
            {"id": item_id},
        )
    assert await repo.requeue_failed(
        model=model, max_rounds=3, base_seconds=3600.0, cap_seconds=86400.0,
    ) == (0, 0)


@pytest.mark.asyncio
async def test_a_row_whose_message_is_gone_is_skipped_at_once(
    migrated_db: DatabaseConnection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = EmbeddingRepository(migrated_db)
    account_id, item_id, model = await _seed_row(migrated_db)
    async with migrated_db.session() as session:
        await session.execute(
            text("UPDATE message_embeddings SET message_id = :m WHERE id = :id"),
            {"m": uuid.uuid4(), "id": item_id},
        )

    await _process(migrated_db, item_id, monkeypatch, provider=FakeEmbeddingProvider())

    row = await _row(migrated_db, item_id)
    assert (row["status"], row["last_error"]) == ("skipped", "message no longer exists")
    assert (await repo.status(model=model, account_id=account_id)).failed == 0


@pytest.mark.asyncio
async def test_the_manual_refill_revives_failed_and_skipped_rows(
    migrated_db: DatabaseConnection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = EmbeddingRepository(migrated_db)
    account_id, item_id, model = await _seed_row(migrated_db)
    await _process(migrated_db, item_id, monkeypatch, provider=_RefusesEveryText())
    await repo.requeue_failed(model=model, max_rounds=0, base_seconds=0.0, cap_seconds=0.0)
    assert (await _row(migrated_db, item_id))["status"] == "skipped"

    assert await repo.revive_failed(model=model, account_id=account_id) == 1

    row = await _row(migrated_db, item_id)
    assert (row["status"], row["attempts"], row["retry_rounds"]) == ("pending", 0, 0)


@pytest.mark.asyncio
async def test_a_row_skipped_for_failing_gets_fresh_rounds_after_its_wait(
    migrated_db: DatabaseConnection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = EmbeddingRepository(migrated_db)
    _, item_id, model = await _seed_row(migrated_db)
    await _process(migrated_db, item_id, monkeypatch, provider=_RefusesEveryText())
    await repo.requeue_failed(model=model, max_rounds=0, base_seconds=0.0, cap_seconds=0.0)
    assert (await _row(migrated_db, item_id))["status"] == "skipped"
    week = {"model": model, "max_rounds": 0, "after_seconds": 604800.0}

    assert await repo.revive_skipped(**week) == 0
    assert (await _row(migrated_db, item_id))["status"] == "skipped"

    async with migrated_db.session() as session:
        await session.execute(
            text("UPDATE message_embeddings SET updated_at = now() - interval '8 days' "
                 "WHERE id = :id"),
            {"id": item_id},
        )
    assert await repo.revive_skipped(**week) == 1
    row = await _row(migrated_db, item_id)
    assert (row["status"], row["attempts"], row["retry_rounds"]) == ("pending", 0, 0)


@pytest.mark.asyncio
async def test_a_row_whose_message_is_gone_stays_skipped(
    migrated_db: DatabaseConnection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = EmbeddingRepository(migrated_db)
    _, item_id, model = await _seed_row(migrated_db)
    async with migrated_db.session() as session:
        await session.execute(
            text("UPDATE message_embeddings SET message_id = :m WHERE id = :id"),
            {"m": uuid.uuid4(), "id": item_id},
        )
    await _process(migrated_db, item_id, monkeypatch, provider=FakeEmbeddingProvider())
    async with migrated_db.session() as session:
        await session.execute(
            text("UPDATE message_embeddings SET updated_at = now() - interval '8 days' "
                 "WHERE id = :id"),
            {"id": item_id},
        )

    assert await repo.revive_skipped(model=model, max_rounds=8, after_seconds=604800.0) == 0
    assert (await _row(migrated_db, item_id))["status"] == "skipped"
