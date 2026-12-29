"""
Turning a live message arrival into an embedding enqueue, the gate that
gives that embedding's terminal state a `pipeline_runs` row, and the
watermark and reconciliation that cover the gap a listener reconnect
leaves behind.

Embedding strictly precedes the pipeline: `enqueue_live_arrival` enqueues
a `message_embeddings` row, never a `pipeline_runs` row directly. Only
`enqueue_pipeline_run_if_live_eligible`, called from
embeddings/repository.py inside the same transaction that moves an
embedding to 'done' or 'failed', ever inserts into `pipeline_runs`. The
embedding and classification calls may run against entirely different
providers -- `ai` and `semantic` are independently selectable settings --
but gating on the embedding's own terminal state costs nothing regardless:
a message whose embedding permanently fails still reaches the gate on that
failure, so it is still classified, just without neighbour hints. An
unrelated semantic-provider outage only delays classification behind its
own retries, never blocks it, and the gate still buys the invariant that
everything in the pipeline queue has a vector.

The pipeline is triggered by arrival only: `message`/`insert` with
`origin = "sync"`, and nothing else -- never a `message`/`update`. A
stage reacting to a folder-move update would also see the update its own
Move effect just made, since `origin` distinguishes PostIMAP's writes
from this application's, not the pipeline's own write from a user's a
moment later; a stage that reacted to moves would be one edit away from
looping on itself. Reacting to arrival only removes the possibility
rather than guarding against it.

Reconciliation exists because a listener reconnect loses any NOTIFY fired
during the gap (postimap/listener.py's own docstring says so). A
set-difference query finds what was missed, but a set-difference query
alone cannot tell "arrived while disconnected" (must be enqueued) from
"historical mail" (must never be) -- that is what the watermark in
pipeline_folder_state is for. It also respects the embedding gate: it
only enqueues a run for a message whose current-model embedding has
already reached a terminal state, never for one still pending.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, literal_column, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from mail_verdict.auth.scope import Scope
from mail_verdict.database.envelope import Envelope
from mail_verdict.database.models import AccountOwner, Message, PipelineRun
from mail_verdict.pipeline.scope import FOLDER_IN_PIPELINE_SCOPE_SQL
from mail_verdict.queue.notify import WorkQueueNotifier
from mail_verdict.seal.keys import sealing_for
from mail_verdict.seal.types import opened
from mail_verdict.settings.defaults import SETTING_DEFAULTS, SettingCategory

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.postimap.listener import PostimapEvent
    from mail_verdict.settings.service import SettingsService

logger = logging.getLogger(__name__)

# Distinct from queue/manager.py's own reclaim-timer lock key (761_034_221)
# and from any future sweep controller's -- every ReconciliationTimer in
# the process must pick a key nothing else uses.
RECONCILE_LOCK_KEY = 761_034_331

RECONCILE_INTERVAL_SECONDS = 30.0
_RECONCILE_BATCH_SIZE = 200


async def _insert_live_run(
    session: AsyncSession, *, account_id: uuid.UUID, msg_key: bytes, message_id: uuid.UUID,
    envelope: dict[str, Any],
) -> bool:
    """
    Queue the run of a message, once for good.

    A UIDVALIDITY resync mirrors mail that already has a run as a new row. Its
    msg_key is unchanged, so the existing run is found and pointed at the new
    row -- what GET /api/mails/{id}/runs joins on -- instead of being left
    stale.

    Returns:
        Whether there was none yet
    """
    row = {
        "account_id": account_id, "msg_key": msg_key, "message_id": message_id,
        "from_addr": Envelope.of(envelope).from_addr,
        "user_id": select(AccountOwner.user_id).where(
            AccountOwner.account_id == account_id
        ).scalar_subquery(),
        "dedup_key": "live", "origin": "live", "apply": True, "priority": 0,
    }
    insert = pg_insert(PipelineRun).values(**row)
    inserted = await session.scalar(
        insert.on_conflict_do_update(
            index_elements=["account_id", "msg_key", "dedup_key"],
            set_={"message_id": insert.excluded.message_id},
            where=PipelineRun.message_id.is_distinct_from(insert.excluded.message_id),
        ).returning(literal_column("(xmax = 0)", Boolean))
    )
    return bool(inserted)


async def enqueue_live_arrival(
    db: DatabaseConnection, event: PostimapEvent, settings_service: SettingsService,
) -> None:
    """
    Enqueue an embedding for a message that just arrived, if it is
    embeddable at all. Called directly from the `message`/`insert` branch
    of the postimap_events dispatcher -- never from an `update`.

    Deliberately not the pipeline-scope gate (pipeline/scope.py's roles):
    embeddings serve semantic search across every folder, the same
    breadth the backfill reconciler already gives them
    (embeddings/worker.py). The one exception is a folder switched off
    with folder_prefs.pipeline_enabled, which EmbeddingRepository.
    enqueue_one honours. The narrower pipeline scope is enforced once,
    at the second enqueue in enqueue_pipeline_run_if_live_eligible, so it
    cannot drift between the two gates.

    Priority 0, ahead of the backfill sweep's 100, so live mail's
    embedding -- and everything waiting on it -- is never stuck behind a
    backlog.
    """
    from mail_verdict.embeddings.repository import EmbeddingRepository

    try:
        message_id = uuid.UUID(event.id)
        account_id = uuid.UUID(event.account_id)
    except ValueError:
        logger.warning("Invalid message insert payload: %s", event)
        return

    semantic_settings = (
        settings_service.get("semantic") if settings_service.has_category("semantic")
        else SETTING_DEFAULTS[SettingCategory.SEMANTIC]
    )
    model = str(semantic_settings["model"])

    embedding_repo = EmbeddingRepository(db)
    inserted = await embedding_repo.enqueue_one(
        account_id=account_id, message_id=message_id, model=model, priority=0,
    )
    if inserted:
        async with db.session() as session:
            await WorkQueueNotifier.notify(session, "embeddings")


async def _select_live_eligible_row(
    session: AsyncSession, *, account_id: uuid.UUID, message_id: uuid.UUID, max_age_days: int,
) -> Any:
    """
    The live-eligibility predicate itself, shared by every caller that
    needs to know whether a message can still ever produce a
    `pipeline_runs` row: the message's folder carries our watermark
    (pipeline_folder_state), the message arrived after it, and it is not
    older than `pipeline.live_max_age_days` -- the secondary guard
    against a missing or stale watermark reclassifying old mail.

    Deliberately silent on embedding state -- unlike
    `enqueue_pipeline_run_if_live_eligible`, which only ever runs once
    the embedding transaction it shares a caller with has already
    reached one, `alerts/dispatch.py` needs the answer before an
    embedding has even been enqueued. Folding embedding state into this
    query would make it lie for that caller rather than merely being
    silent about a state it does not yet have an opinion on.

    The message asked about is not always the copy that qualifies: a server
    that files one message under several folders (Gmail's labels and All
    Mail) gives it a row in each, and the embedding keeps a single row for
    all of them. So the answer is the first qualifying copy sharing the
    message's msg_key, the asked-about one first -- mail that
    arrived in the inbox is classified even when its embedding was written
    for its copy in All Mail.

    Returns the copy that qualified, None otherwise -- None is also the answer for
    "this message is gone", since an expunged message and one that will
    never be pipeline-live-eligible mean exactly the same thing to every
    caller of this.
    """
    row = await session.execute(
        opened(text(
            f"""
            SELECT m.id, m.msg_key, m.envelope
            FROM messages src
            JOIN messages m ON m.account_id = src.account_id
                AND (m.id = src.id
                     OR m.msg_key = src.msg_key)
            JOIN folders f ON f.id = m.folder_id
            JOIN pipeline_folder_state s ON s.folder_id = f.id
            LEFT JOIN folder_prefs fp ON fp.folder_id = f.id
            WHERE src.id = :message_id AND src.account_id = :account_id
              AND m.expunged_at IS NULL AND m.is_draft = false AND f.deleted_at IS NULL
              AND {FOLDER_IN_PIPELINE_SCOPE_SQL}
              AND s.backfill_completed_at IS NOT NULL
              AND m.created_at > s.backfill_completed_at
              AND m.received_at > now() - make_interval(days => :max_age_days)
            ORDER BY (m.id = src.id) DESC, m.received_at, m.id
            LIMIT 1
            """
        ), Message.envelope),
        {"message_id": message_id, "account_id": account_id, "max_age_days": max_age_days},
    )
    return row.one_or_none()


def _max_age_days(settings_service: SettingsService) -> int:
    pipeline_settings = (
        settings_service.get("pipeline") if settings_service.has_category("pipeline") else {}
    )
    return int(pipeline_settings.get("live_max_age_days", 7))


async def is_live_pipeline_possible(
    db: DatabaseConnection,
    *,
    account_id: uuid.UUID,
    message_id: uuid.UUID,
    settings_service: SettingsService,
) -> bool:
    """
    Whether a `pipeline_runs` row can still ever be created for this
    message -- the same predicate `enqueue_pipeline_run_if_live_eligible`
    checks once the embedding reaches a terminal state, evaluated here
    for a caller that needs the answer immediately, before that state
    exists (`alerts/dispatch.py`, to decide whether waiting for one is
    worth it at all). One definition, shared by both: a caller
    re-deriving only part of it -- a folder's role, say, without the
    watermark or the age limit -- is exactly how a notification ended up
    waiting out its full timeout for a message the pipeline was never
    going to touch.

    False means no run will ever exist for this message; a caller
    waiting on one should stop and act now instead.
    """
    async with db.session() as session:
        result = await _select_live_eligible_row(
            session, account_id=account_id, message_id=message_id,
            max_age_days=_max_age_days(settings_service),
        )
    return result is not None


async def enqueue_pipeline_run_if_live_eligible(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    message_id: uuid.UUID | None,
    settings_service: SettingsService,
) -> bool:
    """
    The pipeline half of the embedding gate. Called by
    embeddings/repository.py inside the same transaction that moves a
    message_embeddings row to 'done' or 'failed' -- never called directly,
    and never opens its own session, so the two writes commit or roll back
    together and the second enqueue can never be lost independently of the
    first.

    Live-eligible mirrors reconcile_once's own definition exactly, since
    both answer the same question at different moments -- see
    _select_live_eligible_row for what "eligible" means. A message that
    fails this check produces no row and no explanation, the same "never
    existed" convention the old direct enqueue used, since scope was
    never in doubt (see the module docstring).

    Returns:
        True if a new row was inserted -- the caller notifies "pipeline"
    """
    if message_id is None:
        return False

    result = await _select_live_eligible_row(
        session, account_id=account_id, message_id=message_id,
        max_age_days=_max_age_days(settings_service),
    )
    if result is None:
        return False

    return await _insert_live_run(
        session, account_id=account_id, msg_key=result.msg_key, message_id=result.id,
        envelope=result.envelope,
    )


async def record_folder_watermark(db: DatabaseConnection, event: PostimapEvent) -> None:
    """
    Record the watermark for a folder's first full sync completing.

    Called from the `folder`/`sync_complete` branch of the postimap_events
    dispatcher when `event.backfill` is true -- the one-time signal that
    this folder's backfill just finished, per PostIMAP's consumer
    contract. A later resync of an already-synced folder does not repeat
    this event, which is exactly right: the watermark should never move
    backward or reset.

    The watermark is read from `folders.last_synced_at` rather than taken
    as `now()` on this side. This handler runs asynchronously -- NOTIFY
    delivery plus the listener's own dispatch queue -- so `now()` here is
    always later than the moment PostIMAP actually finished the backfill,
    by however long that gap happens to be. Any message PostIMAP inserts
    in that gap gets a `created_at` earlier than a watermark taken from
    this side's clock and is permanently excluded from
    `enqueue_pipeline_run_if_live_eligible` and `reconcile_once` alike,
    since both compare against the same stored value and it is never
    moved once set.

    `last_synced_at` is PostIMAP's own clock, and unlike `updated_at` it
    is not touched by the per-message trigger that maintains
    `total_count`/`unread_count` on every message insert -- PostIMAP sets
    it once per sync cycle, in `updateFolderState`, before the
    `initial_sync_done` flip that fires this event, and not again until
    the folder's next periodic cycle. A live message landing in the gap
    this handler is racing against therefore cannot have already pushed
    the watermark forward to its own arrival time the way `updated_at`
    would.
    """
    if not event.backfill:
        return
    try:
        folder_id = uuid.UUID(event.folder_id) if event.folder_id else uuid.UUID(event.id)
        account_id = uuid.UUID(event.account_id)
    except ValueError:
        logger.warning("Invalid ids in a folder sync_complete event")
        return

    async with db.session() as session:
        await session.execute(
            text(
                """
                INSERT INTO pipeline_folder_state
                    (folder_id, user_id, account_id, backfill_completed_at)
                SELECT f.id, o.user_id, f.account_id, f.last_synced_at
                FROM folders f JOIN account_owners o ON o.account_id = f.account_id
                WHERE f.id = :folder_id AND f.account_id = :account_id
                ON CONFLICT (folder_id) DO UPDATE
                    SET backfill_completed_at = COALESCE(
                        pipeline_folder_state.backfill_completed_at, EXCLUDED.backfill_completed_at
                    )
                """
            ),
            {"folder_id": folder_id, "account_id": account_id},
        )


async def reconcile_once(
    db: DatabaseConnection, settings_service: SettingsService, scope: Scope,
) -> None:
    """
    Find one person's live-eligible messages with a terminal embedding and no pipeline
    run yet, and enqueue them -- the gap a listener reconnect leaves,
    bounded to one batch per tick so a very large gap does not hold the
    advisory lock for long.

    Live-eligible: the message's folder has a watermark, the message
    arrived after it, and it is not older than `pipeline.live_max_age_days`
    -- a secondary guard against a missing or stale watermark quietly
    reclassifying an entire mailbox. The same definition
    enqueue_pipeline_run_if_live_eligible applies at the embedding's own
    terminal transition; this query additionally requires that terminal
    state to already exist, since a listener gap can just as easily have
    lost the message's arrival before its embedding was ever enqueued --
    the embeddings backfill reconciler (embeddings/worker.py) is what
    eventually gives it one, and this pass then finds it on a later tick.
    A message whose embedding is still pending is left for that
    transition to enqueue instead, never enqueued here ahead of it.
    """
    pipeline_settings = (
        settings_service.get("pipeline") if settings_service.has_category("pipeline") else {}
    )
    max_age_days = int(pipeline_settings.get("live_max_age_days", 7))
    semantic_settings = (
        settings_service.get("semantic") if settings_service.has_category("semantic")
        else SETTING_DEFAULTS[SettingCategory.SEMANTIC]
    )
    embedding_model = str(semantic_settings["model"])

    async with db.session() as session:
        rows = await session.execute(
            text(
                f"""
                SELECT m.id, m.account_id
                FROM messages m
                JOIN folders f ON f.id = m.folder_id
                JOIN pipeline_folder_state s ON s.folder_id = f.id
                JOIN message_embeddings me ON me.account_id = m.account_id
                    AND me.message_id = m.id AND me.model = :embedding_model
                    AND me.status IN ('done', 'failed')
                LEFT JOIN folder_prefs fp ON fp.folder_id = f.id
                WHERE m.account_id = ANY(:accounts)
                  AND m.expunged_at IS NULL
                  AND m.is_draft = false
                  AND f.deleted_at IS NULL
                  AND {FOLDER_IN_PIPELINE_SCOPE_SQL}
                  AND s.backfill_completed_at IS NOT NULL
                  AND m.created_at > s.backfill_completed_at
                  AND m.received_at > now() - make_interval(days => :max_age_days)
                  AND NOT EXISTS (
                        SELECT 1 FROM pipeline_runs r
                        WHERE r.account_id = m.account_id AND r.message_id = m.id
                            AND r.dedup_key = 'live'
                  )
                ORDER BY m.received_at
                LIMIT :batch
                """
            ),
            {
                "max_age_days": max_age_days, "embedding_model": embedding_model,
                "batch": _RECONCILE_BATCH_SIZE, "accounts": list(scope.account_ids),
            },
        )
        candidates: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
        for row in rows:
            candidates[row.account_id].append(row.id)

    newly_inserted = 0
    for account_id, message_ids in candidates.items():
        with sealing_for(account_id):
            newly_inserted += await _enqueue_candidates(db, message_ids)
    if candidates:
        logger.info(
            "Reconciliation pass",
            extra={
                "candidates": sum(map(len, candidates.values())), "newly_enqueued": newly_inserted,
            },
        )


async def _enqueue_candidates(db: DatabaseConnection, message_ids: list[uuid.UUID]) -> int:
    """
    Enqueue one account's candidates, returning how many got a new run.

    The candidate query's anti-join is on message_id, which is wrong for the
    resync case: msg_key is the durable identity. The insert settles it, and
    pointing the existing run at the new row is what makes the anti-join
    converge on the next tick instead of selecting the message forever.
    """
    newly_inserted = 0
    async with db.session() as session:
        rows = await session.execute(
            select(Message.id, Message.account_id, Message.msg_key, Message.envelope)
            .where(Message.id.in_(message_ids)).order_by(Message.received_at)
        )
        for row in rows.all():
            newly_inserted += await _insert_live_run(
                session, account_id=row.account_id, msg_key=row.msg_key, message_id=row.id,
                envelope=row.envelope,
            )
        if newly_inserted:
            await WorkQueueNotifier.notify(session, "pipeline")
    return newly_inserted
