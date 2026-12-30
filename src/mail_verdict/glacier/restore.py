"""
Restore: moving a glaciered message back onto the mail server (design
section 7). The only mechanism that can do this is an IMAP APPEND of
the stored bytes verbatim -- postimap/actions.py's insert_outbox_append,
gated on postimap.contract.supports_message_append() the same way every
other PostIMAP capability in this codebase is gated. Against an older
PostIMAP, restore answers unavailable rather than falling back to some
other mechanism: recomposing the message from structured fields (the way
an ordinary send/draft works) would lose the original Message-ID, the
DKIM signature and every received header, and there is no grant to
insert into `messages` directly.

Because restoring must work before removal is ever offered at all (this
feature's own overriding constraint), moving a message *into* the
glacier is gated on the same capability check -- see api/accounts.py's
own call to require_message_append_support.

The glacier copy is never deleted before the server's copy is observed:
between the APPEND syncing back and confirm_restore committing, the
message briefly exists in both the glacier and the target folder. That
window is short and self-clearing, and it is deliberately not hidden
earlier -- a failure during it would otherwise make the message
invisible everywhere.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, text, update

from mail_verdict.alerts.dispatch import deliver_alert
from mail_verdict.alerts.resolve import announce_alerts_dismissed
from mail_verdict.auth.ownership import owner_of_account
from mail_verdict.database.envelope import Envelope
from mail_verdict.database.models import Alert, GlacierMessage
from mail_verdict.database.repository import AlertRepository
from mail_verdict.postimap.actions import insert_outbox_append
from mail_verdict.postimap.contract import read_postimap_info, supports_message_append
from mail_verdict.seal.keys import sealing_for

if TYPE_CHECKING:
    from mail_verdict.api.event_ring import EventRing
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.push.vapid import VapidKeyRepository

logger = logging.getLogger(__name__)

# PostIMAP tells of an append it gave up itself; this is for one it counts as
# done although nothing came of it, which only this server can see.
_LOST_KIND = "restore_lost"

# What an archive row keeps nothing of once its message is elsewhere or
# deleted for good: it stays only to say what became of the message.
EMPTIED: dict[str, Any] = {
    "visible_at": None, "raw_source": None, "body_text": None, "body_html": None,
    "raw_headers": None, "envelope": {},
}


@dataclass(frozen=True)
class RestoreOutcome:
    ok: bool
    reason: str | None
    outbox_id: uuid.UUID | None = None


async def require_message_append_support(db: DatabaseConnection) -> str | None:
    """
    The sequencing rule this feature's design states explicitly: restore
    must work before removal is ever offered at all, so moving a message
    *into* the glacier is refused on exactly the same capability check
    restoring it back out is.

    Args:
        db: Database connection

    Returns:
        None if supported, otherwise a message naming the running
        PostIMAP's service version for a 501 response
    """
    async with db.session() as session:
        info = await read_postimap_info(session)
    if info is None or not supports_message_append(info):
        version = info.service_version if info else "unknown"
        return (
            "the glacier needs a newer PostIMAP than this deployment runs "
            f"(service_version={version})"
        )
    return None


async def start_restore(
    db: DatabaseConnection, glacier_id: uuid.UUID, target_folder_id: uuid.UUID,
) -> RestoreOutcome:
    """
    Section 7 step 1: insert the APPEND and mark the row "restoring".
    `visible_at` is deliberately left set -- the glacier copy stays
    visible until confirm_restore proves the server's copy exists, so a
    failure in between never makes the message invisible everywhere.

    Only acts on a row already in "glaciered" -- restoring a message
    still mid-flight (copied/verified/removing, where the live row may
    still exist or an expunge is still in flight) is not handled here.
    A row not yet at "glaciered" gets a reason naming roughly how much
    longer that is expected to take, rather than the opaque "not ready"
    every other case (already restoring, no such row) shares.

    Args:
        db: Database connection
        glacier_id: The glacier row to restore
        target_folder_id: Where to append it

    Returns:
        Whether the restore was started
    """
    capability_error = await require_message_append_support(db)
    if capability_error is not None:
        return RestoreOutcome(False, capability_error)

    async with db.session() as session:
        # Locked, so that a second request waits and then finds it restoring.
        row = (
            await session.execute(
                select(
                    GlacierMessage.account_id, GlacierMessage.is_seen, GlacierMessage.is_flagged,
                    GlacierMessage.is_answered, GlacierMessage.keywords,
                    GlacierMessage.received_at, GlacierMessage.state,
                    GlacierMessage.raw_source.is_not(None).label("has_source"),
                )
                .where(GlacierMessage.id == glacier_id)
                .with_for_update()
            )
        ).mappings().one_or_none()
        if row is None:
            return RestoreOutcome(False, "message not found")
        if row["state"] == "restoring":
            return RestoreOutcome(False, "a restore is already in progress for this message")
        if row["state"] != "glaciered":
            if row["state"] == "removing":
                return RestoreOutcome(
                    False, "this message is still being removed from the mail server -- "
                    "try again in a few minutes",
                )
            return RestoreOutcome(False, "message is not ready to restore")
        if not row["has_source"]:
            return RestoreOutcome(False, "this message has already been restored once")

        flags: list[str] = []
        if row["is_seen"]:
            flags.append("\\Seen")
        if row["is_flagged"]:
            flags.append("\\Flagged")
        if row["is_answered"]:
            flags.append("\\Answered")
        flags.extend(row["keywords"] or [])

        outbox_id = await insert_outbox_append(
            session, account_id=row["account_id"],
            raw_source=select(GlacierMessage.raw_source)
            .where(GlacierMessage.id == glacier_id)
            .scalar_subquery(),
            target_folder_id=target_folder_id, flags=flags,
            internal_date=row["received_at"] or datetime.now(timezone.utc),
        )
        await session.execute(
            text(
                "UPDATE glacier_messages SET state = 'restoring', restore_outbox_id = :oid, "
                "restore_started_at = now() WHERE id = :id"
            ),
            {"oid": outbox_id, "id": glacier_id},
        )
    return RestoreOutcome(True, None, outbox_id)


async def confirm_restores(
    db: DatabaseConnection, account_id: uuid.UUID, *, event_ring: EventRing | None = None,
    batch_size: int = 50,
) -> int:
    """
    Section 7 step 3-4: a restore is confirmed by the very outbox entry
    it created, never by matching a look-alike message. Only once
    PostIMAP itself reports the APPEND landed (`outbox.status = 'sent'`)
    is a live row even considered, and the live row that confirms it is
    the one whose content is byte-identical to the glacier's own stored
    `raw_source` -- compared by keyed digest, since the stored bytes are
    sealed and never equal. That is proof of identity that needs no
    Message-ID at all: a stored copy compared against its own content can
    never be ambiguous about which live row is "the same message" the way
    matching on a shallow attribute (a header, a size) can.

    🚨 The first version of this fix matched on `outbox.sent_message_id`,
    which the consumer contract documents as "read directly out of
    raw_source's own Message-ID header" -- correct in principle, but
    PostIMAP's extraction only recognises a Message-ID that fits on a
    single physical line, and a folded one (RFC 5322 allows wrapping any
    header across lines) leaves `sent_message_id` NULL even though the
    append succeeded and the header is right there in the appended
    bytes. A hash comparison against the exact bytes this row itself
    asked to be appended sidesteps that limitation entirely rather than
    depending on a header PostIMAP may or may not have been able to
    read back out -- content identity is what "the very outbox entry it
    created" actually cashes out to here, and a byte-for-byte match is
    strictly harder to satisfy by accident than a text comparison ever
    was. `DISTINCT ON (g.id)` guards against two content-identical live
    rows (an unrelated duplicate already sitting in the folder) matching
    the same glacier row twice in one pass.

    Found: re-point tags/verdicts/embedding hint, set restored_at, clear
    visible_at, and null the bulk columns (D9 -- the tombstone shape) in
    one transaction, then announce the move.

    Args:
        db: Database connection
        account_id: Account to check
        event_ring: Optional SSE ring
        batch_size: How many restoring rows to consider in one tick

    Returns:
        How many were confirmed
    """
    confirmed = 0
    async with db.session() as session:
        matches = (
            await session.execute(
                text(
                    """
                    SELECT DISTINCT ON (g.id)
                           g.id AS gid, m.id AS live_id, m.folder_id AS live_folder_id
                    FROM glacier_messages g
                    JOIN outbox o ON o.id = g.restore_outbox_id
                    JOIN messages m
                      ON m.account_id = g.account_id
                     AND m.folder_id = o.target_folder_id
                     AND m.expunged_at IS NULL
                     AND m.imap_uid IS NOT NULL
                     AND m.raw_source_digest = g.raw_source_digest
                    WHERE g.account_id = :account_id AND g.state = 'restoring'
                      AND o.status = 'sent'
                    ORDER BY g.id, m.id
                    LIMIT :batch
                    """
                ),
                {"account_id": account_id, "batch": batch_size},
            )
        ).mappings().all()
        for row in matches:
            gid, live_id, live_folder_id = row["gid"], row["live_id"], row["live_folder_id"]
            await session.execute(
                text("UPDATE mail_tags SET mail_id = :new_id WHERE mail_id = :gid"),
                {"new_id": live_id, "gid": gid},
            )
            await session.execute(
                text("UPDATE verdicts SET mail_id = :new_id WHERE mail_id = :gid"),
                {"new_id": live_id, "gid": gid},
            )
            await session.execute(
                text(
                    "UPDATE message_embeddings SET message_id = :new_id "
                    "WHERE message_id IS NULL AND account_id = :account_id AND msg_key = "
                    "(SELECT msg_key FROM glacier_messages WHERE id = :gid)"
                ),
                {"new_id": live_id, "account_id": account_id, "gid": gid},
            )
            await session.execute(
                text("DELETE FROM glacier_attachments WHERE glacier_message_id = :gid"),
                {"gid": gid},
            )
            with sealing_for(account_id):
                await session.execute(
                    update(GlacierMessage)
                    .where(GlacierMessage.id == gid)
                    .values(state="restored", restored_at=func.now(), **EMPTIED)
                )
            confirmed += 1
            if event_ring is not None:
                await event_ring.add(
                    account_id, "mail.updated",
                    {
                        "id": str(live_id), "account_id": str(account_id),
                        "folder_id": str(live_folder_id), "old_folder_id": str(gid),
                        "changed": ["folder_id"],
                    },
                )
                await event_ring.add(
                    account_id, "folder.changed", {"account_id": str(account_id)},
                )
    return confirmed


def _lost_key(outbox_id: uuid.UUID | None, glacier_id: uuid.UUID) -> str:
    return f"restore-lost:{outbox_id or glacier_id}"


async def _tell_of_lost(
    db: DatabaseConnection, account_id: uuid.UUID, glacier_id: uuid.UUID, dedupe_key: str,
    *, event_ring: EventRing | None, vapid_repo: VapidKeyRepository | None,
) -> None:
    """One notice in the owner's bell that names the mail, and on their devices."""
    async with db.session() as session:
        owner = await owner_of_account(session, account_id)
        envelope = await session.scalar(
            select(GlacierMessage.envelope).where(GlacierMessage.id == glacier_id)
        )
    if owner is None:
        return
    subject = Envelope.of(envelope or {}).subject or "(no subject)"
    alert = await AlertRepository(db).create_user_alert(
        user_id=owner, account_id=account_id, kind=_LOST_KIND, dedupe_key=dedupe_key,
        title="Not put back from the archive",
        body=f"“{subject}” did not arrive on the mail server. The copy in the archive is safe.",
        url=f"/?message={glacier_id}",
    )
    if alert is not None:
        await deliver_alert(db, event_ring, vapid_repo, alert)


async def reopen_arrived_restores(
    db: DatabaseConnection, account_id: uuid.UUID, *, event_ring: EventRing | None = None,
) -> int:
    """
    A restore that was given up although its message did reach the folder goes
    back to "restoring", for confirm_restores to finish. Left alone, the mail
    would stay in the archive and in the folder, and putting it back once more
    would add another copy.

    Its own transaction, before the one that empties the archive row: an
    archived mail and its live twin may only lose one of the two.
    resolve_duplicate, which removes the live one, holds the archive row and
    refuses one that is restoring.

    A notice that the message never arrived is taken back with it.

    Args:
        db: Database connection
        account_id: Account to check
        event_ring: Optional SSE ring

    Returns:
        How many were reopened
    """
    async with db.session() as session:
        reopened = (
            await session.execute(
                text(
                    """
                    UPDATE glacier_messages g SET state = 'restoring', last_error = NULL
                    FROM outbox o
                    WHERE g.account_id = :account_id AND g.state = 'glaciered'
                      AND g.restored_at IS NULL
                      AND o.id = g.restore_outbox_id AND o.status = 'sent'
                      AND EXISTS (
                        SELECT 1 FROM messages m
                        WHERE m.account_id = g.account_id
                          AND m.folder_id = o.target_folder_id
                          AND m.expunged_at IS NULL AND m.imap_uid IS NOT NULL
                          AND m.raw_source_digest = g.raw_source_digest
                      )
                    RETURNING g.id, g.restore_outbox_id
                    """
                ),
                {"account_id": account_id},
            )
        ).all()
        taken_back = list(await session.scalars(
            update(Alert)
            .where(
                Alert.kind == _LOST_KIND, Alert.dismissed_at.is_(None),
                Alert.dedupe_key.in_([_lost_key(o, g) for g, o in reopened]),
            )
            .values(dismissed_at=func.now())
            .returning(Alert.id)
        )) if reopened else []
    if taken_back:
        await announce_alerts_dismissed(db, event_ring, taken_back)
    for glacier_id, _outbox_id in reopened:
        logger.info(
            "Glacier restore arrived after it was given up",
            extra={"account_id": str(account_id), "glacier_id": str(glacier_id)},
        )
    return len(reopened)


async def fail_stale_restores(
    db: DatabaseConnection, account_id: uuid.UUID, *, timeout_seconds: int,
    event_ring: EventRing | None = None, vapid_repo: VapidKeyRepository | None = None,
) -> int:
    """
    Section 7 step 5: a restore whose outbox row dead-lettered, or one that
    was sent and has run past its timeout with no live row appearing, goes
    back to "glaciered" for a retry -- the glacier copy was never
    deleted, so nothing here is destructive. While the outbox row is still
    to be sent (the account is disconnected or locked) the restore is on
    its way, however long that takes: a retry would put the message there
    twice. A sent one has failed when PostIMAP compared the target folder
    with the server a whole timeout after the message was sent and it is not
    there. Time alone says nothing: everything may have been down for hours
    since. Nor does the folder's next comparison, which may have begun before
    the message was sent and ended after. A message that turns up later all
    the same is taken back by reopen_arrived_restores.

    The owner is told of each one that was not given up by PostIMAP, whose own
    notice names the others.

    🚨 `restored_at IS NULL` is checked in addition to `state =
    'restoring'`, not merely instead of it -- confirm_restores setting
    the terminal 'restored' state (see the migration adding it) is what
    makes the state check alone sufficient in the ordinary case, but a
    completed restore must never be flippable to failed by this function
    under any state a future change might leave it in.

    Args:
        db: Database connection
        account_id: Account to check
        timeout_seconds: How long a restore may run before it counts as
            failed
        event_ring: Optional SSE ring
        vapid_repo: For the push to the owner's browsers

    Returns:
        How many were reverted
    """
    failed = 0
    unannounced: list[tuple[uuid.UUID, str]] = []
    async with db.session() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT g.id, g.restore_outbox_id, o.status
                    FROM glacier_messages g
                    LEFT JOIN outbox o ON o.id = g.restore_outbox_id
                    LEFT JOIN folders f
                           ON f.id = o.target_folder_id AND f.deleted_at IS NULL
                    WHERE g.account_id = :account_id AND g.state = 'restoring'
                      AND g.restored_at IS NULL
                      AND (
                        o.status = 'dead'
                        OR (
                          o.id IS NULL
                          AND g.restore_started_at < now() - make_interval(secs => :timeout)
                        )
                        OR (
                          o.status = 'sent'
                          AND CASE WHEN f.id IS NULL THEN now() ELSE f.last_synced_at END
                              > o.updated_at + make_interval(secs => :timeout)
                        )
                      )
                    """
                ),
                {"account_id": account_id, "timeout": timeout_seconds},
            )
        ).mappings().all()
        for row in rows:
            reason = "the restore's outbox entry failed permanently" if row["status"] == "dead" \
                else "the restore did not complete within the timeout"
            await session.execute(
                update(GlacierMessage)
                .where(GlacierMessage.id == row["id"])
                .values(state="glaciered", last_error=reason)
            )
            failed += 1
            if row["status"] != "dead":
                unannounced.append((row["id"], _lost_key(row["restore_outbox_id"], row["id"])))
            logger.warning(
                "Glacier restore failed, copy intact",
                extra={"account_id": str(account_id), "glacier_id": str(row["id"])},
            )
    # After the state is committed: the notice says what is true by then.
    for glacier_id, dedupe_key in unannounced:
        await _tell_of_lost(
            db, account_id, glacier_id, dedupe_key, event_ring=event_ring, vapid_repo=vapid_repo,
        )
    return failed
