"""
From mail that arrived to a run the pipeline works.

A run is made for one reason only: PostIMAP's journal says that a message was
mirrored as new (`enqueue_live_arrival`). The journal keeps its lines while the
server is down or the person is locked, a folder's first sync writes none, and
mail mirrored again is marked as such. So however long a pause was, every
message of it gets its run afterwards, and nothing else ever makes one: a
folder switched on later, a folder the mail server renumbered or an account
added again set no old mail off.

Mail another client moves or imports is a new line too, and is not new mail
(`_LIVE_COPY`): it is recognised by a copy that was here before, in the mirror
or the archive, or by having arrived before its folder was watched.

The run is made `waiting` and becomes claimable once the message's embedding is
finished, in the transaction that finishes it (`release_waiting_run`, called by
embeddings/repository.py), so the classify stage finds the message's neighbours.
A permanently failed embedding releases it as well: the message is then judged
without them. So is the mail of a person who has not agreed to the embeddings
provider: their embeddings wait, their mail does not. `reconcile_once` releases
what that transaction could not, such as a run whose message has no embedding to
wait for.

The run keeps the folder its message arrived in, which is how one that is worked
hours later knows mail a person has filed since (pipeline/runner.py).

Only an insert makes a run, never an update: a stage reacting to a move would
see the move it just made itself, and `origin` cannot tell the two apart.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, literal_column, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from mail_verdict.auth.ownership import owner_of_account
from mail_verdict.auth.scope import Scope
from mail_verdict.core.folder_roles import EFFECTIVE_ROLE_SQL
from mail_verdict.core.provider_address import provider_address
from mail_verdict.database.envelope import Envelope
from mail_verdict.database.models import Message, PipelineRun
from mail_verdict.database.owner import owner_of
from mail_verdict.pipeline.contracts import NO_ANSWER
from mail_verdict.pipeline.scope import FOLDER_IN_PIPELINE_SCOPE_SQL
from mail_verdict.postimap.journal import arrivals_since
from mail_verdict.queue.notify import WorkQueueNotifier
from mail_verdict.seal.types import opened
from mail_verdict.settings import agreements

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.postimap.listener import PostimapEvent
    from mail_verdict.settings.service import SettingsService

logger = logging.getLogger(__name__)

# Names the reader's position in the journal: never change it.
READER = "pipeline"

RECONCILE_LOCK_KEY = 761_034_331
RECONCILE_INTERVAL_SECONDS = 30.0

# A run whose message is not embedded yet. The queue claims `pending` only.
WAITING = "waiting"

# Folders of one account are copied one after another, so two copies of one new
# message can appear some time apart. A copy that is older than this was here
# before.
SAME_ARRIVAL = timedelta(hours=1)

# The copy of a message to run the pipeline on, if it is new. A server that
# files one message under several folders (Gmail's labels and All Mail) gives it
# a row in each, and any of them may be asked about: the answer is the first one
# in a folder the pipeline runs on, the asked-about one first. None is also the
# answer for a message that is gone.
_LIVE_COPY = f"""
    SELECT m.id, m.account_id, m.msg_key, m.envelope, m.folder_id,
           src.folder_id AS source_folder_id, src.expunged_at IS NOT NULL AS source_gone
    FROM messages src
    JOIN messages m ON m.account_id = src.account_id AND m.msg_key = src.msg_key
    JOIN folders f ON f.id = m.folder_id
    JOIN pipeline_folder_state s ON s.folder_id = f.id
    LEFT JOIN folder_prefs fp ON fp.folder_id = f.id
    WHERE src.id = :message_id AND src.account_id = :account_id
      AND m.expunged_at IS NULL AND m.is_draft = false AND f.deleted_at IS NULL
      AND {FOLDER_IN_PIPELINE_SCOPE_SQL}
      -- Mail from before the folder was watched was brought here by somebody.
      AND m.arrived_at > s.backfill_completed_at - interval '1 day'
      -- A copy that was here before: another client moved or copied the message.
      -- Out of Junk however recently, or it would be judged against the person.
      AND NOT EXISTS (
          SELECT 1 FROM messages k
          JOIN folders f ON f.id = k.folder_id
          LEFT JOIN folder_prefs fp ON fp.folder_id = f.id
          WHERE k.account_id = src.account_id AND k.msg_key = src.msg_key AND k.id <> src.id
            AND (k.created_at < src.created_at - CAST(:same_arrival AS interval)
                 OR (k.created_at < src.created_at AND {EFFECTIVE_ROLE_SQL} = 'junk'))
      )
      AND NOT EXISTS (
          SELECT 1 FROM glacier_messages g
          WHERE g.account_id = src.account_id AND g.msg_key = src.msg_key
      )
    ORDER BY (m.id = src.id) DESC, m.received_at, m.id
    LIMIT 1
"""


async def _live_copy(session: AsyncSession, account_id: uuid.UUID, message_id: uuid.UUID) -> Any:
    result = await session.execute(
        opened(text(_LIVE_COPY), Message.envelope),
        {"message_id": message_id, "account_id": account_id, "same_arrival": SAME_ARRIVAL},
    )
    return result.one_or_none()


async def is_live_pipeline_possible(
    db: DatabaseConnection,
    *,
    account_id: uuid.UUID,
    message_id: uuid.UUID,
    settings_service: SettingsService,
) -> bool:
    """
    Whether a message that just arrived gets a run -- the predicate
    `note_arrival` goes by, for a caller that has to know before the run exists
    (`alerts/dispatch.py`, to decide whether waiting for one is worth it).
    """
    async with db.session() as session:
        return await _live_copy(session, account_id, message_id) is not None


async def note_arrival(
    session: AsyncSession, *, account_id: uuid.UUID, message_id: uuid.UUID,
    folder_id: uuid.UUID | None = None,
) -> bool:
    """
    Make the run of a message that arrived, once for good, waiting for its
    embedding.

    Args:
        session: Active AsyncSession (caller commits)
        account_id: The account it arrived on
        message_id: The row it was mirrored as
        folder_id: The folder it was mirrored into, which the row may have
            left since; where it is now when not given

    Returns:
        Whether there was none yet
    """
    copy = await _live_copy(session, account_id, message_id)
    if copy is None:
        return False
    # A copy that stands in for a row that is gone was moved out of the folder
    # the mail arrived in; one beside it arrived where it is.
    arrived_in = (
        folder_id or copy.source_folder_id
        if copy.id == message_id or copy.source_gone else copy.folder_id
    )
    insert = pg_insert(PipelineRun).values(
        account_id=account_id, msg_key=copy.msg_key, message_id=copy.id, folder_id=arrived_in,
        from_addr=Envelope.of(copy.envelope).from_addr, user_id=owner_of(account_id),
        dedup_key="live", origin="live", apply=True, priority=0, status=WAITING,
    )
    inserted = await session.scalar(
        insert.on_conflict_do_update(
            index_elements=["account_id", "msg_key", "dedup_key"],
            set_={
                "message_id": insert.excluded.message_id,
                "folder_id": insert.excluded.folder_id,
            },
            where=PipelineRun.message_id.is_distinct_from(insert.excluded.message_id),
        ).returning(literal_column("(xmax = 0)", Boolean))
    )
    return bool(inserted)


async def follow_new_row(
    session: AsyncSession, *, account_id: uuid.UUID, message_id: uuid.UUID,
) -> None:
    """
    Point a message's runs and verdicts at its new row, where the row they name
    is gone: the server renumbered the folder, or another client moved the
    message. A person's ruling is read by the row it names.
    """
    for table, column in (("pipeline_runs", "message_id"), ("verdicts", "mail_id")):
        await session.execute(
            text(
                f"""
                UPDATE {table} t SET {column} = m.id
                FROM messages m
                WHERE m.id = :message_id AND m.account_id = :account_id
                  AND m.expunged_at IS NULL
                  AND t.account_id = m.account_id AND t.msg_key = m.msg_key
                  AND t.{column} IS DISTINCT FROM m.id
                  AND NOT EXISTS (
                      SELECT 1 FROM messages o WHERE o.id = t.{column} AND o.expunged_at IS NULL
                  )
                  AND NOT EXISTS (SELECT 1 FROM glacier_messages g WHERE g.id = t.{column})
                """
            ),
            {"message_id": message_id, "account_id": account_id},
        )


async def enqueue_live_arrival(
    db: DatabaseConnection, event: PostimapEvent, settings_service: SettingsService,
) -> None:
    """
    Act on one line saying that a message was mirrored. Runs twice without harm.

    The run is stored before the embedding is queued, so the transaction that
    finishes the embedding finds it.

    The embedding is not limited to the pipeline's folders: it serves search
    over all of them. A folder switched off is the exception, which
    EmbeddingRepository.enqueue_one honours. It goes ahead of the backfill's
    (priority 100), so new mail never waits behind a backlog.
    """
    from mail_verdict.embeddings.repository import EmbeddingRepository

    message_id, account_id = uuid.UUID(event.id), uuid.UUID(event.account_id)
    async with db.session() as session:
        await follow_new_row(session, account_id=account_id, message_id=message_id)
        if not event.replay:
            await note_arrival(
                session, account_id=account_id, message_id=message_id,
                folder_id=uuid.UUID(event.folder_id) if event.folder_id else None,
            )
    if event.replay:
        return

    queued = await EmbeddingRepository(db).enqueue_one(
        account_id=account_id, message_id=message_id,
        model=str(settings_service.get("semantic")["model"]), priority=0,
    )
    async with db.session() as session:
        owner = await owner_of_account(session, account_id)
    on_hold = owner is not None and await _embedding_on_hold(db, settings_service, owner)
    async with db.session() as session:
        if queued and not on_hold:
            await WorkQueueNotifier.notify(session, "embeddings")
        # Embedded before this line was read, or not to be embedded at all.
        elif await _release_unless_embedding(
            session, settings_service, [account_id], message_id=message_id, on_hold=on_hold,
        ):
            await WorkQueueNotifier.notify(session, "pipeline")


async def catch_up(
    db: DatabaseConnection, settings_service: SettingsService, account_id: uuid.UUID,
) -> None:
    """Make up for lines of the journal that are gone: folders whose first sync
    ended meanwhile, and the mail that arrived."""
    async with db.session() as session:
        await session.execute(
            text(
                """
                INSERT INTO pipeline_folder_state
                    (folder_id, user_id, account_id, backfill_completed_at)
                SELECT f.id, o.user_id, f.account_id, f.last_synced_at
                FROM folders f JOIN account_owners o ON o.account_id = f.account_id
                WHERE f.account_id = :account_id AND f.initial_sync_done
                  AND f.deleted_at IS NULL AND f.last_synced_at IS NOT NULL
                ON CONFLICT (folder_id) DO NOTHING
                """
            ),
            {"account_id": account_id},
        )
        missed = await arrivals_since(session, READER, account_id)
    for event in missed:
        await enqueue_live_arrival(db, event, settings_service)


async def release_waiting_run(
    session: AsyncSession, *, account_id: uuid.UUID, message_id: uuid.UUID | None,
) -> bool:
    """
    Let the run of a message whose embedding is finished be worked. Called in
    the transaction that finishes it, so that the two commit together; a
    message whose row is gone by then is left to `reconcile_once`.

    Returns:
        Whether a run became claimable -- the caller notifies "pipeline"
    """
    result = await session.execute(
        text(
            """
            UPDATE pipeline_runs r SET status = 'pending', next_attempt_at = now()
            FROM messages m
            WHERE m.id = :message_id AND m.account_id = :account_id
              AND r.account_id = m.account_id AND r.msg_key = m.msg_key
              AND r.dedup_key = 'live' AND r.status = :waiting
            """
        ),
        {"message_id": message_id, "account_id": account_id, "waiting": WAITING},
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def _embedding_on_hold(
    db: DatabaseConnection, settings_service: SettingsService, user_id: uuid.UUID,
) -> bool:
    """Whether nothing of this person is embedded, since they have not agreed
    to the provider."""
    semantic = settings_service.get("semantic")
    address = provider_address(str(semantic["provider"]), semantic["base_url"])
    return address not in await agreements.agreed_by(db, user_id)


async def _release_unless_embedding(
    session: AsyncSession, settings_service: SettingsService, account_ids: list[uuid.UUID], *,
    message_id: uuid.UUID | None = None, on_hold: bool,
) -> int:
    """Let the waiting runs of these accounts, or of one message of theirs, be
    worked unless the message is still to be embedded with the configured model;
    all of them while the person's embeddings are on hold. Returns how many."""
    result = await session.execute(
        text(
            """
            UPDATE pipeline_runs r SET status = 'pending', next_attempt_at = now()
            WHERE r.account_id = ANY(:accounts) AND r.status = :waiting
              AND (CAST(:message_id AS uuid) IS NULL OR r.msg_key = (
                  SELECT m.msg_key FROM messages m WHERE m.id = CAST(:message_id AS uuid)
              ))
              AND (:on_hold OR NOT EXISTS (
                  SELECT 1 FROM message_embeddings me
                  WHERE me.account_id = r.account_id AND me.msg_key = r.msg_key
                    AND me.status IN ('pending', 'claimed') AND me.model = :model
              ))
            """
        ),
        {
            "accounts": account_ids, "waiting": WAITING, "message_id": message_id,
            "model": str(settings_service.get("semantic")["model"]), "on_hold": on_hold,
        },
    )
    released: int = result.rowcount  # type: ignore[attr-defined]
    return released


async def record_folder_watermark(db: DatabaseConnection, event: PostimapEvent) -> None:
    """
    Record since when a folder is watched: when its first sync was complete.

    That is the moment of the line. An event without one falls back to
    `folders.last_synced_at`, PostIMAP's own clock, never to this side's now(),
    which is later by however long the line waited. Once set it stays.
    """
    if not event.backfill:
        return
    folder_id = uuid.UUID(event.folder_id) if event.folder_id else uuid.UUID(event.id)
    async with db.session() as session:
        await session.execute(
            text(
                """
                INSERT INTO pipeline_folder_state
                    (folder_id, user_id, account_id, backfill_completed_at)
                SELECT f.id, o.user_id, f.account_id,
                       COALESCE(CAST(:at AS timestamptz), f.last_synced_at)
                FROM folders f JOIN account_owners o ON o.account_id = f.account_id
                WHERE f.id = :folder_id AND f.account_id = :account_id
                ON CONFLICT (folder_id) DO UPDATE
                    SET backfill_completed_at = COALESCE(
                        pipeline_folder_state.backfill_completed_at, EXCLUDED.backfill_completed_at
                    )
                """
            ),
            {"folder_id": folder_id, "account_id": uuid.UUID(event.account_id), "at": event.at},
        )


async def reconcile_once(
    db: DatabaseConnection, settings_service: SettingsService, scope: Scope,
) -> None:
    """
    Move one person's runs on that nothing else will.

    - A waiting run whose message is not being embedded: its embedding ended
      while the message had no row, or was removed.
    - A run that gave up because the provider did not answer. An outage uses up
      a run's quick attempts within minutes; it gets new ones every hour for
      three days, so that an outage leaves no mail unjudged and a message no
      provider can answer comes to an end.
    """
    accounts = list(scope.account_ids)
    on_hold = await _embedding_on_hold(db, settings_service, scope.require_user())
    async with db.session() as session:
        released = await _release_unless_embedding(
            session, settings_service, accounts, on_hold=on_hold,
        )
        revived = await session.execute(
            text(
                """
                UPDATE pipeline_runs SET status = 'pending', attempts = 0, next_attempt_at = now()
                WHERE account_id = ANY(:accounts) AND status = 'failed' AND error_class = :code
                  AND finished_at < now() - interval '1 hour'
                  AND created_at > now() - interval '3 days'
                """
            ),
            {"accounts": accounts, "code": NO_ANSWER},
        )
        counts = {
            "released": released,
            "revived": revived.rowcount,  # type: ignore[attr-defined]
        }
        if any(counts.values()):
            await WorkQueueNotifier.notify(session, "pipeline")
            logger.info("Reconciliation pass", extra=counts)
