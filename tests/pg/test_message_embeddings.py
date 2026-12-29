"""
message_embeddings: the self-advancing backfill
predicate, coverage status, semantic search ordering, and the worker's
read -> embed -> write path against a real Postgres.
"""

from __future__ import annotations

import itertools
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import apsw
import numpy as np
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    Folder,
    Message,
    MessageEmbedding,
)
from mail_verdict.database.repository import MessageRepository
from mail_verdict.embeddings.provider import EMBEDDING_DIMENSIONS, FakeEmbeddingProvider
from mail_verdict.embeddings.repository import EmbeddingRepository, EmbeddingStatus
from mail_verdict.embeddings.search import semantic_search
from mail_verdict.embeddings.vectors import pack
from mail_verdict.embeddings.worker import _handle_one
from mail_verdict.queue.work_queue import WorkQueue
from mail_verdict.search import fill
from mail_verdict.search.client import MailFilter
from mail_verdict.search.file import _SCHEMA
from mail_verdict.search.meaning import nearest
from mail_verdict.search.words import Reach
from mail_verdict.settings.service import SettingsService
from tests.helpers.auth import owner_scope
from tests.helpers.mail_rows import insert_row
from tests.helpers.search_files import SearchFiles

pytestmark = pytest.mark.usefixtures("owner_keys")

_imap_uid_counter = itertools.count(1)


def _unique_model() -> str:
    """A model name unique to one test call.

    migrated_db is not reset between tests in this suite -- rows from an
    earlier test's account are still visible to a later one -- so every
    test that queries by model uses its own, never a constant shared
    across the file.
    """
    return f"model-{uuid.uuid4().hex[:8]}"


async def _seed_account_and_folder(
    session: AsyncSession, *, synced: bool = True,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Insert a minimal account + folder, return (account_id, folder_id)."""
    account_id = uuid.uuid4()
    folder_id = uuid.uuid4()
    await insert_row(
        session, Account, id=account_id, name=f"acct-{account_id}", imap_host="imap.example.com",
        imap_port=993, imap_user="user@example.com", imap_password="pw",
    )
    await insert_row(session, Folder, id=folder_id, account_id=account_id, imap_name="INBOX")
    if synced:
        await session.execute(
            text("UPDATE folders SET initial_sync_done = true WHERE id = :id"),
            {"id": folder_id},
        )
    return account_id, folder_id


async def _seed_message(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    folder_id: uuid.UUID,
    message_id_hdr: str | None = None,
    subject: str = "Hello",
    from_addr: str = "sender@example.com",
    body_text: str | None = "Body text.",
    body_html: str | None = None,
    is_truncated: bool = False,
    expunged: bool = False,
    received_at: datetime | None = datetime(2026, 1, 1, tzinfo=timezone.utc),
) -> uuid.UUID:
    """Insert a minimal message row, return its id."""
    mail_id = uuid.uuid4()
    await insert_row(
        session, Message,
        id=mail_id, account_id=account_id, folder_id=folder_id,
        imap_uid=next(_imap_uid_counter), thread_id=uuid.uuid4(),
        message_id=message_id_hdr, from_addr=from_addr, subject=subject,
        body_text=body_text, body_html=body_html, is_truncated=is_truncated,
        received_at=received_at, size_bytes=1024,
        expunged_at=datetime(2026, 1, 2, tzinfo=timezone.utc) if expunged else None,
    )
    return mail_id


@pytest.mark.asyncio
async def test_message_embeddings_satisfies_the_queue_engine(
    migrated_db: DatabaseConnection,
) -> None:
    """message_embeddings carries every column WorkQueue requires -- proven
    by construction succeeding rather than by listing columns twice."""
    WorkQueue(migrated_db, MessageEmbedding.__table__)


@pytest.mark.asyncio
async def test_enqueue_missing_batch_finds_in_scope_messages(
    migrated_db: DatabaseConnection,
) -> None:
    """A message in a synced, non-expunged folder gets a pending row."""
    repo = EmbeddingRepository(migrated_db)
    model = _unique_model()
    async with migrated_db.session() as session:
        account_id, folder_id = await _seed_account_and_folder(session)
        mail_id = await _seed_message(session, account_id=account_id, folder_id=folder_id)
        await session.commit()

    candidates, inserted = await repo.enqueue_missing_batch(
        model=model, batch_size=50, account_ids=[account_id],
    )
    assert candidates == 1
    assert inserted == 1

    async with migrated_db.session() as session:
        row = (
            await session.execute(
                text("SELECT status, message_id FROM message_embeddings WHERE model = :m"),
                {"m": model},
            )
        ).one()
    assert row.status == "pending"
    assert row.message_id == mail_id


@pytest.mark.asyncio
async def test_enqueueing_copies_the_messages_received_at_onto_the_row(
    migrated_db: DatabaseConnection,
) -> None:
    """Both the sweep and the live-arrival path: the time window of a search
    is answered from this copy."""
    repo = EmbeddingRepository(migrated_db)
    model = _unique_model()
    swept_at = datetime(2026, 2, 3, 4, 5, tzinfo=timezone.utc)
    live_at = datetime(2026, 6, 7, 8, 9, tzinfo=timezone.utc)
    async with migrated_db.session() as session:
        account_id, folder_id = await _seed_account_and_folder(session)
        swept = await _seed_message(
            session, account_id=account_id, folder_id=folder_id, received_at=swept_at,
        )
        await session.commit()
    await repo.enqueue_missing_batch(model=model, batch_size=50, account_ids=[account_id])
    async with migrated_db.session() as session:
        live = await _seed_message(
            session, account_id=account_id, folder_id=folder_id, received_at=live_at,
        )
        await session.commit()
    assert await repo.enqueue_one(account_id=account_id, message_id=live, model=model)

    async with migrated_db.session() as session:
        rows = (await session.execute(
            text("SELECT message_id, received_at FROM message_embeddings WHERE model = :m"),
            {"m": model},
        )).all()
    assert {row.message_id: row.received_at for row in rows} == {swept: swept_at, live: live_at}


@pytest.mark.asyncio
async def test_enqueue_missing_batch_excludes_unsynced_folder(
    migrated_db: DatabaseConnection,
) -> None:
    """A folder still on its first sync is not a source of embeddable
    messages -- the same watermark PostIMAP itself exposes for this."""
    repo = EmbeddingRepository(migrated_db)
    async with migrated_db.session() as session:
        account_id, folder_id = await _seed_account_and_folder(session, synced=False)
        await _seed_message(session, account_id=account_id, folder_id=folder_id)
        await session.commit()

    candidates, inserted = await repo.enqueue_missing_batch(
        model=_unique_model(), batch_size=50, account_ids=[account_id],
    )
    assert candidates == 0
    assert inserted == 0


@pytest.mark.asyncio
async def test_enqueue_missing_batch_excludes_expunged_messages(
    migrated_db: DatabaseConnection,
) -> None:
    """An expunged message is gone, not a search result waiting to happen."""
    repo = EmbeddingRepository(migrated_db)
    async with migrated_db.session() as session:
        account_id, folder_id = await _seed_account_and_folder(session)
        await _seed_message(session, account_id=account_id, folder_id=folder_id, expunged=True)
        await session.commit()

    candidates, inserted = await repo.enqueue_missing_batch(
        model=_unique_model(), batch_size=50, account_ids=[account_id],
    )
    assert candidates == 0
    assert inserted == 0


@pytest.mark.asyncio
async def test_enqueue_missing_batch_is_idempotent(migrated_db: DatabaseConnection) -> None:
    """Calling it again after everything is already covered inserts nothing
    -- this is what makes the reconciler safe to run on a timer forever."""
    repo = EmbeddingRepository(migrated_db)
    model = _unique_model()
    async with migrated_db.session() as session:
        account_id, folder_id = await _seed_account_and_folder(session)
        await _seed_message(session, account_id=account_id, folder_id=folder_id)
        await session.commit()

    await repo.enqueue_missing_batch(model=model, batch_size=50, account_ids=[account_id])
    candidates, inserted = await repo.enqueue_missing_batch(
        model=model, batch_size=50, account_ids=[account_id],
    )
    assert candidates == 0
    assert inserted == 0


@pytest.mark.asyncio
async def test_resync_repoints_the_join_hint_instead_of_duplicating(
    migrated_db: DatabaseConnection,
) -> None:
    """A UIDVALIDITY resync recreates a message under a new id but the same
    Message-ID header. The next enqueue call must not insert a second
    embedding row for the same durable identity -- it repoints the
    existing row's message_id hint instead."""
    repo = EmbeddingRepository(migrated_db)
    model = _unique_model()
    header = f"<{uuid.uuid4()}@example.com>"
    async with migrated_db.session() as session:
        account_id, folder_id = await _seed_account_and_folder(session)
        old_id = await _seed_message(
            session, account_id=account_id, folder_id=folder_id, message_id_hdr=header,
        )
        await session.commit()

    await repo.enqueue_missing_batch(model=model, batch_size=50, account_ids=[account_id])

    # Simulate the resync: the old row is gone (as if purged after a
    # UIDVALIDITY change), a new row with a new id carries the same header.
    async with migrated_db.session() as session:
        await session.execute(text("DELETE FROM messages WHERE id = :id"), {"id": old_id})
        new_id = await _seed_message(
            session, account_id=account_id, folder_id=folder_id, message_id_hdr=header,
        )
        await session.commit()

    candidates, inserted = await repo.enqueue_missing_batch(
        model=model, batch_size=50, account_ids=[account_id],
    )
    assert inserted == 0  # the durable key already has a row; nothing new inserted

    async with migrated_db.session() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT message_id FROM message_embeddings "
                    "WHERE model = :m AND account_id = :a"
                ),
                {"m": model, "a": account_id},
            )
        ).all()
    assert len(rows) == 1
    assert rows[0].message_id == new_id  # the hint now points at the resynced row

    # And the predicate has genuinely advanced: a further call finds nothing new.
    candidates, inserted = await repo.enqueue_missing_batch(
        model=model, batch_size=50, account_ids=[account_id],
    )
    assert inserted == 0


@pytest.mark.asyncio
async def test_status_reports_coverage(migrated_db: DatabaseConnection) -> None:
    """in_scope/encoded/pending/failed and the derived coverage ratio."""
    repo = EmbeddingRepository(migrated_db)
    model = _unique_model()
    async with migrated_db.session() as session:
        account_id, folder_id = await _seed_account_and_folder(session)
        # Distinct subjects: with no Message-ID header, msg_key is a hash
        # of the envelope (msg_key.py) -- identical envelopes collapse to
        # one durable identity by design, so four otherwise-identical rows
        # would only ever produce one embedding.
        for i in range(4):
            await _seed_message(
                session, account_id=account_id, folder_id=folder_id, subject=f"Hello {i}",
            )
        await session.commit()

    await repo.enqueue_missing_batch(model=model, batch_size=50, account_ids=[account_id])
    status = await repo.status(model=model, account_ids=[account_id])
    assert status.in_scope == 4
    assert status.pending == 4
    assert status.encoded == 0
    assert status.coverage == 0.0


@pytest.mark.asyncio
async def test_model_change_drops_coverage_to_zero_without_deleting(
    migrated_db: DatabaseConnection,
) -> None:
    """Rows under an old model are never counted toward a new model's
    coverage, and switching models does not delete them -- coverage
    visibly drops rather than silently mixing two vector spaces."""
    repo = EmbeddingRepository(migrated_db)
    old_model, new_model = _unique_model(), _unique_model()
    async with migrated_db.session() as session:
        account_id, folder_id = await _seed_account_and_folder(session)
        await _seed_message(session, account_id=account_id, folder_id=folder_id)
        await session.commit()

    await repo.enqueue_missing_batch(model=old_model, batch_size=50, account_ids=[account_id])
    old_status = await repo.status(model=old_model, account_ids=[account_id])
    assert old_status.pending == 1

    new_status = await repo.status(model=new_model, account_ids=[account_id])
    assert new_status.pending == 0
    assert new_status.encoded == 0
    assert new_status.in_scope == 1  # the message itself is still in scope

    async with migrated_db.session() as session:
        count = (
            await session.execute(
                text("SELECT count(*) FROM message_embeddings WHERE account_id = :a"),
                {"a": account_id},
            )
        ).scalar_one()
    assert count == 1  # the old row was never deleted


@pytest.mark.asyncio
async def test_write_result_is_guarded_against_a_lost_claim(
    migrated_db: DatabaseConnection,
) -> None:
    """A write from a worker that no longer holds the claim (reclaimed
    after its lease expired) must not land."""
    repo = EmbeddingRepository(migrated_db)
    model = _unique_model()
    async with migrated_db.session() as session:
        account_id, folder_id = await _seed_account_and_folder(session)
        await _seed_message(session, account_id=account_id, folder_id=folder_id)
        await session.commit()
    await repo.enqueue_missing_batch(model=model, batch_size=50, account_ids=[account_id])

    work_queue = WorkQueue(migrated_db, MessageEmbedding.__table__)
    claimed = await work_queue.claim_batch(worker_id="worker-a", batch_size=1, lease_seconds=30)
    item_id = claimed[0]["id"]

    # Simulate a lease reclaim followed by another worker's claim.
    async with migrated_db.session() as session:
        await session.execute(
            text(
                "UPDATE message_embeddings SET claimed_by = 'worker-b' WHERE id = :id"
            ),
            {"id": item_id},
        )

    settings_service = SettingsService(migrated_db)
    await settings_service.load()
    wrote = await repo.write_result(
        item_id, worker_id="worker-a", embedding=[0.1] * EMBEDDING_DIMENSIONS,
        model=model, content_level="full", source_hash="abc",
        settings_service=settings_service,
    )
    assert wrote is False


@pytest.mark.asyncio
async def test_worker_embeds_a_truncated_message_as_envelope_only(
    migrated_db: DatabaseConnection,
) -> None:
    """End-to-end through the worker's own handler: a truncated message is
    still embedded, recorded as content_level='envelope'."""
    embedding_repo = EmbeddingRepository(migrated_db)
    message_repo = MessageRepository(migrated_db)
    model = _unique_model()
    async with migrated_db.session() as session:
        account_id, folder_id = await _seed_account_and_folder(session)
        mail_id = await _seed_message(
            session, account_id=account_id, folder_id=folder_id,
            body_text="should be ignored", is_truncated=True,
        )
        await session.commit()
    await embedding_repo.enqueue_missing_batch(model=model, batch_size=50, account_ids=[account_id])

    # Claim this specific row directly rather than through WorkQueue's
    # batch claim: migrated_db is shared across every test in this file,
    # so a batch_size=1 claim could otherwise pick up an unrelated
    # leftover pending row ordered ahead of this one.
    work_queue = WorkQueue(migrated_db, MessageEmbedding.__table__)
    async with migrated_db.session() as session:
        item_id = (
            await session.execute(
                text(
                    "SELECT id FROM message_embeddings "
                    "WHERE model = :m AND account_id = :a"
                ),
                {"m": model, "a": account_id},
            )
        ).scalar_one()
        await session.execute(
            text(
                "UPDATE message_embeddings SET status = 'claimed', claimed_by = 'w1' "
                "WHERE id = :id"
            ),
            {"id": item_id},
        )
    claimed = [{"id": item_id, "account_id": account_id, "message_id": mail_id, "model": model}]

    class _FakeSettings:
        def get(self, category: str) -> dict[str, object]:
            return {"content_chars": 2000, "provider": "fake"}

        def has_category(self, category: str) -> bool:
            return False

    provider_calls: list[str] = []

    class _FakeProvider(FakeEmbeddingProvider):
        async def embed_batch(self, texts: list[str], *, model: str) -> list[list[float]]:
            provider_calls.append(texts[0])
            return await super().embed_batch(texts, model=model)

    import mail_verdict.embeddings.worker as worker_module

    original_resolve = worker_module.resolve_embedding_provider_for_model
    worker_module.resolve_embedding_provider_for_model = lambda *a, **k: _FakeProvider()  # type: ignore
    try:
        await _handle_one(
            claimed[0], "w1", work_queue, embedding_repo, message_repo,
            cred_repo=None, settings_service=_FakeSettings(),  # type: ignore[arg-type]
            circuit=_NullCircuit(), db=migrated_db,  # type: ignore[arg-type]
        )
    finally:
        worker_module.resolve_embedding_provider_for_model = original_resolve

    assert "should be ignored" not in provider_calls[0]

    async with migrated_db.session() as session:
        row = (
            await session.execute(
                text("SELECT status, content_level FROM message_embeddings WHERE id = :id"),
                {"id": item_id},
            )
        ).one()
    assert row.status == "done"
    assert row.content_level == "envelope"


class _NullCircuit:
    """A circuit breaker stand-in that never records anything -- the
    worker test above only needs record_success() to be awaitable."""

    async def record_success(self) -> None:
        return None

    async def record_unavailable(self, **kwargs: object) -> None:
        return None

    async def record_backoff(self, **kwargs: object) -> None:
        return None


def _vector_at(cosine: float) -> list[float]:
    """A vector whose cosine similarity to the unit query vector (1, 0, ...)
    is exactly `cosine`."""
    return [cosine, (1 - cosine**2) ** 0.5] + [0.0] * (EMBEDDING_DIMENSIONS - 2)


_QUERY_VECTOR = [1.0] + [0.0] * (EMBEDDING_DIMENSIONS - 1)

# Eight scores whose tiers, per assign_tiers, are [1, 1, 1, 2, None, None,
# None, None].
_SCORES = (0.70, 0.68, 0.66, 0.60, 0.55, 0.50, 0.45, 0.40)


async def _seed_scored_pool(
    db: DatabaseConnection,
    model: str,
    scores: tuple[float, ...],
    received: list[datetime | None],
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """One message per score, embedded at exactly that cosine to the query."""
    async with db.session() as session:
        account_id, folder_id = await _seed_account_and_folder(session)
        ids: list[uuid.UUID] = []
        for score, when in zip(scores, received, strict=True):
            mail_id = await _seed_message(
                session, account_id=account_id, folder_id=folder_id, subject=f"s{score}",
                received_at=when,
            )
            ids.append(mail_id)
            await insert_row(
                session, MessageEmbedding, account_id=account_id, msg_key=str(mail_id),
                message_id=mail_id, model=model, status="done", received_at=when,
                embedding=pack(_vector_at(score)), dimensions=EMBEDDING_DIMENSIONS,
            )
    return account_id, ids


async def _search(
    db: DatabaseConnection, model: str, account_ids: list[uuid.UUID], *, k: int = 10,
    **narrowed: Any,
) -> list[tuple[uuid.UUID, int]]:
    """Ids and tiers of a semantic search for _QUERY_VECTOR."""
    page = await semantic_search(
        db, owner_scope(account_ids), MailFilter(**narrowed), query_vector=_QUERY_VECTOR,
        model=model, k=k,
    )
    assert not page.catching_up
    return [(r.message.id, r.tier) for r in page.hits]


def _day(month: int, day: int = 1) -> datetime:
    return datetime(2026, month, day, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_semantic_search_returns_tier_one_then_tier_two_each_newest_first(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    """The nearest hit is not the first row: within a tier the order is by
    date, and the hits below tier two are dropped."""
    await search_files.embed_with(model := _unique_model())
    # Scores 0.70 / 0.68 / 0.66 / 0.60 are tiers 1, 1, 1, 2; the rest drop.
    received = [_day(1), _day(3), _day(2), _day(6), _day(7), _day(8), _day(9), _day(10)]
    account_id, ids = await _seed_scored_pool(migrated_db, model, _SCORES, received)

    assert await _search(migrated_db, model, [account_id]) == [
        (ids[1], 1), (ids[2], 1), (ids[0], 1), (ids[3], 2),
    ]


@pytest.mark.asyncio
async def test_a_small_pool_is_all_tier_one_even_for_a_noise_level_hit(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    """With three candidates or fewer there is no spread to judge by, so
    the search shows everything rather than nothing."""
    await search_files.embed_with(model := _unique_model())
    account_id, ids = await _seed_scored_pool(
        migrated_db, model, (0.9, 0.0), [_day(1), _day(2)],
    )

    assert await _search(migrated_db, model, [account_id]) == [(ids[1], 1), (ids[0], 1)]


@pytest.mark.asyncio
async def test_a_message_without_a_date_sorts_last_within_its_tier(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    await search_files.embed_with(model := _unique_model())
    received = [None, _day(2), _day(1), _day(6), _day(7), _day(8), _day(9), _day(10)]
    account_id, ids = await _seed_scored_pool(migrated_db, model, _SCORES, received)

    assert await _search(migrated_db, model, [account_id]) == [
        (ids[1], 1), (ids[2], 1), (ids[0], 1), (ids[3], 2),
    ]


@pytest.mark.asyncio
async def test_date_range_narrows_the_pool_before_tiering(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    """A hit the full pool drops can be tier one inside a window: the
    window removes candidates before the tiers are computed, it does not
    filter an already-tiered list."""
    await search_files.embed_with(model := _unique_model())
    # The three weakest messages are older than the window.
    received = [_day(5), _day(5), _day(5), _day(5), _day(5), _day(1), _day(1), _day(1)]
    account_id, ids = await _seed_scored_pool(migrated_db, model, _SCORES, received)

    everything = await _search(migrated_db, model, [account_id])
    assert ids[4] not in dict(everything)

    windowed = await _search(
        migrated_db, model, [account_id], received_after=_day(3), received_before=_day(7),
    )
    assert dict(windowed) == {mail_id: 1 for mail_id in ids[:5]}


_SPREAD = tuple(round(0.9 - i * 0.02, 2) for i in range(30))


def _spread_dates() -> list[datetime | None]:
    return [datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=i) for i in range(30)]


@pytest.mark.asyncio
async def test_expunged_messages_leave_the_pool_to_the_next_nearest(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    """The twelve nearest messages are expunged after they were indexed: a pool
    of ten is filled from those after them."""
    await search_files.embed_with(model := _unique_model())
    account_id, ids = await _seed_scored_pool(migrated_db, model, _SPREAD, _spread_dates())
    assert set(dict(await _search(migrated_db, model, [account_id]))) <= set(ids[:10])
    async with migrated_db.session() as session:
        await session.execute(
            text("UPDATE messages SET expunged_at = now() WHERE id = ANY(:ids)"),
            {"ids": ids[:12]},
        )

    found = set(dict(await _search(migrated_db, model, [account_id])))

    assert found and found <= set(ids[12:22])


@pytest.mark.asyncio
async def test_a_window_never_lets_a_message_outside_it_through(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    await search_files.embed_with(model := _unique_model())
    account_id, ids = await _seed_scored_pool(migrated_db, model, _SPREAD, _spread_dates())
    after = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=10)
    before = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=20)

    found = await _search(
        migrated_db, model, [account_id], received_after=after, received_before=before, k=30,
    )

    # The nearest inside the window, both ends included.
    assert ids[10] in dict(found)
    assert set(dict(found)) <= set(ids[10:21])


@pytest.mark.asyncio
async def test_a_folder_scope_holds(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    await search_files.embed_with(model := _unique_model())
    account_id, _ids = await _seed_scored_pool(migrated_db, model, _SPREAD, _spread_dates())

    assert await _search(migrated_db, model, [account_id], folder_ids=[uuid.uuid4()]) == []
    assert await _search(migrated_db, model, [account_id])


@pytest.mark.asyncio
async def test_sign_bits_pick_what_the_vectors_themselves_would(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    """More messages than are compared exactly, over full chunks and the rest:
    the pool still holds the truly nearest ones."""
    rng = np.random.default_rng(7)
    vectors = rng.normal(size=(1400, 64)).astype(np.float32)
    query = vectors[5] + rng.normal(scale=0.3, size=64)
    connection = apsw.Connection(":memory:")
    connection.execute(_SCHEMA)
    account_id, folder_id = uuid.uuid4(), uuid.uuid4()
    ids = [uuid.uuid4() for _ in vectors]
    with connection:
        fill.add_mail(connection, [
            fill.MailEntry(
                id=i, account_id=account_id, folder_id=folder_id, msg_key=i.bytes,
                received_at=_day(1), is_seen=False, is_archived=False, subject="", sender="",
                recipients="", body="", vector=pack(v.tolist()), sightings=(),
            ) for i, v in zip(ids, vectors, strict=True)
        ])
        # A gap in a full chunk, as deleting leaves it.
        fill.remove_mail(connection, ids[100:110])
    left = [n for n in range(1400) if n not in range(100, 110)]
    alike = vectors @ query / np.linalg.norm(vectors, axis=1)
    truly = sorted(left, key=lambda n: -alike[n])[:20]

    found = nearest(connection, pack(query.tolist()), Reach((account_id,)), 20)

    assert len({i for i, _ in found} & {ids[n] for n in truly}) >= 19
    assert found[0][0] == ids[5]


@pytest.mark.asyncio
async def test_duplicate_header_pair_does_not_oscillate_and_is_reported_shadowed(
    migrated_db: DatabaseConnection,
) -> None:
    """Two messages sharing one Message-ID header in two folders -- IMAP
    routinely storing one mail twice -- collide on the embedding's unique
    key, so only one can ever hold a vector. The reconciler must not flip
    which one holds it on every sweep (observed in production: it did,
    every ~30 seconds, forever), and status() must name the other one
    shadowed rather than silently claiming full coverage."""
    repo = EmbeddingRepository(migrated_db)
    model = _unique_model()
    header = f"<{uuid.uuid4()}@example.com>"
    async with migrated_db.session() as session:
        account_id, folder_a = await _seed_account_and_folder(session)
        folder_b = uuid.uuid4()
        await insert_row(
            session, Folder, id=folder_b, account_id=account_id, imap_name="Archive",
            initial_sync_done=True,
        )
        twin_a = await _seed_message(
            session, account_id=account_id, folder_id=folder_a, message_id_hdr=header,
        )
        twin_b = await _seed_message(
            session, account_id=account_id, folder_id=folder_b, message_id_hdr=header,
        )
        await session.commit()

    async def _current_hint() -> uuid.UUID:
        async with migrated_db.session() as session:
            return (
                await session.execute(
                    text(
                        "SELECT message_id FROM message_embeddings "
                        "WHERE model = :m AND account_id = :a"
                    ),
                    {"m": model, "a": account_id},
                )
            ).scalar_one()

    await repo.enqueue_missing_batch(model=model, batch_size=50, account_ids=[account_id])
    first_hint = await _current_hint()
    assert first_hint in (twin_a, twin_b)

    # Two more sweeps -- the old, unconditional-repoint behaviour flipped
    # the hint to the other twin on every one of these.
    await repo.enqueue_missing_batch(model=model, batch_size=50, account_ids=[account_id])
    await repo.enqueue_missing_batch(model=model, batch_size=50, account_ids=[account_id])
    assert await _current_hint() == first_hint

    status = await repo.status(model=model, account_ids=[account_id])
    assert status.shadowed == 1
    assert status.reachable == 0  # the hint is still 'pending', not 'done'
    assert status.in_scope == 2


@pytest.mark.asyncio
async def test_enqueue_one_does_not_oscillate_a_duplicate_header_pair(
    migrated_db: DatabaseConnection,
) -> None:
    """The same guard, exercised through the single-message live-arrival
    path rather than the batched sweep."""
    repo = EmbeddingRepository(migrated_db)
    model = _unique_model()
    header = f"<{uuid.uuid4()}@example.com>"
    async with migrated_db.session() as session:
        account_id, folder_a = await _seed_account_and_folder(session)
        folder_b = uuid.uuid4()
        await insert_row(
            session, Folder, id=folder_b, account_id=account_id, imap_name="Archive",
            initial_sync_done=True,
        )
        twin_a = await _seed_message(
            session, account_id=account_id, folder_id=folder_a, message_id_hdr=header,
        )
        twin_b = await _seed_message(
            session, account_id=account_id, folder_id=folder_b, message_id_hdr=header,
        )
        await session.commit()

    inserted_a = await repo.enqueue_one(
        account_id=account_id, message_id=twin_a, model=model,
    )
    assert inserted_a is True

    inserted_b = await repo.enqueue_one(
        account_id=account_id, message_id=twin_b, model=model,
    )
    assert inserted_b is False  # the key already exists, hint still alive -> no repoint

    async with migrated_db.session() as session:
        hint = (
            await session.execute(
                text(
                    "SELECT message_id FROM message_embeddings "
                    "WHERE model = :m AND account_id = :a"
                ),
                {"m": model, "a": account_id},
            )
        ).scalar_one()
    assert hint == twin_a  # unchanged -- twin_a's hint was never dead


@pytest.mark.asyncio
async def test_backfill_reaches_older_mail_past_a_window_full_of_shadow_twins(
    migrated_db: DatabaseConnection,
) -> None:
    """More duplicate-header twins that can never hold their own embedding
    than one selection window holds, all newer than a batch of ordinary
    mail -- the production shape: a whole sweep's window filled entirely
    with rows that could never be inserted, so the newest-first ordering
    meant the sweep never reached anything older. Runs the backfill to
    completion (a bounded number of reconciler ticks, each followed by
    what a worker would do with whatever it enqueued) and expects every
    ordinary message embedded and the cutover gate open."""
    repo = EmbeddingRepository(migrated_db)
    target_model = _unique_model()
    active_model = _unique_model()

    window = 5
    shadow_pair_count = 8  # more than one window holds
    ordinary_count = 3

    async with migrated_db.session() as session:
        account_id, folder_a = await _seed_account_and_folder(session)
        folder_b = uuid.uuid4()
        await insert_row(
            session, Folder, id=folder_b, account_id=account_id, imap_name="Archive",
            initial_sync_done=True,
        )

        # Newer, permanently-unresolvable duplicate-header pairs: twin_a
        # already holds the target model's embedding (done), so twin_b's
        # header can never get an embedding row of its own as long as
        # twin_a stays live -- exactly the case enqueue_missing_batch
        # must now exclude from its SQL candidate set.
        for i in range(shadow_pair_count):
            header = f"<shadow-{uuid.uuid4()}@example.com>"
            received_at = datetime(2026, 6, 1, tzinfo=timezone.utc) - timedelta(days=i)
            twin_a = await _seed_message(
                session, account_id=account_id, folder_id=folder_a,
                message_id_hdr=header, received_at=received_at,
            )
            await _seed_message(
                session, account_id=account_id, folder_id=folder_b,
                message_id_hdr=header, received_at=received_at,
            )
            await insert_row(
                session, MessageEmbedding, account_id=account_id, msg_key=header,
                message_id=twin_a, model=target_model, status="done",
                embedding=str([0.1] * EMBEDDING_DIMENSIONS),
            )

        # Older, ordinary mail -- must eventually be offered a turn.
        ordinary_ids = []
        for i in range(ordinary_count):
            mail_id = await _seed_message(
                session, account_id=account_id, folder_id=folder_a,
                subject=f"ordinary {i}",
                received_at=datetime(2026, 1, 1, tzinfo=timezone.utc) - timedelta(days=i),
            )
            ordinary_ids.append(mail_id)
        await session.commit()

    # A bounded number of reconciler ticks, each followed by "a worker"
    # finishing off whatever this tick enqueued -- more than enough for
    # the fixed selection to drain shadow_pair_count + ordinary_count
    # candidates through windows of `window` each.
    for _ in range(10):
        await repo.enqueue_missing_batch(
            model=target_model, batch_size=window, account_ids=[account_id],
        )
        async with migrated_db.session() as session:
            await session.execute(
                text(
                    "UPDATE message_embeddings SET status = 'done' "
                    "WHERE model = :m AND account_id = :a AND status = 'pending'"
                ),
                {"m": target_model, "a": account_id},
            )

    async with migrated_db.session() as session:
        for mail_id in ordinary_ids:
            status = (
                await session.execute(
                    text(
                        "SELECT status FROM message_embeddings "
                        "WHERE model = :m AND account_id = :a AND message_id = :mid"
                    ),
                    {"m": target_model, "a": account_id, "mid": mail_id},
                )
            ).scalar_one_or_none()
            assert status == "done", f"ordinary message {mail_id} was never even tried"

    status = await repo.status(model=target_model, account_ids=[account_id])
    assert status.outstanding == 0, status

    # cutover_readiness itself has no account scoping -- its status()
    # calls read every account in the shared migrated_db, which by this
    # point in the file includes whatever every earlier test in this
    # session left behind (see test_embedding_cutover_pg.py's module
    # docstring for the same trap). Delegate to the real predicate
    # unchanged, bound to a status() scoped to this test's own account,
    # rather than asserting it against the whole database.
    class _AccountScopedRepo:
        async def status(self, *, model: str) -> EmbeddingStatus:
            return await repo.status(model=model, account_ids=[account_id])

        cutover_readiness = EmbeddingRepository.cutover_readiness

    readiness = await _AccountScopedRepo().cutover_readiness(  # type: ignore[arg-type]
        target_model=target_model, active_model=active_model,
    )
    assert readiness.ready, readiness.blocked_reason


@pytest.mark.asyncio
async def test_status_reports_reachable_not_merely_encoded(
    migrated_db: DatabaseConnection,
) -> None:
    """A done row whose join hint points at an expunged message must not
    count toward coverage -- reachable is what search can actually
    return, which is what coverage is now defined against."""
    repo = EmbeddingRepository(migrated_db)
    model = _unique_model()
    async with migrated_db.session() as session:
        account_id, folder_id = await _seed_account_and_folder(session)
        mail_id = await _seed_message(session, account_id=account_id, folder_id=folder_id)
        await session.commit()

    await repo.enqueue_missing_batch(model=model, batch_size=50, account_ids=[account_id])
    async with migrated_db.session() as session:
        await session.execute(
            text(
                "UPDATE message_embeddings SET status = 'done' WHERE model = :m AND account_id = :a"
            ),
            {"m": model, "a": account_id},
        )
        # The message this embedding's hint points at is later expunged --
        # the hint itself is untouched, exactly what a dead hint is.
        await session.execute(
            text("UPDATE messages SET expunged_at = now() WHERE id = :id"),
            {"id": mail_id},
        )
        await session.commit()

    status = await repo.status(model=model, account_ids=[account_id])
    assert status.encoded == 1
    assert status.reachable == 0
    assert status.unreachable == 1
    # in_scope excludes the now-expunged message itself -- a dead hint's
    # own row leaves scope the same way any expunged message does.
    assert status.in_scope == 0
    assert status.coverage == 1.0  # 0 in scope: vacuously fully covered
