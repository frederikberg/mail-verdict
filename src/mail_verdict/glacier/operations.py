"""
The glacier's write sequence: copy, verify, expunge, and the bookkeeping
that confirms or withdraws an expunge and repairs what a UIDVALIDITY
resync or a split conversation leaves behind.

Every step below commits as its own transaction and is written to be
safely re-run: a step that already ran for a message is a no-op, and a
step that never got to run leaves the message exactly where the
previous one left it. That is what makes a crash between any two steps
recoverable by the next sweep tick rather than by a human -- see the
module-level table in this feature's design for the full failure-mode
enumeration this follows.

The copy never loads message bytes into Python: a sealed value is copied
in SQL as it is. The verify opens the stored copy, on a worker thread --
hashing hundreds of megabytes inside an `async def` would block the event
loop for every other request in the process for as long as it ran.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.database.models import GlacierAttachment, GlacierMessage, Message
from mail_verdict.glacier.restore import require_message_append_support
from mail_verdict.postimap.actions import expunge_if_matches
from mail_verdict.seal.errors import ForeignValue, NotSealed, SealBroken
from mail_verdict.seal.types import digest_of_stored, opened, sealed_columns, stored

if TYPE_CHECKING:
    from mail_verdict.api.event_ring import EventRing
    from mail_verdict.database.connection import DatabaseConnection

logger = logging.getLogger(__name__)

CopyStatus = Literal[
    "copied", "refilled", "duplicate_removable", "duplicate_conflict", "ineligible",
]
ExpungeResult = Literal["expunged", "rolled_back", "not_ready", "withdrawn"]

# Every guard a message must clear before it may enter the glacier at
# all -- checked in the same statement that copies, and re-checked by
# eligibility_reason() individually so a refusal can say which one
# failed. `a`/`f`/`m` are the accounts/folders/messages aliases every
# caller below joins in the same order.
#
# Deliberately `a.is_active = true` alone, not also `a.state = 'active'`.
# `state = 'error'` means retrying, not dead -- PostIMAP keeps retrying
# unboundedly with backoff, and the mirror data underneath it stays
# valid the whole time; only `disabled` (is_active = false) means it has
# stopped. Requiring 'active' specifically would refuse every message on
# an account having a bad few minutes for no data-safety reason: the
# expunge this copy leads to is a queued write like any other and simply
# waits for the account to reconnect, the same as a flag change or a
# send would.
_ELIGIBILITY_SQL = """
    m.expunged_at IS NULL
    AND m.is_truncated = false
    AND m.raw_source IS NOT NULL
    AND m.imap_uid IS NOT NULL
    AND m.is_draft = false
    AND f.initial_sync_done = true
    AND f.deleted_at IS NULL
    AND a.is_active = true
"""

_GLACIER_ATTACHMENT_COPY_SQL = """
    INSERT INTO glacier_attachments (
        id, glacier_message_id, source_attachment_id, filename,
        content_type, content_id, is_inline, size_bytes, data, data_digest
    )
    SELECT gen_random_uuid(), :gid, a.id, a.filename, a.content_type,
           a.content_id, a.is_inline, a.size_bytes, a.data, a.data_digest
    FROM attachments a WHERE a.message_id = :origin_id
"""


@dataclass(frozen=True)
class CopyOutcome:
    """What copy_message did. `glacier_id` is set for every status except
    "ineligible"; for "duplicate_removable"/"duplicate_conflict" it names
    the *existing* row that already claims this message's identity, not
    a new one."""

    status: CopyStatus
    glacier_id: uuid.UUID | None
    account_id: uuid.UUID | None = None
    reason: str | None = None


@dataclass(frozen=True)
class ManualOutcome:
    """The result of a synchronous, single-message glacier-now call (the
    manual move action)."""

    ok: bool
    reason: str | None
    glacier_id: uuid.UUID | None = None
    pending: bool = False


async def eligibility_reason(session: AsyncSession, message_id: uuid.UUID) -> str | None:
    """
    Why a message cannot enter the glacier right now, or None if it can.

    Checked as individual guards rather than as the absence of one query's
    result, so a caller -- an API refusal, a log line -- can say which
    guard failed instead of just "no".

    Args:
        session: Active AsyncSession
        message_id: The message to check

    Returns:
        A short reason, or None if the message is eligible
    """
    row = (
        await session.execute(
            text(
                """
                SELECT m.expunged_at, m.is_truncated, m.raw_source IS NOT NULL AS has_raw,
                       m.imap_uid, m.is_draft, f.initial_sync_done, f.deleted_at,
                       a.is_active, a.state
                FROM messages m
                JOIN folders f ON f.id = m.folder_id
                JOIN accounts a ON a.id = m.account_id
                WHERE m.id = :id
                """
            ),
            {"id": message_id},
        )
    ).mappings().one_or_none()
    if row is None:
        return "message not found"
    if row["expunged_at"] is not None:
        return "message already expunged"
    if row["is_truncated"] or not row["has_raw"]:
        return "message body was never fully fetched"
    if row["imap_uid"] is None:
        return "a move on this message is still pending"
    if row["is_draft"]:
        return "drafts cannot be glaciered"
    if not row["initial_sync_done"] or row["deleted_at"] is not None:
        return "this folder has not finished its first sync"
    if not row["is_active"]:
        return "the account is disabled"
    return None


async def _handle_existing_glacier_row(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    msg_key: bytes,
    message_id: uuid.UUID,
) -> CopyOutcome:
    """
    Section 3.7: what an INSERT ... ON CONFLICT that returned no row
    means. Either a non-tombstone row already claims (account_id,
    msg_key) -- compare content and decide duplicate_removable vs
    duplicate_conflict -- or the eligibility predicate stopped matching
    between the envelope read and the insert (a race; rare, and the next
    call simply retries).
    """
    existing = (
        await session.execute(
            text(
                "SELECT id, raw_source_digest, restored_at FROM glacier_messages "
                "WHERE account_id = :account_id AND msg_key = :msg_key"
            ),
            {"account_id": account_id, "msg_key": msg_key},
        )
    ).mappings().one_or_none()
    if existing is None or existing["restored_at"] is not None:
        return CopyOutcome("ineligible", None, account_id, "message state changed, try again")

    live_digest = (
        await session.execute(
            text("SELECT raw_source_digest FROM messages WHERE id = :id"), {"id": message_id},
        )
    ).scalar_one_or_none()
    if live_digest is not None and live_digest == existing["raw_source_digest"]:
        return CopyOutcome("duplicate_removable", existing["id"], account_id)
    return CopyOutcome(
        "duplicate_conflict", existing["id"], account_id,
        "a different message already claims this identity in the glacier",
    )


async def copy_message(db: DatabaseConnection, message_id: uuid.UUID) -> CopyOutcome:
    """
    The copy (design section 3.2): envelope read first, then one
    INSERT ... SELECT that never loads raw_source or attachment bytes
    into Python. Its own committed transaction -- a crash after this
    commits leaves the row `copied` for the next call to verify;
    nothing on the mail server has been touched yet.

    A copy an earlier move left unfinished is made again from this message
    when the content is the same: what stood in it may be hours old, and it
    is shown nowhere, so it cannot count as the archived mail.

    Args:
        db: Database connection
        message_id: The live message to copy

    Returns:
        What happened -- see CopyOutcome
    """
    async with db.session() as session:
        envelope = (
            await session.execute(
                text(
                    f"""
                    SELECT m.account_id, m.msg_key, ap.glacier_folder_id
                    FROM messages m
                    JOIN folders f ON f.id = m.folder_id
                    JOIN accounts a ON a.id = m.account_id
                    LEFT JOIN account_prefs ap
                           ON ap.account_id = m.account_id AND ap.glacier_enabled = true
                    WHERE m.id = :id AND {_ELIGIBILITY_SQL}
                    """
                ),
                {"id": message_id},
            )
        ).mappings().one_or_none()
        if envelope is None:
            reason = await eligibility_reason(session, message_id)
            return CopyOutcome("ineligible", None, None, reason or "message is not eligible")
        if envelope["glacier_folder_id"] is None:
            return CopyOutcome(
                "ineligible", None, envelope["account_id"],
                "glacier is not enabled for this account",
            )

        msg_key = envelope["msg_key"]
        glacier_id = uuid.uuid4()
        inserted = (
            await session.execute(
                text(
                    f"""
                    INSERT INTO glacier_messages (
                        id, user_id, account_id, folder_id, imap_uid, thread_id, message_id,
                        message_id_hash, raw_source_digest, envelope, in_reply_to,
                        "references", body_text, body_html, raw_headers, raw_source,
                        is_truncated, received_at, arrived_at, size_bytes, modseq, is_seen,
                        is_flagged,
                        is_answered, is_draft, is_deleted, keywords, keywords_hashes,
                        expunged_at, created_at,
                        updated_at, msg_key, attachment_count,
                        origin_message_id, origin_folder_id, origin_imap_name,
                        origin_imap_uid, state, visible_at
                    )
                    SELECT
                        :glacier_id, o.user_id, m.account_id, :glacier_folder_id, NULL,
                        m.thread_id, m.message_id, m.message_id_hash, m.raw_source_digest,
                        m.envelope, m.in_reply_to, m.references, m.body_text,
                        m.body_html, m.raw_headers, m.raw_source, false, m.received_at,
                        m.arrived_at, m.size_bytes, m.modseq, m.is_seen, m.is_flagged,
                        m.is_answered,
                        false, false, m.keywords, m.keywords_hashes, NULL, m.created_at, now(),
                        m.msg_key,
                        0, m.id, m.folder_id, f.imap_name, m.imap_uid,
                        'copied', NULL
                    FROM messages m
                    JOIN account_owners o ON o.account_id = m.account_id
                    JOIN folders f ON f.id = m.folder_id
                    JOIN accounts a ON a.id = m.account_id
                    WHERE m.id = :id AND {_ELIGIBILITY_SQL}
                    ON CONFLICT (account_id, msg_key) DO UPDATE SET
                        folder_id = EXCLUDED.folder_id, imap_uid = NULL,
                        thread_id = EXCLUDED.thread_id, message_id = EXCLUDED.message_id,
                        message_id_hash = EXCLUDED.message_id_hash,
                        raw_source_digest = EXCLUDED.raw_source_digest,
                        envelope = EXCLUDED.envelope,
                        in_reply_to = EXCLUDED.in_reply_to,
                        "references" = EXCLUDED."references",
                        body_text = EXCLUDED.body_text, body_html = EXCLUDED.body_html,
                        raw_headers = EXCLUDED.raw_headers, raw_source = EXCLUDED.raw_source,
                        is_truncated = false, received_at = EXCLUDED.received_at,
                        arrived_at = EXCLUDED.arrived_at,
                        size_bytes = EXCLUDED.size_bytes, modseq = EXCLUDED.modseq,
                        is_seen = EXCLUDED.is_seen, is_flagged = EXCLUDED.is_flagged,
                        is_answered = EXCLUDED.is_answered, is_draft = false,
                        is_deleted = false, keywords = EXCLUDED.keywords,
                        keywords_hashes = EXCLUDED.keywords_hashes, expunged_at = NULL,
                        updated_at = now(), attachment_count = 0,
                        origin_message_id = EXCLUDED.origin_message_id,
                        origin_folder_id = EXCLUDED.origin_folder_id,
                        origin_imap_name = EXCLUDED.origin_imap_name,
                        origin_imap_uid = EXCLUDED.origin_imap_uid, state = 'copied',
                        visible_at = NULL, restored_at = NULL, restore_outbox_id = NULL,
                        restore_started_at = NULL, last_error = NULL
                    WHERE glacier_messages.restored_at IS NOT NULL
                       OR (glacier_messages.state IN ('copied', 'verified')
                           AND glacier_messages.raw_source_digest = EXCLUDED.raw_source_digest)
                    RETURNING id, (xmax = 0) AS was_insert
                    """
                ),
                {
                    "id": message_id, "glacier_id": glacier_id,
                    "glacier_folder_id": envelope["glacier_folder_id"],
                },
            )
        ).mappings().one_or_none()

        if inserted is None:
            return await _handle_existing_glacier_row(
                session, account_id=envelope["account_id"], msg_key=msg_key,
                message_id=message_id,
            )

        glacier_row_id = inserted["id"]
        if not inserted["was_insert"]:
            # Drop the attachments of the copy that stood here (none on the
            # tombstone of a restored message) before copying the current
            # set, so that they never double up.
            await session.execute(
                text("DELETE FROM glacier_attachments WHERE glacier_message_id = :gid"),
                {"gid": glacier_row_id},
            )
        await session.execute(
            text(_GLACIER_ATTACHMENT_COPY_SQL), {"gid": glacier_row_id, "origin_id": message_id},
        )
        count_row = (
            await session.execute(
                text(
                    "SELECT count(*) AS n FROM glacier_attachments WHERE glacier_message_id = :gid"
                ),
                {"gid": glacier_row_id},
            )
        ).mappings().one()
        await session.execute(
            text("UPDATE glacier_messages SET attachment_count = :n WHERE id = :gid"),
            {"n": count_row["n"], "gid": glacier_row_id},
        )
        status: CopyStatus = "copied" if inserted["was_insert"] else "refilled"
        return CopyOutcome(status, glacier_row_id, envelope["account_id"])


async def resolve_duplicate(
    db: DatabaseConnection, message_id: uuid.UUID, existing_glacier_id: uuid.UUID,
) -> bool:
    """
    Section 3.7's "content hash equal" branch: a live message that is
    byte-identical to one that is in the glacier already. Expunging it is
    provably lossless, so this does it directly -- guarded against the
    *existing* glacier row's own recorded identity, never the live
    message's, so the same expunge_if_matches guard that protects the
    ordinary path protects this one too.

    🚨 The existing row must actually have passed verify_message, and what
    is stored is opened again here: a recorded digest agrees with itself
    whatever happened to the bytes beside it since, so trusting it alone
    would let a damaged copy authorise removing the message's only other
    one. Restricting to 'removing'/'glaciered' refuses a copy that is not
    finished, which copy_message makes again instead, and a row still
    'restoring' -- a restore that has landed but not yet been confirmed,
    which must never be treated as a confirmed duplicate and expunged
    again. The row stays locked until the removal is asked for, so that no
    restore is reopened on it meanwhile (reopen_arrived_restores).

    From here on the row stands for the message, so it is shown, whatever
    was the case before.

    Args:
        db: Database connection
        message_id: The live duplicate
        existing_glacier_id: The glacier row copy_message reported as
            already holding this identity

    Returns:
        True if the duplicate was expunged
    """
    async with db.session() as session:
        existing = (
            await session.execute(
                text(
                    "SELECT account_id, message_id_hash, raw_source_digest, size_bytes, "
                    "received_at FROM glacier_messages "
                    "WHERE id = :gid AND state IN ('removing', 'glaciered') "
                    "FOR UPDATE"
                ),
                {"gid": existing_glacier_id},
            )
        ).mappings().one_or_none()
        if existing is None or not await _copy_opens(session, existing_glacier_id):
            return False
        rowcount = await expunge_if_matches(
            session, message_id, account_id=existing["account_id"],
            message_id_hash=existing["message_id_hash"],
            raw_source_digest=existing["raw_source_digest"], size_bytes=existing["size_bytes"],
            received_at=existing["received_at"],
        )
        if rowcount == 1:
            await session.execute(
                update(GlacierMessage)
                .where(GlacierMessage.id == existing_glacier_id)
                .values(visible_at=func.coalesce(GlacierMessage.visible_at, func.now()))
            )
        return rowcount == 1


async def _copy_opens(session: AsyncSession, glacier_id: uuid.UUID) -> bool:
    """
    Whether everything stored for a glacier row opens with the owner's keys,
    and its source and attachments are the content their digests name.
    Opened on a worker thread, one row at a time: a message can be tens of
    megabytes.
    """
    if not await _row_opens(
        session, GlacierMessage, GlacierMessage.id == glacier_id, "raw_source",
    ):
        return False
    attachment_ids = (
        await session.execute(
            select(GlacierAttachment.id).where(GlacierAttachment.glacier_message_id == glacier_id)
        )
    ).scalars().all()
    for attachment_id in attachment_ids:
        if not await _row_opens(
            session, GlacierAttachment, GlacierAttachment.id == attachment_id, "data",
        ):
            return False
    return True


async def _row_opens(
    session: AsyncSession, model: type[GlacierMessage] | type[GlacierAttachment], which: Any,
    content: str,
) -> bool:
    """Whether every sealed column of one row opens, and `content` to what the
    digest beside it names. A message without its source never passes; an
    attachment whose file was never fetched has none here either."""
    columns = sealed_columns(model.__table__)
    row = (
        await session.execute(
            select(
                *(stored(column).label(column.name) for column in columns),
                stored(model.__table__.c[f"{content}_digest"]).label("digest"),
            ).where(which)
        )
    ).one_or_none()
    if row is None:
        return False
    if row._mapping[content] is None:
        if model is GlacierMessage:
            return False
    elif row.digest is None:
        return False

    def opens() -> bool:
        for column in columns:
            value = row._mapping[column.name]
            if value is None:
                continue
            found = digest_of_stored(column, value)
            if column.name == content and not hmac.compare_digest(found, row.digest):
                return False
        return True

    try:
        return await asyncio.to_thread(opens)
    except (NotSealed, SealBroken, ForeignValue) as exc:
        logger.error("A glacier copy does not open", extra={"error": exc})
        return False


async def verify_message(db: DatabaseConnection, glacier_id: uuid.UUID) -> bool:
    """
    The verify (design section 3.3), its own transaction, deliberately
    separate from the copy that preceded it and the expunge that follows.

    🚨 Two sealed copies of one message share no bytes, so the comparison
    with the live original is between keyed digests of the content. A digest
    is copied along like any column and proves nothing about the bytes
    beside it, so the stored copy is opened first and its digest computed
    from what comes out (_copy_opens): what is about to become the only copy
    is known to be readable, with a key that exists.

    Args:
        db: Database connection
        glacier_id: The glacier row to verify

    Returns:
        True if verification passed and the row is now "verified"; False
        if it is not ready yet (stays "copied", retried later) or was not
        in the "copied" state to begin with
    """
    async with db.session() as session:
        if not await _copy_opens(session, glacier_id):
            return False
        result = await session.execute(
            text(
                """
                UPDATE glacier_messages g SET state = 'verified'
                WHERE g.id = :gid AND g.state = 'copied'
                  AND EXISTS (
                    SELECT 1 FROM messages m WHERE m.id = g.origin_message_id
                      AND m.expunged_at IS NULL
                      AND g.raw_source_digest = m.raw_source_digest
                  )
                  AND g.attachment_count = (
                        SELECT count(*) FROM attachments a
                        WHERE a.message_id = g.origin_message_id
                  )
                  AND NOT EXISTS (
                        SELECT 1 FROM attachments a
                        LEFT JOIN glacier_attachments ga
                               ON ga.glacier_message_id = g.id
                              AND ga.source_attachment_id = a.id
                        WHERE a.message_id = g.origin_message_id
                          AND (
                            ga.id IS NULL
                            OR ga.data_digest IS DISTINCT FROM a.data_digest
                          )
                  )
                RETURNING g.id
                """
            ),
            {"gid": glacier_id},
        )
        return (result.rowcount or 0) == 1  # type: ignore[attr-defined]


async def _filed_elsewhere(session: AsyncSession, glacier_id: uuid.UUID) -> bool:
    """Whether the original of a copy that was never shown is now in another
    folder than the one it was copied from. Its row stays locked, so that it
    is not moved between this and its removal."""
    return bool(await session.scalar(
        text(
            """
            SELECT m.folder_id <> g.origin_folder_id
            FROM glacier_messages g
            JOIN messages m ON m.id = g.origin_message_id AND m.expunged_at IS NULL
            WHERE g.id = :gid AND g.state = 'verified' AND g.visible_at IS NULL
            FOR UPDATE
            """
        ),
        {"gid": glacier_id},
    ))


async def _drop_copy(session: AsyncSession, glacier_id: uuid.UUID) -> None:
    """Remove a glacier row whose original is live and is what counts."""
    await session.execute(
        delete(GlacierAttachment).where(GlacierAttachment.glacier_message_id == glacier_id)
    )
    await session.execute(delete(GlacierMessage).where(GlacierMessage.id == glacier_id))


async def _take_along(
    session: AsyncSession, glacier_id: uuid.UUID, origin_id: uuid.UUID,
) -> None:
    """Point what is kept about a message at its glacier row."""
    for statement in (
        "UPDATE mail_tags SET mail_id = :gid WHERE mail_id = :origin_id",
        "UPDATE verdicts SET mail_id = :gid WHERE mail_id = :origin_id",
    ):
        await session.execute(text(statement), {"gid": glacier_id, "origin_id": origin_id})
    await session.execute(
        text("UPDATE message_embeddings SET message_id = NULL WHERE message_id = :origin_id"),
        {"origin_id": origin_id},
    )


async def expunge_message(
    db: DatabaseConnection, glacier_id: uuid.UUID, *, event_ring: EventRing | None = None,
) -> ExpungeResult:
    """
    The expunge (design section 3.4) -- the step that actually removes
    the message from the mail server. Requires origin_message_id to be
    set; a row whose origin needs re-resolving (section 3.8) is claimed
    by neither this nor by section 3.4's own guard, and reresolve_origins
    handles it in its own pass instead.

    The copy is opened once more right before: a verified row can have
    waited for days, and in that time its bytes or the person's keys can have
    changed. One that does not open goes back to "copied", and the mail
    stays where it is.

    In that time the person can also have filed the mail somewhere else.
    That is the later word: the copy, which was never shown, is dropped.

    Args:
        db: Database connection
        glacier_id: The glacier row to expunge, must be "verified"
        event_ring: Optional SSE ring to announce the move on; omitted
            in contexts (a sweep tick with no request in flight, a test)
            that do not need it

    Returns:
        "expunged" on success, "rolled_back" if the identity guard
        refused (the row stays "verified" for reresolve_origins to
        handle), "withdrawn" if the mail was filed elsewhere meanwhile,
        "not_ready" if the row was not claimable at all
    """
    async with db.session() as session:
        opens = await _copy_opens(session, glacier_id)
        if not opens:
            await session.execute(
                update(GlacierMessage)
                .where(GlacierMessage.id == glacier_id, GlacierMessage.state == "verified")
                .values(state="copied")
            )
            return "not_ready"
    async with db.session() as session:
        if await _filed_elsewhere(session, glacier_id):
            await _drop_copy(session, glacier_id)
            return "withdrawn"
        claimed = (
            await session.execute(
                text(
                    """
                    UPDATE glacier_messages
                    SET state = 'removing', expunge_requested_at = now(), visible_at = now()
                    WHERE id = :gid AND state = 'verified' AND origin_message_id IS NOT NULL
                    RETURNING origin_message_id, account_id, message_id_hash,
                              raw_source_digest, size_bytes, received_at, folder_id,
                              origin_folder_id
                    """
                ),
                {"gid": glacier_id},
            )
        ).mappings().one_or_none()
        if claimed is None:
            return "not_ready"

        expunged = await expunge_if_matches(
            session, claimed["origin_message_id"], account_id=claimed["account_id"],
            message_id_hash=claimed["message_id_hash"],
            raw_source_digest=claimed["raw_source_digest"], size_bytes=claimed["size_bytes"],
            received_at=claimed["received_at"],
        )
        if expunged == 0:
            # The identity guard refused, or the row vanished under a
            # UIDVALIDITY resync -- the glacier row must never reach
            # "removing" while the live message might still be the
            # intact original. Roll back everything this transaction
            # did and leave it to reresolve_origins's own, later pass.
            await session.rollback()
            return "rolled_back"

        await _take_along(session, glacier_id, claimed["origin_message_id"])

    if event_ring is not None:
        old_folder_id = claimed["origin_folder_id"]
        payload = {
            "id": str(glacier_id), "account_id": str(claimed["account_id"]),
            "folder_id": str(claimed["folder_id"]), "changed": ["folder_id"],
        }
        if old_folder_id is not None:
            payload["old_folder_id"] = str(old_folder_id)
        await event_ring.add(claimed["account_id"], "mail.updated", payload)
        await event_ring.add(
            claimed["account_id"], "folder.changed", {"account_id": str(claimed["account_id"])},
        )
    return "expunged"


async def confirm_or_withdraw_removing(
    db: DatabaseConnection, account_id: uuid.UUID, *, batch_size: int = 200,
) -> tuple[int, int]:
    """
    Settle the rows sitting in "removing", whose original the mail server was
    asked to remove.

    Done is what PostIMAP says is done: `messages.removed_at`. Until then a row
    stays as it is for as long as it takes, since the request waits too while
    the account is locked or cannot be reached. Where the server refused for
    good, a sync_notifications row says so and the copy is withdrawn: the live
    message is authoritative again.

    🚨 A notification row is only evidence about *this* attempt when its
    own `created_at` is after `expunge_requested_at` -- an older row (a
    failed delete from before this message was ever glaciered,
    acknowledged and forgotten) says nothing about the expunge this row
    is waiting on. And withdrawing a copy is only safe once PostIMAP has
    actually put the live row back (`reverted_at IS NOT NULL`, per the
    contract) *and* that live row is now verifiably intact -- a matching
    notification whose revert has not landed yet is not evidence of
    anything either way, and is left for a later tick rather than acted
    on now.

    A row whose original is no longer mirrored under its id (the server
    renumbered the folder, or retention cleared it) goes back to "verified":
    reresolve_origins looks for the message by its content, and either finds it
    still there or settles the row.

    Args:
        db: Database connection
        account_id: Account to sweep
        batch_size: How many rows to consider in one tick

    Returns:
        (confirmed_count, withdrawn_count)
    """
    confirmed = 0
    withdrawn = 0
    async with db.session() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT g.id, g.origin_message_id, g.msg_key, g.expunge_requested_at,
                           m.id IS NOT NULL AS mirrored, m.removed_at
                    FROM glacier_messages g
                    LEFT JOIN messages m ON m.id = g.origin_message_id
                    WHERE g.account_id = :account_id AND g.state = 'removing'
                      AND (m.id IS NULL OR m.removed_at IS NOT NULL OR EXISTS (
                          SELECT 1 FROM sync_notifications n
                          WHERE n.account_id = g.account_id AND n.action = 'delete'
                            AND n.message_id = g.origin_message_id
                            AND n.created_at > g.expunge_requested_at
                      ))
                    LIMIT :batch
                    """
                ),
                {"account_id": account_id, "batch": batch_size},
            )
        ).mappings().all()
        for row in rows:
            if not row["mirrored"]:
                await session.execute(
                    text("UPDATE glacier_messages SET state = 'verified' WHERE id = :gid"),
                    {"gid": row["id"]},
                )
                continue

            if row["removed_at"] is not None:
                await session.execute(
                    text(
                        "UPDATE glacier_messages SET state = 'glaciered', glaciered_at = now() "
                        "WHERE id = :gid"
                    ),
                    {"gid": row["id"]},
                )
                confirmed += 1
                continue

            failure = (
                await session.execute(
                    text(
                        """
                        SELECT reverted_at FROM sync_notifications
                        WHERE account_id = :account_id AND action = 'delete'
                          AND message_id = :origin_id AND created_at > :requested_at
                        ORDER BY created_at DESC LIMIT 1
                        """
                    ),
                    {
                        "account_id": account_id, "origin_id": row["origin_message_id"],
                        "requested_at": row["expunge_requested_at"],
                    },
                )
            ).mappings().one()

            if failure["reverted_at"] is None:
                # PostIMAP has not yet put the live row back -- neither
                # side is confirmed. Leave the row in "removing" for a
                # later tick rather than guessing.
                continue

            live = (
                await session.execute(
                    text(
                        "SELECT expunged_at, imap_uid FROM messages WHERE id = :id"
                    ),
                    {"id": row["origin_message_id"]},
                )
            ).mappings().one_or_none()
            live_intact = (
                live is not None and live["expunged_at"] is None and live["imap_uid"] is not None
            )
            if not live_intact:
                # The revert notification exists but the live row is not
                # verifiably the other copy yet -- withdrawing now would
                # risk deleting the only copy in existence. Try again
                # later rather than act on an unconfirmed state.
                continue

            await session.execute(
                text("UPDATE mail_tags SET mail_id = :origin_id WHERE mail_id = :gid"),
                {"origin_id": row["origin_message_id"], "gid": row["id"]},
            )
            await session.execute(
                text("UPDATE verdicts SET mail_id = :origin_id WHERE mail_id = :gid"),
                {"origin_id": row["origin_message_id"], "gid": row["id"]},
            )
            await session.execute(
                text(
                    "UPDATE message_embeddings SET message_id = :origin_id "
                    "WHERE message_id IS NULL AND account_id = :account_id "
                    "AND msg_key = :msg_key"
                ),
                {
                    "origin_id": row["origin_message_id"], "account_id": account_id,
                    "msg_key": row["msg_key"],
                },
            )
            await _drop_copy(session, row["id"])
            withdrawn += 1
            logger.warning(
                "Glacier expunge failed on the server, copy withdrawn",
                extra={"account_id": str(account_id), "glacier_id": str(row["id"])},
            )
    return confirmed, withdrawn


async def reresolve_origins(
    db: DatabaseConnection, account_id: uuid.UUID, *, batch_size: int = 200,
    event_ring: EventRing | None = None,
) -> int:
    """
    Section 3.8: a "copied" or "verified" row whose origin_message_id no
    longer resolves to a live row -- a UIDVALIDITY resync deletes and
    recreates a folder's rows with new ids, or another client removed the
    message. Re-derived among the currently live rows by the digest of the
    whole message, which only the same bytes have; the one in the folder it
    was copied from comes first.

    Found: origin_message_id is rewritten, so the next expunge_message
    call targets the right row. Not found: nothing on the server holds
    this message under any id the mirror knows, so there is nothing left
    to remove and the copy is all there is -- finalized straight to
    "glaciered" and shown, re-pointing tags/verdicts from the last known
    origin, whose id still finds the row.

    A "copied" row cannot be compared with its original any more. It was
    written in one piece, so opening it (_copy_opens) says as much; one that
    does not open is left as it is.

    Args:
        db: Database connection
        account_id: Account to sweep
        batch_size: How many rows to consider in one tick
        event_ring: Optional SSE ring to announce mail that is shown now

    Returns:
        How many rows were re-resolved or finalized
    """
    handled = 0
    shown = False
    async with db.session() as session:
        candidates = (
            await session.execute(
                text(
                    """
                    SELECT g.id, g.origin_message_id AS old_origin_id, g.raw_source_digest,
                           g.origin_folder_id, g.state
                    FROM glacier_messages g
                    LEFT JOIN messages m
                           ON m.id = g.origin_message_id AND m.expunged_at IS NULL
                    WHERE g.account_id = :account_id AND g.state IN ('copied', 'verified')
                      AND m.id IS NULL
                    ORDER BY g.state DESC
                    LIMIT :batch
                    """
                ),
                {"account_id": account_id, "batch": batch_size},
            )
        ).mappings().all()
        for row in candidates:
            if row["state"] == "copied" and not await _copy_opens(session, row["id"]):
                continue
            match = (
                await session.execute(
                    text(
                        """
                        SELECT id FROM messages
                        WHERE account_id = :account_id AND expunged_at IS NULL
                          AND raw_source_digest = :digest
                        ORDER BY folder_id = :folder_id DESC NULLS LAST
                        LIMIT 1
                        """
                    ),
                    {
                        "account_id": account_id, "digest": row["raw_source_digest"],
                        "folder_id": row["origin_folder_id"],
                    },
                )
            ).mappings().one_or_none()
            if match is not None:
                await session.execute(
                    text(
                        "UPDATE glacier_messages SET origin_message_id = :mid, "
                        "state = 'verified' WHERE id = :gid"
                    ),
                    {"mid": match["id"], "gid": row["id"]},
                )
            else:
                await session.execute(
                    text(
                        "UPDATE glacier_messages SET state = 'glaciered', glaciered_at = now(), "
                        "visible_at = coalesce(visible_at, now()) WHERE id = :gid"
                    ),
                    {"gid": row["id"]},
                )
                if row["old_origin_id"] is not None:
                    await _take_along(session, row["id"], row["old_origin_id"])
                shown = True
            handled += 1
    if shown and event_ring is not None:
        await event_ring.add(account_id, "folder.changed", {"account_id": str(account_id)})
    return handled


# account id -> the glacier row the next look at its conversations goes on
# after, per process. Lost on restart, which only means starting over.
ThreadCursors = dict[uuid.UUID, uuid.UUID]


async def repair_thread_ids(
    db: DatabaseConnection, account_id: uuid.UUID, cursors: ThreadCursors, *,
    batch_size: int = 200,
) -> int:
    """
    Section 3.9: a visible glacier row whose thread_id matches no live
    message of this account is re-grouped the way PostIMAP resolves
    threads at insert time -- walk References (closest ancestor first,
    the last entry) then In-Reply-To, against (account_id,
    messages.message_id) -- and adopts the match's thread_id.

    A conversation wholly inside the glacier keeps whatever thread_id it
    had; nothing can re-derive one for it, and nothing needs to, since a
    read never groups it against anything live either. Such rows stay in
    the selection for good, so each tick goes on where the last one ended.

    Args:
        db: Database connection
        account_id: Account to sweep
        cursors: Where each account's last look ended; updated here
        batch_size: How many rows to consider in one tick

    Returns:
        How many rows were regrouped
    """
    repaired = 0
    async with db.session() as session:
        orphans = (
            await session.execute(
                opened(text(
                    """
                    SELECT g.id, g.thread_id, g."references" AS refs, g.in_reply_to
                    FROM glacier_messages g
                    WHERE g.account_id = :account_id AND g.visible_at IS NOT NULL
                      AND (CAST(:after AS uuid) IS NULL OR g.id > CAST(:after AS uuid))
                      AND NOT EXISTS (
                        SELECT 1 FROM messages m
                        WHERE m.account_id = g.account_id AND m.thread_id = g.thread_id
                          AND m.expunged_at IS NULL
                      )
                    ORDER BY g.id
                    LIMIT :batch
                    """
                ), Message.msg_references.label("refs"), Message.in_reply_to),
                {
                    "account_id": account_id, "batch": batch_size,
                    "after": cursors.get(account_id),
                },
            )
        ).mappings().all()
        if len(orphans) < batch_size:
            cursors.pop(account_id, None)
        else:
            cursors[account_id] = orphans[-1]["id"]
        for row in orphans:
            candidates = list(reversed(row["refs"] or []))
            if row["in_reply_to"]:
                candidates.append(row["in_reply_to"])
            new_thread = None
            for ref in candidates:
                match = (
                    await session.execute(
                        select(Message.thread_id).where(
                            Message.account_id == account_id, Message.message_id == ref,
                            Message.expunged_at.is_(None),
                        ).limit(1)
                    )
                ).scalar_one_or_none()
                if match is not None:
                    new_thread = match
                    break
            if new_thread is not None and new_thread != row["thread_id"]:
                await session.execute(
                    text("UPDATE glacier_messages SET thread_id = :t WHERE id = :gid"),
                    {"t": new_thread, "gid": row["id"]},
                )
                repaired += 1
    return repaired


async def glacier_message_now(
    db: DatabaseConnection, message_id: uuid.UUID, *, event_ring: EventRing | None = None,
) -> ManualOutcome:
    """
    The manual move action, run to completion synchronously: copy,
    verify, expunge -- each still its own transaction underneath, so a
    failure partway leaves the row in a state the sweep can pick up and
    finish exactly as it would for an automatically-glaciered message.

    Args:
        db: Database connection
        message_id: The message to glacier now
        event_ring: Optional SSE ring, see expunge_message

    Returns:
        Whether it fully completed, and why not if it did not
    """
    capability_error = await require_message_append_support(db)
    if capability_error is not None:
        return ManualOutcome(False, capability_error)

    outcome = await copy_message(db, message_id)
    if outcome.status == "ineligible":
        return ManualOutcome(False, outcome.reason)
    if outcome.status == "duplicate_conflict":
        return ManualOutcome(False, outcome.reason, glacier_id=outcome.glacier_id)
    if outcome.status == "duplicate_removable":
        assert outcome.glacier_id is not None
        ok = await resolve_duplicate(db, message_id, outcome.glacier_id)
        if not ok:
            return ManualOutcome(
                False, "could not confirm the server duplicate", glacier_id=outcome.glacier_id,
            )
        return ManualOutcome(
            True, "already glaciered -- removed the server's duplicate copy",
            glacier_id=outcome.glacier_id,
        )

    assert outcome.glacier_id is not None and outcome.account_id is not None
    glacier_id = outcome.glacier_id
    if not await verify_message(db, glacier_id):
        return ManualOutcome(
            True, "copied; verifying and removing from the server in the background",
            glacier_id=glacier_id, pending=True,
        )
    result = await expunge_message(db, glacier_id, event_ring=event_ring)
    if result == "expunged":
        return ManualOutcome(True, None, glacier_id=glacier_id)
    if result == "withdrawn":
        return ManualOutcome(False, "the message was moved elsewhere meanwhile")
    if result == "rolled_back":
        await reresolve_origins(db, outcome.account_id)
        return ManualOutcome(
            True, "the message moved on the server; retrying automatically",
            glacier_id=glacier_id, pending=True,
        )
    return ManualOutcome(
        True, "verified; removing from the server in the background",
        glacier_id=glacier_id, pending=True,
    )

