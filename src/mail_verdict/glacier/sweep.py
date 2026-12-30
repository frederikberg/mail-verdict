"""
The automatic glacier sweep: an account with glacier_auto_days set gets
its own archive moved into the glacier, in small paced batches, on a
schedule -- section 8.3 of this feature's design.

Every tick, per account with a glacier at all (enabled or not -- a
disabled glacier can still hold mid-flight rows that must be seen
through, see D7's "kept across a disable"): unbounded bookkeeping first
(confirm or withdraw anything sitting in "removing", re-resolve any
origin a UIDVALIDITY resync orphaned, repair split-thread groupings, and
progress anything left mid-flight), then a list of guards that skip the
account entirely rather than claim anything new, then at most
`glacier.batch_size` new messages.

The guards are deliberately conservative: several of them are the exact
predicates other destructive operations in this codebase already use
to decide "the mirror cannot be trusted right now" (a pending move, an
unsynced folder, an unacknowledged failure) -- reused here rather than
re-derived, since re-deriving the same conclusion at a second site is
exactly the kind of silent drift the project's own conventions warn
against.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING

from sqlalchemy import select, text

from mail_verdict.alerts.dispatch import deliver_alert
from mail_verdict.auth.scope import Scope
from mail_verdict.core.folder_roles import EFFECTIVE_ROLE_SQL
from mail_verdict.database.envelope import Envelope
from mail_verdict.database.models import AccountPrefs, Message
from mail_verdict.database.repository import AlertRepository
from mail_verdict.glacier.operations import (
    _ELIGIBILITY_SQL,
    ThreadCursors,
    confirm_or_withdraw_removing,
    copy_message,
    expunge_message,
    repair_thread_ids,
    reresolve_origins,
    resolve_duplicate,
    verify_message,
)
from mail_verdict.glacier.restore import (
    confirm_restores,
    fail_stale_restores,
    reopen_arrived_restores,
    require_message_append_support,
)
from mail_verdict.postimap.actions import WENT_OUT_ACTIONS
from mail_verdict.seal.keys import sealing_for

if TYPE_CHECKING:
    from mail_verdict.api.event_ring import EventRing
    from mail_verdict.config.loader import GlacierConfig
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.push.vapid import VapidKeyRepository

logger = logging.getLogger(__name__)

# test_lock_keys.py asserts every *_LOCK_KEY constant in the package is
# pairwise distinct -- it, not this comment, is what actually enforces
# that this value is free.
SWEEP_LOCK_KEY = 761_035_100

# Bookkeeping (confirm/withdraw, re-resolve, thread repair, progressing
# anything mid-flight) never destroys a message on its own -- the actual
# claim-and-glacier step is what needs the small, paced batch.
_BOOKKEEPING_BATCH_SIZE = 500


async def _write_hazard_reason(db: DatabaseConnection, account_id: uuid.UUID) -> str | None:
    """
    Whether the mirror is currently trustworthy enough for a *destructive*
    glacier step (an EXPUNGE) to run against this account at all, or None
    if it is safe to proceed. Deliberately narrower than
    _sweep_guard_reason: whether automatic sweeping is even configured
    for this account has no bearing on whether it is safe to finish a
    row someone already glaciered by hand and left mid-flight (a crash,
    or a verify that did not pass first time) -- this module's own
    docstring documents that such rows are seen through regardless of
    whether the automatic sweep itself is enabled. Reused by both
    _sweep_guard_reason (which layers its own claim-new-work checks on
    top) and _progress_mid_flight, which is exactly the destructive step
    that must never bypass it.

    Args:
        db: Database connection
        account_id: Account to check

    Returns:
        A short reason the mirror cannot currently be trusted, or None
    """
    async with db.session() as session:
        row = (
            await session.execute(
                text(
                    """
                    SELECT a.is_active, a.state,
                           EXISTS (
                             SELECT 1 FROM messages m
                             WHERE m.account_id = a.id AND m.imap_uid IS NULL
                               AND m.expunged_at IS NULL
                           ) AS has_pending_move,
                           EXISTS (
                             SELECT 1 FROM sync_notifications sn
                             WHERE sn.account_id = a.id AND sn.acknowledged_at IS NULL
                               AND sn.action <> ALL(:went_out)
                           ) AS has_unacknowledged
                    FROM accounts a WHERE a.id = :account_id
                    """
                ),
                {"account_id": account_id, "went_out": list(WENT_OUT_ACTIONS)},
            )
        ).mappings().one_or_none()
        if row is None:
            return "account no longer exists"
        if not row["is_active"] or row["state"] != "active":
            return "account is not currently active"
        if row["has_pending_move"]:
            return "a move is still pending on this account -- the mirror is untrustworthy"
        if row["has_unacknowledged"]:
            return "an unacknowledged sync failure exists on this account"
    return None


async def _sweep_guard_reason(
    db: DatabaseConnection, account_id: uuid.UUID, *, cfg: GlacierConfig,
) -> str | None:
    """
    Section 8.3 step 2: why this account's automatic sweep should claim
    nothing new this tick, or None if it may proceed.
    """
    capability_error = await require_message_append_support(db)
    if capability_error is not None:
        return capability_error

    async with db.session() as session:
        row = (
            await session.execute(
                text(
                    """
                    SELECT ap.glacier_enabled, ap.glacier_auto_days, ap.glacier_folder_id,
                           ss.last_full_sync,
                           (
                             SELECT count(*) FROM glacier_messages g
                             WHERE g.account_id = ap.account_id AND g.state = 'removing'
                           ) AS removing_count
                    FROM account_prefs ap
                    LEFT JOIN sync_state ss ON ss.account_id = ap.account_id
                    WHERE ap.account_id = :account_id
                    """
                ),
                {"account_id": account_id},
            )
        ).mappings().one_or_none()
        if row is None:
            return "no account_prefs row"
        if not row["glacier_enabled"] or row["glacier_auto_days"] is None:
            return "automatic sweep is off for this account"
        if row["glacier_folder_id"] is None:
            return "glacier has never been enabled"
        if row["last_full_sync"] is None:
            return "account has never completed a sync pass"
        if row["removing_count"] >= cfg.max_unconfirmed:
            return f"{row['removing_count']} messages already unconfirmed in the removing state"

        archive_ok = (
            await session.execute(
                text(
                    f"""
                    SELECT bool_or(f.initial_sync_done AND f.deleted_at IS NULL) AS ok
                    FROM folders f
                    LEFT JOIN folder_prefs fp ON fp.folder_id = f.id
                    WHERE f.account_id = :account_id
                      AND coalesce({EFFECTIVE_ROLE_SQL}, '') = 'archive'
                    """
                ),
                {"account_id": account_id},
            )
        ).scalar_one_or_none()
        if not archive_ok:
            return "no fully-synced archive folder on this account"

    return await _write_hazard_reason(db, account_id)


async def _claim_archive_candidates(
    db: DatabaseConnection, account_id: uuid.UUID, *, auto_days: int, batch_size: int,
) -> list[uuid.UUID]:
    """
    Section 8.2's "what counts as the archive": folders whose *effective*
    special use is 'archive' -- the same predicate the retention sweep
    already uses for its own roles. Sub-folders that do not themselves
    carry the flag are not swept, a deliberate limit rather than an
    oversight. Age is judged against the message's own received_at
    (D11's decision), never the time it has sat archived.
    """
    async with db.session() as session:
        rows = (
            await session.execute(
                text(
                    f"""
                    SELECT m.id
                    FROM messages m
                    JOIN folders f ON f.id = m.folder_id
                    JOIN accounts a ON a.id = m.account_id
                    LEFT JOIN folder_prefs fp ON fp.folder_id = f.id
                    WHERE m.account_id = :account_id
                      AND coalesce({EFFECTIVE_ROLE_SQL}, '') = 'archive'
                      AND {_ELIGIBILITY_SQL}
                      AND m.received_at IS NOT NULL
                      AND m.received_at < now() - make_interval(days => :auto_days)
                    ORDER BY m.received_at
                    LIMIT :batch
                    """
                ),
                {"account_id": account_id, "auto_days": auto_days, "batch": batch_size},
            )
        ).mappings().all()
    return [row["id"] for row in rows]


async def _progress_mid_flight(
    db: DatabaseConnection, account_id: uuid.UUID, *, event_ring: EventRing | None,
) -> None:
    """Push anything left `copied` toward `verified`, and anything
    `verified` toward `glaciered` -- a crashed process, or a manual move
    that only got partway, resumes here rather than staying stuck.

    🚨 Verifying is read-only against the mirror -- a corrupted or
    inconsistent comparison simply fails to verify (verify_message's own
    guard), never destroys anything -- so it always runs. Expunging is
    the step that actually removes a message from the server, and it
    must never run while the account-wide write hazard applies (a
    pending move elsewhere, an unacknowledged failure, the account not
    currently connected): _write_hazard_reason is the same check
    _sweep_guard_reason uses to decide whether to claim new work, reused
    here because "the mirror cannot be trusted right now" does not stop
    being true just because this row was claimed on an earlier tick.
    """
    async with db.session() as session:
        copied_ids = (
            await session.execute(
                text(
                    "SELECT id FROM glacier_messages WHERE account_id = :account_id "
                    "AND state = 'copied' LIMIT :batch"
                ),
                {"account_id": account_id, "batch": _BOOKKEEPING_BATCH_SIZE},
            )
        ).scalars().all()
    for glacier_id in copied_ids:
        await verify_message(db, glacier_id)

    if await _write_hazard_reason(db, account_id) is not None:
        return

    async with db.session() as session:
        verified_ids = (
            await session.execute(
                text(
                    "SELECT id FROM glacier_messages WHERE account_id = :account_id "
                    "AND state = 'verified' AND origin_message_id IS NOT NULL LIMIT :batch"
                ),
                {"account_id": account_id, "batch": _BOOKKEEPING_BATCH_SIZE},
            )
        ).scalars().all()
    for glacier_id in verified_ids:
        await expunge_message(db, glacier_id, event_ring=event_ring)


async def _raise_glacier_conflict_alert(
    db: DatabaseConnection,
    event_ring: EventRing | None,
    vapid_repo: VapidKeyRepository | None,
    *,
    account_id: uuid.UUID,
    message_id: uuid.UUID,
    reason: str,
) -> None:
    """
    A duplicate_conflict outcome (operations.py's own docstring: a
    different message already claims this identity in the glacier) is
    correctly refused, and permanently -- nothing about the message or
    the conflicting row changes on its own, so left to the sweep's
    ordinary `continue` it would be reselected as a candidate and
    silently dropped again on every tick, forever. A durable,
    account-visible alert is the fix, deduplicated on the live
    message's own id (outbox/stalled.py's same fires-exactly-once
    mechanism) so it reaches a person exactly once rather than every
    tick the message stays a candidate.
    """
    async with db.session() as session:
        envelope = await session.scalar(
            select(Message.envelope).where(Message.id == message_id)
        )
    subject = Envelope.of(envelope or {}).subject
    alert = await AlertRepository(db).create_glacier_conflict_alert(
        account_id=account_id, message_id=message_id,
        title=subject or "(no subject)", body=reason,
    )
    if alert is None:
        return
    logger.warning(
        "Glacier sweep cannot move a message -- identity already claimed",
        extra={"account_id": str(account_id), "message_id": str(message_id), "reason": reason},
    )
    await deliver_alert(db, event_ring, vapid_repo, alert)


async def _note_refusal(db: DatabaseConnection, account_id: uuid.UUID, reason: str | None) -> None:
    """Keep why the automatic sweep takes nothing from this account, for its
    settings page; written only when it changed."""
    async with db.session() as session:
        prefs = await session.get(AccountPrefs, account_id)
        if prefs is not None and prefs.glacier_sweep_last_refusal != reason:
            prefs.glacier_sweep_last_refusal = reason


async def _sweep_account_once(
    db: DatabaseConnection, account_id: uuid.UUID, *, event_ring: EventRing | None,
    cfg: GlacierConfig, vapid_repo: VapidKeyRepository | None = None,
    cursors: ThreadCursors | None = None,
) -> None:
    confirmed, withdrawn = await confirm_or_withdraw_removing(db, account_id)
    await reresolve_origins(db, account_id, event_ring=event_ring)
    await repair_thread_ids(db, account_id, {} if cursors is None else cursors)
    await _progress_mid_flight(db, account_id, event_ring=event_ring)
    await reopen_arrived_restores(db, account_id, event_ring=event_ring)
    await confirm_restores(db, account_id, event_ring=event_ring)
    await fail_stale_restores(
        db, account_id, timeout_seconds=cfg.restore_timeout_seconds, event_ring=event_ring,
        vapid_repo=vapid_repo,
    )
    if confirmed or withdrawn:
        logger.info(
            "Glacier bookkeeping",
            extra={"account_id": str(account_id), "confirmed": confirmed, "withdrawn": withdrawn},
        )

    reason = await _sweep_guard_reason(db, account_id, cfg=cfg)
    if reason is not None:
        logger.info(
            "Glacier sweep skipping account",
            extra={"account_id": str(account_id), "reason": reason},
        )
        await _note_refusal(db, account_id, reason)
        return
    await _note_refusal(db, account_id, None)

    async with db.session() as session:
        auto_days = (
            await session.execute(
                text("SELECT glacier_auto_days FROM account_prefs WHERE account_id = :id"),
                {"id": account_id},
            )
        ).scalar_one()

    candidates = await _claim_archive_candidates(
        db, account_id, auto_days=auto_days, batch_size=cfg.batch_size,
    )
    glaciered = 0
    for message_id in candidates:
        outcome = await copy_message(db, message_id)
        if outcome.status == "duplicate_removable" and outcome.glacier_id is not None:
            await resolve_duplicate(db, message_id, outcome.glacier_id)
            continue
        if outcome.status == "duplicate_conflict":
            await _raise_glacier_conflict_alert(
                db, event_ring, vapid_repo, account_id=account_id, message_id=message_id,
                reason=outcome.reason or "a different message already claims this identity",
            )
            continue
        if outcome.status == "ineligible":
            continue
        if outcome.glacier_id is None:
            continue
        if not await verify_message(db, outcome.glacier_id):
            continue
        if await expunge_message(db, outcome.glacier_id, event_ring=event_ring) == "expunged":
            glaciered += 1
    if glaciered:
        logger.info(
            "Automatic glacier sweep",
            extra={"account_id": str(account_id), "glaciered": glaciered},
        )


async def sweep_once(
    db: DatabaseConnection, scope: Scope, *, event_ring: EventRing | None, cfg: GlacierConfig,
    vapid_repo: VapidKeyRepository | None = None, cursors: ThreadCursors | None = None,
) -> None:
    """One pass over one person's accounts: the automatic sweep, and the
    bookkeeping every archived account needs whether or not the automatic
    sweep is on for it. Every step resumes from its own state, so one that is
    cut short goes on in the next pass."""
    if not cfg.sweep_enabled:
        return
    async with db.session() as session:
        account_ids = (await session.scalars(
            select(AccountPrefs.account_id).where(
                AccountPrefs.glacier_folder_id.is_not(None),
                scope.account_filter(AccountPrefs.account_id),
            )
        )).all()
    for account_id in account_ids:
        with sealing_for(account_id):
            await _sweep_account_once(
                db, account_id, event_ring=event_ring, cfg=cfg, vapid_repo=vapid_repo,
                cursors=cursors,
            )
