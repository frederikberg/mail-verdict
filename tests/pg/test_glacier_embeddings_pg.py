"""
Semantic search over the glacier (design section 4.7): an embedding
whose hint is NULL because its message was glaciered is still found,
still counted reachable in coverage status, and a glacier row missing
a vector entirely still gets one enqueued and encoded -- from its own
stored subject/from/body, never a live `messages` row.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    AccountPrefs,
    GlacierMessage,
    MessageEmbedding,
)
from mail_verdict.database.repository import MessageRepository
from mail_verdict.embeddings.provider import EMBEDDING_DIMENSIONS, FakeEmbeddingProvider
from mail_verdict.embeddings.repository import EmbeddingRepository
from mail_verdict.embeddings.search import semantic_search
from mail_verdict.embeddings.vectors import pack
from mail_verdict.embeddings.worker import _handle_one
from mail_verdict.queue.work_queue import WorkQueue
from mail_verdict.search.client import MailFilter
from tests.helpers.auth import owner_scope
from tests.helpers.mail_rows import insert_row, msg_key_named
from tests.helpers.search_files import SearchFiles

pytestmark = pytest.mark.usefixtures("owner_keys")

_RAW_SOURCE = b"From: sender@example.com\r\nSubject: Test\r\n\r\nBody\r\n"


def _unique_model() -> str:
    return f"model-{uuid.uuid4().hex[:8]}"


async def _seed_account(session: AsyncSession) -> uuid.UUID:
    account_id = uuid.uuid4()
    await insert_row(
        session, Account, id=account_id, name=f"acct-{account_id}", imap_host="imap.example.com",
        imap_port=993, imap_user="user@example.com", imap_password="pw", is_active=False,
    )
    return account_id


async def _enable_glacier(session: AsyncSession, account_id: uuid.UUID) -> uuid.UUID:
    glacier_folder_id = uuid.uuid4()
    await insert_row(
        session, AccountPrefs, account_id=account_id, glacier_enabled=True,
        glacier_folder_id=glacier_folder_id,
    )
    return glacier_folder_id


async def _seed_glacier_message(
    session: AsyncSession, *, account_id: uuid.UUID, glacier_folder_id: uuid.UUID,
    subject: str = "Archived subject", body_text: str = "Archived body",
    received_at: datetime | None = None,
) -> tuple[uuid.UUID, str]:
    """Returns (glacier_id, msg_key)."""
    glacier_id = uuid.uuid4()
    msg_key = f"msg-{glacier_id}"
    await insert_row(
        session, GlacierMessage,
        id=glacier_id, account_id=account_id, folder_id=glacier_folder_id,
        thread_id=glacier_id, message_id=f"<{glacier_id}@example.com>",
        subject=subject, from_addr="sender@example.com", body_text=body_text,
        raw_source=_RAW_SOURCE, size_bytes=len(_RAW_SOURCE),
        received_at=received_at or datetime.now(timezone.utc), msg_key=msg_key,
        state="glaciered", visible_at=datetime.now(timezone.utc),
        glaciered_at=datetime.now(timezone.utc),
    )
    return glacier_id, msg_key


class _FakeSettings:
    def __init__(self, **overrides: object) -> None:
        self._values: dict[str, object] = {
            "content_chars": 2000, "provider": "fake", "batch_size": 10,
            "max_attempts": 5, "base_delay_seconds": 0.0, "max_delay_seconds": 0.0,
        }
        self._values.update(overrides)

    def get(self, category: str) -> dict[str, object]:
        return self._values

    def has_category(self, category: str) -> bool:
        return False


class _NullCircuit:
    async def record_success(self) -> None:
        return None

    async def record_unavailable(self, **kwargs: object) -> None:
        return None

    async def record_backoff(self, **kwargs: object) -> None:
        return None


async def _claim_one(db: DatabaseConnection, item_id: uuid.UUID) -> dict[str, object]:
    async with db.session() as session:
        result = await session.execute(
            text(
                "UPDATE message_embeddings SET status = 'claimed', claimed_by = 'w1', "
                "claimed_at = now(), lease_expires_at = now() + interval '30 seconds', "
                "attempts = attempts + 1 WHERE id = :id AND status = 'pending' RETURNING *"
            ),
            {"id": item_id},
        )
        row = result.mappings().one()
        return dict(row)


async def _embed(
    db: DatabaseConnection, account_id: uuid.UUID, msg_key: str, model: str,
) -> None:
    async with db.session() as session:
        await insert_row(
            session, MessageEmbedding, account_id=account_id, msg_key=msg_key, message_id=None,
            model=model, status="done", dimensions=EMBEDDING_DIMENSIONS,
            embedding=pack([0.99] + [0.01] * (EMBEDDING_DIMENSIONS - 1)),
        )


@pytest.mark.asyncio
async def test_semantic_search_finds_a_glaciered_message(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    """An embedding row whose hint is NULL because its message was glaciered is
    still found, by the message's own key, in the whole account and inside a
    window; also when its vector comes after it was indexed."""
    await search_files.embed_with(model := _unique_model())
    received = datetime(2026, 5, 1, tzinfo=timezone.utc)
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        glacier_folder_id = await _enable_glacier(session, account_id)
        glacier_id, msg_key = await _seed_glacier_message(
            session, account_id=account_id, glacier_folder_id=glacier_folder_id,
            received_at=received,
        )

    async def found(**narrowed: Any) -> list[tuple[uuid.UUID, bool]]:
        page = await semantic_search(
            migrated_db, owner_scope([account_id]), MailFilter(**narrowed), model=model, k=10,
            query_vector=[1.0] + [0.0] * (EMBEDDING_DIMENSIONS - 1),
        )
        return [(r.message.id, r.message.is_glacier) for r in page.hits]

    assert await found() == []
    await _embed(migrated_db, account_id, msg_key, model)

    assert await found() == [(glacier_id, True)]
    assert await found(
        received_after=received - timedelta(days=1), received_before=received + timedelta(days=1),
    ) == [(glacier_id, True)]
    assert await found(received_after=received + timedelta(days=1)) == []


@pytest.mark.asyncio
async def test_status_counts_a_null_hint_glacier_row_as_reachable(
    migrated_db: DatabaseConnection,
) -> None:
    model = _unique_model()
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        glacier_folder_id = await _enable_glacier(session, account_id)
        _glacier_id, msg_key = await _seed_glacier_message(
            session, account_id=account_id, glacier_folder_id=glacier_folder_id,
        )
        await session.commit()

    await _embed(migrated_db, account_id, msg_key, model)

    embedding_repo = EmbeddingRepository(migrated_db)
    status = await embedding_repo.status(model=model, account_ids=[account_id])
    assert status.encoded == 1
    assert status.reachable == 1
    assert status.unreachable == 0
    assert status.in_scope == 1


@pytest.mark.asyncio
async def test_enqueue_missing_batch_enqueues_a_visible_glacier_row(
    migrated_db: DatabaseConnection,
) -> None:
    model = _unique_model()
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        glacier_folder_id = await _enable_glacier(session, account_id)
        _glacier_id, msg_key = await _seed_glacier_message(
            session, account_id=account_id, glacier_folder_id=glacier_folder_id,
        )
        await session.commit()

    embedding_repo = EmbeddingRepository(migrated_db)
    seen, inserted = await embedding_repo.enqueue_missing_batch(
        model=model, batch_size=50, account_ids=[account_id],
    )
    assert seen == 1
    assert inserted == 1

    async with migrated_db.session() as session:
        row = (
            await session.execute(
                text(
                    "SELECT message_id, status FROM message_embeddings "
                    "WHERE account_id = :account_id AND msg_key = :msg_key AND model = :model"
                ),
                {
                    "account_id": account_id, "model": model,
                    "msg_key": msg_key_named(account_id, msg_key),
                },
            )
        ).mappings().one()
    assert row["message_id"] is None
    assert row["status"] == "pending"


@pytest.mark.asyncio
async def test_worker_embeds_a_glaciered_message_from_its_own_stored_fields(
    migrated_db: DatabaseConnection,
) -> None:
    """The full path: enqueue a visible glacier row, claim it, run the
    worker's own _handle_one -- content comes from the glacier row's
    stored subject/body, never a `messages` row (there is none)."""
    model = _unique_model()
    async with migrated_db.session() as session:
        account_id = await _seed_account(session)
        glacier_folder_id = await _enable_glacier(session, account_id)
        glacier_id, msg_key = await _seed_glacier_message(
            session, account_id=account_id, glacier_folder_id=glacier_folder_id,
            subject="Findable glacier subject", body_text="Findable glacier body",
        )
        await session.commit()

    embedding_repo = EmbeddingRepository(migrated_db)
    message_repo = MessageRepository(migrated_db)
    await embedding_repo.enqueue_missing_batch(model=model, batch_size=50, account_ids=[account_id])

    async with migrated_db.session() as session:
        item_id = (
            await session.execute(
                text(
                    "SELECT id FROM message_embeddings "
                    "WHERE account_id = :account_id AND msg_key = :msg_key"
                ),
                {"account_id": account_id, "msg_key": msg_key_named(account_id, msg_key)},
            )
        ).scalar_one()
    claimed = await _claim_one(migrated_db, item_id)

    work_queue = WorkQueue(migrated_db, MessageEmbedding.__table__)

    import mail_verdict.embeddings.worker as worker_module

    original_resolve = worker_module.resolve_embedding_provider_for_model
    worker_module.resolve_embedding_provider_for_model = lambda *a, **k: FakeEmbeddingProvider()  # type: ignore[assignment]
    try:
        await _handle_one(
            claimed, "w1", work_queue, embedding_repo, message_repo,
            cred_repo=None, settings_service=_FakeSettings(),  # type: ignore[arg-type]
            circuit=_NullCircuit(), db=migrated_db,  # type: ignore[arg-type]
        )
    finally:
        worker_module.resolve_embedding_provider_for_model = original_resolve

    async with migrated_db.session() as session:
        final = (
            await session.execute(
                text("SELECT status, embedding, message_id FROM message_embeddings WHERE id = :id"),
                {"id": item_id},
            )
        ).mappings().one()
    assert final["status"] == "done"
    assert final["embedding"] is not None
    assert final["message_id"] is None

    status = await embedding_repo.status(model=model, account_ids=[account_id])
    assert status.reachable == 1
    assert status.unreachable == 0
