"""
Repository for message_embeddings: the live-arrival enqueue, the backfill
enqueue, writing a finished vector back (or a permanent failure), and
coverage status.

The backfill is a self-advancing set-difference predicate run in batches,
not a cursor walk -- there is no cursor to persist, it is resumable by
construction, and "how many remain" is a count over the same predicate
rather than a separately maintained number that can drift from it. See
enqueue_missing_batch for the one subtlety a cursor-free predicate runs
into: msg_key's content-hash fallback for headerless mail cannot be
expressed in SQL without duplicating database/msg_key.py's algorithm
there, so headered mail (the overwhelming majority) is filtered in SQL and
headerless mail is filtered in Python against the same batch.

write_result and fail() are also where the embedding-first gate lives: a
message becomes eligible for the pipeline queue only once its embedding
reaches a terminal state, done or failed. Both call
pipeline.enqueue.enqueue_pipeline_run_if_live_eligible inside the same
transaction that moves this row to its terminal status, which is what
makes the second enqueue exactly-once with the first -- see that
function's docstring for what "live-eligible" means.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import Float, delete, func, literal, literal_column, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from mail_verdict.database.models import (
    Folder,
    FolderPrefs,
    GlacierMessage,
    Message,
    MessageEmbedding,
)
from mail_verdict.database.msg_key import compute_msg_key

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.settings.service import SettingsService

# In-scope messages this batch inspected before Python-side filtering, and
# how many genuinely new rows were inserted -- the caller stops looping
# once the first number drops below the batch size, which is what makes
# the loop terminate even when a handful of candidates keep reappearing
# (see enqueue_missing_batch's docstring).
EnqueueBatchResult = tuple[int, int]


# Rows deleted per statement when pruning a superseded model, so no single
# statement holds locks or the write-ahead log for long.
_PRUNE_BATCH_SIZE = 2000


@dataclass(frozen=True)
class EmbeddingStatus:
    """Coverage snapshot for one model, optionally scoped to one account.

    encoded/pending/failed/skipped are plain message_embeddings row counts
    by status: failed rows are retried by the reconciler, skipped ones are
    given up on (their last_error is the reason) and no longer count as
    failed. reachable/unreachable/shadowed further split "done" by
    whether the row's message_id join hint actually resolves:

    - reachable: a done row whose hint points at a live, non-expunged
      message -- what semantic search can actually return.
    - unreachable: a done row whose hint is dead (NULL, or points at a
      message that no longer exists or is expunged).
    - shadowed: an in-scope message with no embedding row of its own,
      because a sibling message sharing its Message-ID header already
      holds one (see enqueue_missing_batch/enqueue_one's dead-hint-only
      repoint) -- headered mail only; see status()'s docstring.

    A drift between what's stored and what's actually findable shows up
    here as coverage below 1.0, instead of as a search that quietly
    returns less than it should.
    """

    model: str
    in_scope: int
    encoded: int
    pending: int
    failed: int
    reachable: int
    unreachable: int
    shadowed: int
    skipped: int = 0

    @property
    def coverage(self) -> float:
        """Fraction of in-scope messages actually reachable by search,
        1.0 if none are in scope."""
        if self.in_scope == 0:
            return 1.0
        return self.reachable / self.in_scope

    @property
    def outstanding(self) -> int:
        """In-scope messages with no terminal (or in-progress) accounting
        under this model yet -- not `encoded`, `pending`/`claimed`,
        `failed`, `skipped`, or covered indirectly via a sibling's row
        (`shadowed`). Zero means every in-scope message has been tried at
        least once; it says nothing about whether the outcome was `done`
        or not -- see CutoverReadiness for the predicate that also weighs
        that."""
        return max(
            self.in_scope - self.encoded - self.pending - self.failed - self.skipped
            - self.shadowed, 0,
        )


@dataclass(frozen=True)
class CutoverReadiness:
    """
    Whether `target_model` is ready to become the model search and the
    classify stage's neighbour hints actually read from, and why not when
    it isn't -- the one predicate embeddings/worker.py's `_maybe_cutover`
    acts on and `GET /api/embeddings/status` reports, computed in exactly
    one place (`EmbeddingRepository.cutover_readiness`) so the two can
    never disagree.

    Coverage alone (`EmbeddingStatus.coverage == 1.0`) can never be
    reached in a real mailbox -- a message with no usable content, or one
    a provider permanently refuses, reaches `failed` and stays there, so
    a target's own coverage tops out below 1.0 forever and a check
    waiting for exactly 1.0 blocks cutover forever too. Readiness instead
    asks two separate questions: has every in-scope message been *tried*
    at least once under the target (`EmbeddingStatus.outstanding == 0` --
    done, failed, or covered indirectly via a sibling's row), and does
    the target's own reachable count *at least match* whatever is
    currently serving search. A target that permanently fails exactly the
    messages the active model also permanently failed on still cuts
    over; one that regresses on messages the active model could reach
    does not, and says why.
    """

    ready: bool
    target: EmbeddingStatus
    active: EmbeddingStatus
    blocked_reason: str | None


async def _live_message_ids(
    session: AsyncSession, message_ids: set[uuid.UUID],
) -> set[uuid.UUID]:
    """Which of these message ids resolve to a live, non-expunged row --
    what "is this join hint dead?" comes down to, for both the repoint
    guard below and status()'s reachable/unreachable split."""
    result = await session.execute(
        select(Message.id).where(Message.id.in_(message_ids), Message.expunged_at.is_(None))
    )
    return {row[0] for row in result.all()}


def _sibling_holds_embedding(model: str) -> Any:
    """
    Exists-subquery, correlated against a bare `Message`: is there a live,
    non-expunged sibling sharing this message's Message-ID header that
    already holds a `model` embedding row?

    Headered mail only -- `sibling.message_id == Message.message_id` never
    matches when both sides are NULL, the same accepted limitation
    status()'s own shadowed count and enqueue_missing_batch's docstring
    already carry for headerless mail's content-hash fallback.

    The one place this predicate is defined: status() reports it as
    `shadowed`, and enqueue_missing_batch excludes it from the SQL
    candidate set in the first place -- a message it selects can never be
    inserted while the sibling's hint stays live (see the repoint guard
    below), so leaving it in the anti-join let it occupy a selection
    window forever once there were more such messages than one window
    holds, starving every older, genuinely embeddable message behind them.
    """
    sibling = aliased(Message)
    return (
        select(MessageEmbedding.id)
        .select_from(MessageEmbedding)
        .join(sibling, sibling.id == MessageEmbedding.message_id)
        .where(
            MessageEmbedding.account_id == Message.account_id,
            MessageEmbedding.model == model,
            sibling.account_id == Message.account_id,
            sibling.message_id == Message.message_id,
            sibling.id != Message.id,
            sibling.expunged_at.is_(None),
        )
        .exists()
    )


class EmbeddingRepository:
    """CRUD and coverage queries over message_embeddings."""

    def __init__(self, db: DatabaseConnection) -> None:
        """
        Args:
            db: Database connection
        """
        self._db = db

    async def enqueue_missing_batch(
        self, *, model: str, batch_size: int, account_id: uuid.UUID | None = None,
    ) -> EnqueueBatchResult:
        """
        Enqueue one batch of messages missing a current-model embedding.

        The SQL anti-join filters on `message_embeddings.message_id`,
        which is exact and cheap for the ordinary case: a message keeps
        the same id for its whole life. After a UIDVALIDITY resync a
        message's id changes but a header it already has does not, so
        this call also re-checks each SQL candidate's real msg_key in
        Python (computed the same way database/msg_key.py computes it for
        every other table) against message_embeddings by
        (account_id, msg_key, model) -- the durable identity -- before
        deciding to insert. A hit under a different message_id updates
        that row's join hint instead of inserting a duplicate, which is
        what stops the resynced row from being reselected as a candidate
        on the next call once its hint points at the new id.

        A message whose header is shared with a live sibling that already
        holds this model's row can never be inserted at all -- one row
        per (account_id, msg_key, model), and the sibling keeps it as
        long as it stays live -- so such a message is excluded from the
        SQL candidate set itself (`_sibling_holds_embedding`), not merely
        skipped after being selected. Left in the anti-join, it would
        keep reappearing as a candidate on every call forever; once there
        were more of those than one window holds, the newest-first
        ordering meant every call's window filled entirely with them and
        the sweep never reached anything older.

        Args:
            model: Embedding model this batch is enqueuing for
            batch_size: Maximum SQL candidates to consider this call
            account_id: Scope to one account, or None for every account

        Returns:
            (candidates seen, rows actually inserted) -- the caller loops
            until candidates seen is less than batch_size, not until
            inserted is zero, so a message not currently embeddable (see
            below) cannot make the loop spin forever
        """
        async with self._db.session() as session:
            not_embedded = ~select(MessageEmbedding.id).where(
                MessageEmbedding.account_id == Message.account_id,
                MessageEmbedding.message_id == Message.id,
                MessageEmbedding.model == model,
            ).exists()
            stmt = (
                select(
                    Message.id, Message.account_id, Message.message_id.label("message_id_hdr"),
                    Message.from_addr, Message.subject, Message.received_at, Message.size_bytes,
                )
                .join(Folder, Folder.id == Message.folder_id)
                .outerjoin(FolderPrefs, FolderPrefs.folder_id == Folder.id)
                .where(
                    Message.expunged_at.is_(None),
                    Folder.deleted_at.is_(None),
                    Folder.initial_sync_done.is_(True),
                    FolderPrefs.pipeline_enabled.is_not(False),
                    not_embedded,
                    # A message that can never be inserted -- its header is
                    # shared with a live sibling already holding this
                    # model's row -- must never occupy a selection window
                    # in the first place; see _sibling_holds_embedding's
                    # own docstring for why leaving it in here livelocks
                    # the whole sweep once there are enough of them.
                    ~_sibling_holds_embedding(model),
                )
                .order_by(Message.received_at.desc().nulls_last(), Message.id)
                .limit(batch_size)
            )
            if account_id is not None:
                stmt = stmt.where(Message.account_id == account_id)

            candidates = (await session.execute(stmt)).all()

            to_insert: list[dict[str, Any]] = []

            # Skipped entirely once there are no live candidates -- a
            # glacier-only batch (a message glaciered while already
            # missing its embedding) still needs the block below to run,
            # which an early return here used to prevent.
            if candidates:
                keys_by_candidate = {
                    row.id: compute_msg_key(
                        account_id=row.account_id, message_id_hdr=row.message_id_hdr,
                        from_addr=row.from_addr, subject=row.subject,
                        received_at=row.received_at, size_bytes=row.size_bytes,
                    )
                    for row in candidates
                }

                existing = await session.execute(
                    select(
                        MessageEmbedding.id, MessageEmbedding.account_id,
                        MessageEmbedding.msg_key, MessageEmbedding.message_id,
                    ).where(
                        MessageEmbedding.model == model,
                        tuple_(MessageEmbedding.account_id, MessageEmbedding.msg_key).in_(
                            [(row.account_id, keys_by_candidate[row.id]) for row in candidates]
                        ),
                    )
                )
                existing_by_key = {(row.account_id, row.msg_key): row for row in existing.all()}

                # A repoint candidate: an existing row under this key whose
                # hint already points somewhere else. Only actually repointed
                # below if that hint turns out to be dead -- see the comment
                # after the liveness check for why.
                repoint_candidates = {
                    found.id: found.message_id
                    for row in candidates
                    if (found := existing_by_key.get((row.account_id, keys_by_candidate[row.id])))
                    is not None
                    and found.message_id != row.id
                    and found.message_id is not None
                }
                live_hint_ids: set[uuid.UUID] = set()
                if repoint_candidates:
                    live_hint_ids = await _live_message_ids(
                        session, set(repoint_candidates.values())
                    )

                for row in candidates:
                    key = keys_by_candidate[row.id]
                    found = existing_by_key.get((row.account_id, key))
                    if found is None:
                        to_insert.append({
                            "account_id": row.account_id, "msg_key": key,
                            "message_id": row.id, "model": model,
                            "received_at": row.received_at,
                        })
                    elif found.message_id != row.id:
                        # Repoint only when the existing hint is dead (NULL,
                        # or resolves to no live/non-expunged message) -- this
                        # is the actual UIDVALIDITY-resync case, and it is
                        # the only one that should ever move the hint.
                        #
                        # An anti-join candidate (this loop's `row`) that
                        # reaches here despite the hint being alive is IMAP
                        # storing one message under the same header in two
                        # folders: `found` already has a live embedding under
                        # this key, so `row` is that message's shadowed twin
                        # and stays without an embedding of its own,
                        # deterministically. Repointing unconditionally here
                        # (the old behaviour) made the two twins swap which
                        # one was searchable on every sweep forever.
                        hint_id = repoint_candidates.get(found.id)
                        if hint_id is None or hint_id not in live_hint_ids:
                            await session.execute(
                                update(MessageEmbedding)
                                .where(MessageEmbedding.id == found.id)
                                .values(message_id=row.id, received_at=row.received_at)
                            )

            # A visible glacier row (design section 4.7): a message
            # glaciered before it was ever embedded still needs a vector,
            # built from its own stored subject/from/body -- see
            # embeddings/worker.py's own glacier branch for the content
            # side of this. Its own msg_key is already the durable
            # identity (set at copy time), so -- unlike the live-message
            # anti-join above -- this needs no Python-side recompute for
            # a UIDVALIDITY resync: a glacier row's msg_key never changes
            # once written. The hint is left NULL on insert, deliberately
            # (glacier/rows.py's own note on why a hint column that
            # sometimes names messages.id and sometimes glacier_messages.
            # id is a type nobody can join safely).
            glacier_not_embedded = ~select(MessageEmbedding.id).where(
                MessageEmbedding.account_id == GlacierMessage.account_id,
                MessageEmbedding.msg_key == GlacierMessage.msg_key,
                MessageEmbedding.model == model,
            ).exists()
            glacier_stmt = (
                select(
                    GlacierMessage.id, GlacierMessage.account_id, GlacierMessage.msg_key,
                    GlacierMessage.received_at,
                )
                .where(GlacierMessage.visible_at.is_not(None), glacier_not_embedded)
                .order_by(GlacierMessage.received_at.desc().nulls_last(), GlacierMessage.id)
                .limit(batch_size)
            )
            if account_id is not None:
                glacier_stmt = glacier_stmt.where(GlacierMessage.account_id == account_id)
            glacier_candidates = (await session.execute(glacier_stmt)).all()
            for glacier_row in glacier_candidates:
                to_insert.append({
                    "account_id": glacier_row.account_id, "msg_key": glacier_row.msg_key,
                    "message_id": None, "model": model, "received_at": glacier_row.received_at,
                })

            inserted = 0
            if to_insert:
                stmt_ins = pg_insert(MessageEmbedding).values(to_insert)
                stmt_ins = stmt_ins.on_conflict_do_nothing(
                    index_elements=["account_id", "msg_key", "model"],
                )
                result = await session.execute(stmt_ins)
                inserted = result.rowcount or 0  # type: ignore[attr-defined]

            return (len(candidates) + len(glacier_candidates), inserted)

    async def enqueue_one(
        self, *, account_id: uuid.UUID, message_id: uuid.UUID, model: str, priority: int = 0,
    ) -> bool:
        """
        Enqueue a single message's embedding immediately, ahead of the
        batched backfill sweep (priority 0 against its 100) -- the
        live-arrival path this piece of the design's build plan requires:
        a message is embedded before it can ever reach the pipeline queue,
        rather than waiting for the periodic backfill reconciler to notice
        it (see pipeline/enqueue.py's enqueue_live_arrival).

        Mirrors enqueue_missing_batch's resync-repoint behaviour for one
        row: if this (account_id, msg_key, model) already exists under a
        different message_id, it is repointed rather than duplicated --
        but only when that existing hint is dead (a genuine UIDVALIDITY
        resync). A live existing hint means this message is a duplicate-
        header twin of the one already embedded (IMAP storing one
        message in two folders); nothing new is inserted either way.

        Args:
            account_id: Account the message belongs to
            message_id: The message's current messages.id
            model: Embedding model to enqueue for
            priority: Claim ordering -- lower claims first, same
                convention pipeline_runs uses for live vs. sweep work

        Returns:
            True if a new pending row was inserted
        """
        async with self._db.session() as session:
            row = (await session.execute(
                select(
                    Message.account_id, Message.message_id.label("message_id_hdr"),
                    Message.from_addr, Message.subject, Message.received_at, Message.size_bytes,
                    Message.expunged_at, Message.is_draft, FolderPrefs.pipeline_enabled,
                )
                .outerjoin(FolderPrefs, FolderPrefs.folder_id == Message.folder_id)
                .where(Message.id == message_id, Message.account_id == account_id)
            )).one_or_none()
            if (
                row is None or row.expunged_at is not None or row.is_draft
                or row.pipeline_enabled is False
            ):
                return False

            key = compute_msg_key(
                account_id=account_id, message_id_hdr=row.message_id_hdr,
                from_addr=row.from_addr, subject=row.subject,
                received_at=row.received_at, size_bytes=row.size_bytes,
            )
            existing = (await session.execute(
                select(MessageEmbedding.id, MessageEmbedding.message_id).where(
                    MessageEmbedding.account_id == account_id,
                    MessageEmbedding.msg_key == key,
                    MessageEmbedding.model == model,
                )
            )).one_or_none()
            if existing is not None:
                if existing.message_id is not None and existing.message_id != message_id:
                    live = await _live_message_ids(session, {existing.message_id})
                    if existing.message_id not in live:
                        await session.execute(
                            update(MessageEmbedding)
                            .where(MessageEmbedding.id == existing.id)
                            .values(message_id=message_id, received_at=row.received_at)
                        )
                elif existing.message_id is None:
                    await session.execute(
                        update(MessageEmbedding)
                        .where(MessageEmbedding.id == existing.id)
                        .values(message_id=message_id, received_at=row.received_at)
                    )
                return False

            stmt_ins = pg_insert(MessageEmbedding).values(
                account_id=account_id, msg_key=key, message_id=message_id,
                model=model, priority=priority, received_at=row.received_at,
            )
            stmt_ins = stmt_ins.on_conflict_do_nothing(
                index_elements=["account_id", "msg_key", "model"],
            )
            result = await session.execute(stmt_ins)
            return (result.rowcount or 0) > 0  # type: ignore[attr-defined]

    async def write_result(
        self,
        item_id: uuid.UUID,
        *,
        worker_id: str,
        embedding: list[float],
        model: str,
        content_level: str,
        source_hash: str,
        settings_service: SettingsService,
    ) -> bool:
        """
        Write a finished vector, move the row to 'done', and -- in the
        same transaction -- gate the message's pipeline run on this
        terminal state (see the module docstring).

        Args:
            item_id: Row to complete
            worker_id: Must match the row's current claimant
            embedding: The computed vector
            model: Model that produced it (recorded again defensively --
                matches the row's own model column by construction, but a
                guard predicate is cheap insurance against a stale claim)
            content_level: 'full' or 'envelope'
            source_hash: Hash of the exact text embedded
            settings_service: Read for the live-eligibility check's
                pipeline.live_max_age_days guard

        Returns:
            True if this worker still held the claim and the write landed
        """
        from mail_verdict.pipeline.enqueue import enqueue_pipeline_run_if_live_eligible
        from mail_verdict.queue.notify import WorkQueueNotifier

        async with self._db.session() as session:
            result = await session.execute(
                update(MessageEmbedding)
                .where(
                    MessageEmbedding.id == item_id,
                    MessageEmbedding.status == "claimed",
                    MessageEmbedding.claimed_by == worker_id,
                    MessageEmbedding.model == model,
                )
                .values(
                    status="done", embedding=embedding, content_level=content_level,
                    source_hash=source_hash, claimed_by=None, claimed_at=None,
                    lease_expires_at=None, updated_at=datetime.now(timezone.utc),
                )
                .returning(MessageEmbedding.account_id, MessageEmbedding.message_id)
            )
            row = result.one_or_none()
            if row is None:
                return False
            enqueued = await enqueue_pipeline_run_if_live_eligible(
                session, account_id=row.account_id, message_id=row.message_id,
                settings_service=settings_service,
            )
            if enqueued:
                await WorkQueueNotifier.notify(session, "pipeline")
            return True

    async def fail(
        self,
        item_id: uuid.UUID,
        *,
        worker_id: str,
        last_error: str,
        settings_service: SettingsService,
    ) -> bool:
        """
        Move a claimed row to 'failed' and, in the same transaction, gate
        the message's pipeline run on this terminal state (see the module
        docstring). The reconciler puts a failed row back in the queue
        later (requeue_failed) and skips it once it keeps failing.

        A message whose embedding can never succeed must still be
        classified rather than stranded forever waiting on a vector that
        will never exist -- reaching 'failed' is as terminal as reaching
        'done', so it opens the same gate. The classify stage sees no
        neighbour hints for it, and records that in its own trace.

        Args:
            item_id: Row to fail
            worker_id: Must match the row's current claimant
            last_error: Recorded on the row for the failure list
            settings_service: Read for the live-eligibility check's
                pipeline.live_max_age_days guard

        Returns:
            True if this worker still held the claim and the update landed
        """
        return await self._finish(
            item_id, status="failed", worker_id=worker_id, last_error=last_error,
            settings_service=settings_service,
        )

    async def skip(
        self,
        item_id: uuid.UUID,
        *,
        worker_id: str,
        reason: str,
        settings_service: SettingsService,
    ) -> bool:
        """
        Move a claimed row to 'skipped': it can never be embedded (its
        message is gone), so it is neither retried nor counted as failed.
        Opens the pipeline gate exactly like fail().

        Args:
            item_id: Row to skip
            worker_id: Must match the row's current claimant
            reason: Recorded as the row's last_error
            settings_service: Read for the live-eligibility check

        Returns:
            True if this worker still held the claim and the update landed
        """
        return await self._finish(
            item_id, status="skipped", worker_id=worker_id, last_error=reason,
            settings_service=settings_service,
        )

    async def _finish(
        self,
        item_id: uuid.UUID,
        *,
        status: str,
        worker_id: str,
        last_error: str,
        settings_service: SettingsService,
    ) -> bool:
        """Move a claimed row to a terminal non-vector status and open the
        pipeline gate in the same transaction."""
        from mail_verdict.pipeline.enqueue import enqueue_pipeline_run_if_live_eligible
        from mail_verdict.queue.notify import WorkQueueNotifier

        async with self._db.session() as session:
            result = await session.execute(
                update(MessageEmbedding)
                .where(
                    MessageEmbedding.id == item_id,
                    MessageEmbedding.status == "claimed",
                    MessageEmbedding.claimed_by == worker_id,
                )
                .values(
                    status=status, last_error=last_error, claimed_by=None, claimed_at=None,
                    lease_expires_at=None, updated_at=datetime.now(timezone.utc),
                )
                .returning(MessageEmbedding.account_id, MessageEmbedding.message_id)
            )
            row = result.one_or_none()
            if row is None:
                return False
            enqueued = await enqueue_pipeline_run_if_live_eligible(
                session, account_id=row.account_id, message_id=row.message_id,
                settings_service=settings_service,
            )
            if enqueued:
                await WorkQueueNotifier.notify(session, "pipeline")
            return True

    async def requeue_failed(
        self, *, model: str, max_rounds: int, base_seconds: float, cap_seconds: float,
    ) -> tuple[int, int]:
        """
        Heal failed rows: skip the ones that have used up their retry
        rounds, and put the others back in the queue once their wait is
        over.

        A row's wait before round n+1 is base_seconds * 2^n, at most
        cap_seconds, counted from the failure -- long enough that a provider
        outage which burned a row's quick attempts is over by then. A
        requeued row starts with fresh attempts; `retry_rounds` is what
        ends the cycle.

        Args:
            model: Embedding model whose rows to heal
            max_rounds: Rounds a failed row gets before it is skipped
            base_seconds: Wait before the first round
            cap_seconds: The longest wait between two rounds

        Returns:
            (rows put back in the queue, rows skipped)
        """
        async with self._db.session() as session:
            skipped = (await session.execute(
                update(MessageEmbedding)
                .where(
                    MessageEmbedding.model == model,
                    MessageEmbedding.status == "failed",
                    MessageEmbedding.retry_rounds >= max_rounds,
                )
                .values(status="skipped")
            )).rowcount or 0  # type: ignore[attr-defined]
            wait = func.least(
                literal(cap_seconds, Float),
                literal(base_seconds, Float) * func.power(2, MessageEmbedding.retry_rounds),
            ) * literal_column("interval '1 second'")
            requeued = (await session.execute(
                update(MessageEmbedding)
                .where(
                    MessageEmbedding.model == model,
                    MessageEmbedding.status == "failed",
                    MessageEmbedding.retry_rounds < max_rounds,
                    MessageEmbedding.updated_at + wait <= func.now(),
                )
                .values(
                    status="pending", attempts=0, retry_rounds=MessageEmbedding.retry_rounds + 1,
                    next_attempt_at=func.now(),
                )
            )).rowcount or 0  # type: ignore[attr-defined]
            return requeued, skipped

    async def revive_skipped(
        self, *, model: str, max_rounds: int, after_seconds: float,
    ) -> int:
        """
        Give a row that was skipped for failing through all its rounds a
        fresh set of them once it has been skipped for `after_seconds`: what
        made it fail (a provider outage, a model that was misconfigured, a
        bug since fixed) is often over by then, and nobody should have to
        press a refill. A row skipped because its message is gone has not
        used its rounds up and stays skipped.

        Args:
            model: Embedding model whose rows to revive
            max_rounds: Rounds a failed row gets (requeue_failed's own)
            after_seconds: How long a row stays skipped before its next try

        Returns:
            How many rows were put back
        """
        async with self._db.session() as session:
            return (await session.execute(
                update(MessageEmbedding)
                .where(
                    MessageEmbedding.model == model,
                    MessageEmbedding.status == "skipped",
                    MessageEmbedding.retry_rounds >= max_rounds,
                    MessageEmbedding.updated_at
                    + literal(after_seconds, Float) * literal_column("interval '1 second'")
                    <= func.now(),
                )
                .values(
                    status="pending", attempts=0, retry_rounds=0, next_attempt_at=func.now(),
                )
            )).rowcount or 0  # type: ignore[attr-defined]

    async def revive_failed(
        self, *, model: str, account_id: uuid.UUID | None = None,
    ) -> int:
        """
        Put every failed and skipped row back in the queue now, with its
        attempts and retry rounds reset -- the admin's manual refill, for a
        cause that has been fixed since the rows gave up.

        Args:
            model: Embedding model whose rows to revive
            account_id: Scope to one account, or None for every account

        Returns:
            How many rows were put back
        """
        async with self._db.session() as session:
            stmt = (
                update(MessageEmbedding)
                .where(
                    MessageEmbedding.model == model,
                    MessageEmbedding.status.in_(("failed", "skipped")),
                )
                .values(
                    status="pending", attempts=0, retry_rounds=0, next_attempt_at=func.now(),
                )
            )
            if account_id is not None:
                stmt = stmt.where(MessageEmbedding.account_id == account_id)
            return (await session.execute(stmt)).rowcount or 0  # type: ignore[attr-defined]

    async def status(
        self, *, model: str, account_id: uuid.UUID | None = None,
    ) -> EmbeddingStatus:
        """
        Coverage snapshot for one model -- see EmbeddingStatus's docstring
        for what each count means, and coverage is reachable/in_scope
        rather than encoded/in_scope, precisely so a join drift shows up
        here rather than only as an empty search.

        shadowed only covers headered mail (a message carrying a
        Message-ID header shares it with a sibling in another folder --
        the actual observed cause), the same limitation
        enqueue_missing_batch's own docstring already carries for the
        headerless-mail content-hash fallback: computing that hash for
        every in-scope message with no embedding would duplicate
        database/msg_key.py's algorithm in SQL for a case that, absent a
        header, is vanishingly unlikely to collide in the first place.

        Args:
            model: Embedding model to report on
            account_id: Scope to one account, or None for every account

        Returns:
            in_scope/encoded/pending/failed/skipped/reachable/unreachable/shadowed
            counts and the derived coverage ratio
        """
        async with self._db.session() as session:
            scope_stmt = (
                select(func.count())
                .select_from(Message)
                .join(Folder, Folder.id == Message.folder_id)
                .outerjoin(FolderPrefs, FolderPrefs.folder_id == Folder.id)
                .where(
                    Message.expunged_at.is_(None),
                    Folder.deleted_at.is_(None),
                    Folder.initial_sync_done.is_(True),
                    FolderPrefs.pipeline_enabled.is_not(False),
                )
            )
            if account_id is not None:
                scope_stmt = scope_stmt.where(Message.account_id == account_id)
            in_scope = (await session.execute(scope_stmt)).scalar_one()

            # A glaciered message has left `messages` entirely (D2's own
            # expunge), so the scope query above already excludes it --
            # without this, in_scope silently forgets a message the
            # instant it is glaciered, rather than continuing to count it
            # until it actually has a vector (design section 4.7).
            glacier_scope_stmt = (
                select(func.count())
                .select_from(GlacierMessage)
                .where(GlacierMessage.visible_at.is_not(None))
            )
            if account_id is not None:
                glacier_scope_stmt = glacier_scope_stmt.where(
                    GlacierMessage.account_id == account_id
                )
            in_scope += (await session.execute(glacier_scope_stmt)).scalar_one()

            counts_stmt = (
                select(
                    func.count().filter(MessageEmbedding.status == "done").label("encoded"),
                    func.count()
                    .filter(MessageEmbedding.status.in_(("pending", "claimed")))
                    .label("pending"),
                    func.count().filter(MessageEmbedding.status == "failed").label("failed"),
                    func.count().filter(MessageEmbedding.status == "skipped").label("skipped"),
                )
                .select_from(MessageEmbedding)
                .where(MessageEmbedding.model == model)
            )
            if account_id is not None:
                counts_stmt = counts_stmt.where(MessageEmbedding.account_id == account_id)
            counts = (await session.execute(counts_stmt)).one()

            done_hint_ids_stmt = select(MessageEmbedding.message_id).where(
                MessageEmbedding.model == model,
                MessageEmbedding.status == "done",
                MessageEmbedding.message_id.is_not(None),
            )
            if account_id is not None:
                done_hint_ids_stmt = done_hint_ids_stmt.where(
                    MessageEmbedding.account_id == account_id
                )
            done_hint_ids = {
                row[0]
                for row in (await session.execute(done_hint_ids_stmt)).all()
                if row[0] is not None
            }
            reachable = 0
            if done_hint_ids:
                reachable = len(await _live_message_ids(session, done_hint_ids))

            # A done row with a NULL hint is not automatically unreachable
            # -- design section 4.7's own case, a message glaciered after
            # (or before) being embedded, whose hint is NULL by design
            # rather than dead. Resolve it against glacier_messages by
            # its durable (account_id, msg_key) identity, the same
            # resolution semantic_search itself uses.
            null_hint_keys_stmt = select(
                MessageEmbedding.account_id, MessageEmbedding.msg_key,
            ).where(
                MessageEmbedding.model == model, MessageEmbedding.status == "done",
                MessageEmbedding.message_id.is_(None),
            )
            if account_id is not None:
                null_hint_keys_stmt = null_hint_keys_stmt.where(
                    MessageEmbedding.account_id == account_id
                )
            null_hint_keys = (await session.execute(null_hint_keys_stmt)).all()
            if null_hint_keys:
                glacier_reachable_stmt = select(
                    func.count(func.distinct(
                        tuple_(GlacierMessage.account_id, GlacierMessage.msg_key)
                    ))
                ).where(
                    GlacierMessage.visible_at.is_not(None),
                    tuple_(GlacierMessage.account_id, GlacierMessage.msg_key).in_(
                        [(row.account_id, row.msg_key) for row in null_hint_keys]
                    ),
                )
                reachable += (await session.execute(glacier_reachable_stmt)).scalar_one()

            unreachable = counts.encoded - reachable

            # An in-scope, headered message with no embedding of its own,
            # whose header is shared by a live sibling that DOES hold the
            # current-model embedding -- the durable-drift scenario
            # embeddings/search.py's module docstring and
            # enqueue_missing_batch's repoint guard both describe.
            own_embedding_exists = (
                select(MessageEmbedding.id)
                .where(
                    MessageEmbedding.account_id == Message.account_id,
                    MessageEmbedding.message_id == Message.id,
                    MessageEmbedding.model == model,
                )
                .exists()
            )
            shadowed_stmt = (
                select(func.count())
                .select_from(Message)
                .join(Folder, Folder.id == Message.folder_id)
                .outerjoin(FolderPrefs, FolderPrefs.folder_id == Folder.id)
                .where(
                    Message.expunged_at.is_(None),
                    Folder.deleted_at.is_(None),
                    Folder.initial_sync_done.is_(True),
                    FolderPrefs.pipeline_enabled.is_not(False),
                    Message.message_id.is_not(None),
                    ~own_embedding_exists,
                    _sibling_holds_embedding(model),
                )
            )
            if account_id is not None:
                shadowed_stmt = shadowed_stmt.where(Message.account_id == account_id)
            shadowed = (await session.execute(shadowed_stmt)).scalar_one()

            return EmbeddingStatus(
                model=model, in_scope=in_scope,
                encoded=counts.encoded, pending=counts.pending, failed=counts.failed,
                skipped=counts.skipped, reachable=reachable, unreachable=unreachable,
                shadowed=shadowed,
            )

    async def status_for_accounts(
        self, *, model: str, account_ids: Collection[uuid.UUID],
    ) -> EmbeddingStatus:
        """
        status() summed over exactly these accounts -- a person's coverage
        across their own mail, with nothing of anyone else's in it. No
        accounts is an empty snapshot (coverage 1.0), not the whole instance.
        """
        parts = [await self.status(model=model, account_id=a) for a in sorted(account_ids)]
        return EmbeddingStatus(
            model=model,
            in_scope=sum(p.in_scope for p in parts),
            encoded=sum(p.encoded for p in parts),
            pending=sum(p.pending for p in parts),
            failed=sum(p.failed for p in parts),
            skipped=sum(p.skipped for p in parts),
            reachable=sum(p.reachable for p in parts),
            unreachable=sum(p.unreachable for p in parts),
            shadowed=sum(p.shadowed for p in parts),
        )

    async def fill_missing_received_at(self) -> int:
        """
        Copy received_at onto embedding rows that lack it although their
        message has one: rows written by a build that did not set it, between
        a migration's backfill and that build being replaced. Without it such
        a row never matches a time window on the index path. Live messages
        are found through the join hint, glaciered ones through msg_key.

        Returns:
            How many rows were filled
        """
        async with self._db.session() as session:
            live = await session.execute(
                update(MessageEmbedding)
                .where(
                    MessageEmbedding.received_at.is_(None),
                    MessageEmbedding.account_id == Message.account_id,
                    MessageEmbedding.message_id == Message.id,
                    Message.received_at.is_not(None),
                )
                .values(received_at=Message.received_at)
            )
            glacier = await session.execute(
                update(MessageEmbedding)
                .where(
                    MessageEmbedding.received_at.is_(None),
                    MessageEmbedding.message_id.is_(None),
                    MessageEmbedding.account_id == GlacierMessage.account_id,
                    MessageEmbedding.msg_key == GlacierMessage.msg_key,
                    GlacierMessage.received_at.is_not(None),
                )
                .values(received_at=GlacierMessage.received_at)
            )
        return (live.rowcount or 0) + (glacier.rowcount or 0)  # type: ignore[attr-defined]

    async def prune_models_other_than(
        self, keep: Collection[str], *, batch_size: int = _PRUNE_BATCH_SIZE,
    ) -> int:
        """
        Delete the embeddings of every model not named in `keep`, in
        batches that each commit on their own. A row a worker currently
        holds a claim on is left for a later call.

        Args:
            keep: The models whose rows stay (the active and the target)
            batch_size: Rows deleted per statement

        Returns:
            How many rows were deleted
        """
        deleted = 0
        while True:
            async with self._db.session() as session:
                batch = select(MessageEmbedding.id).where(
                    MessageEmbedding.model.not_in(list(keep)),
                    MessageEmbedding.status != "claimed",
                ).limit(batch_size)
                result = await session.execute(
                    delete(MessageEmbedding).where(MessageEmbedding.id.in_(batch))
                )
                removed = result.rowcount or 0  # type: ignore[attr-defined]
            deleted += removed
            if removed < batch_size:
                return deleted

    async def cutover_readiness(
        self, *, target_model: str, active_model: str,
    ) -> CutoverReadiness:
        """
        See CutoverReadiness's own docstring for the predicate.

        Args:
            target_model: The model a migration is filling toward
            active_model: The model currently serving search

        Returns:
            Whether the target is ready, both models' coverage
            snapshots, and the reason when it isn't
        """
        target = await self.status(model=target_model)
        active = await self.status(model=active_model)
        if target.outstanding > 0:
            return CutoverReadiness(
                ready=False, target=target, active=active,
                blocked_reason=(
                    f"{target.outstanding} message(s) not yet tried under the target model"
                ),
            )
        if target.reachable < active.reachable:
            return CutoverReadiness(
                ready=False, target=target, active=active,
                blocked_reason=(
                    f"target model reaches {target.reachable} message(s), fewer than the "
                    f"{active.reachable} the active model already reaches"
                ),
            )
        return CutoverReadiness(ready=True, target=target, active=active, blocked_reason=None)
