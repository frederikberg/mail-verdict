"""
The server's own guarantee that one message is sent once, whatever the
client does.

Two independent checks, because they catch different repeats:

- An idempotency key the caller generates per composed message. The same
  request arriving twice -- a double press, a retry after a lost response
  -- finds the first one's OutboxSubmission row and is answered with that
  row rather than creating another. A client whose first answer was lost
  goes on letting its person write, so a repeat can carry another text than
  the row does. It creates nothing either, and is told so: the submission
  keeps a fingerprint of what was asked for.
- A draft already on its way out. Two sends naming the same
  replaces_message_id are the same message sent twice even when they share
  nothing else, including a key -- a client that lost its own guard cannot
  be relied on to send one. Only a send that can no longer reach anyone
  frees the draft again: one undone inside its window, or one PostIMAP
  dead-lettered (the draft is removed only once a send succeeds, so it is
  still there to resend).

A key belongs to the user who sent it (mail_actions.submissions.scoped_key):
two users sending the same key are unrelated, and neither is answered with
the other's row.

Each check runs under a transaction-scoped advisory lock on the thing it
is about, so two concurrent requests are serialised rather than both
reading "nothing yet" -- the second waits for the first to commit and then
sees its row. The lock is released at commit or rollback.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.database.models import Outbox, OutboxSubmission, PendingSend
from mail_verdict.mail_actions.submissions import scoped_key


async def _lock(session: AsyncSession, name: str) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:name, 0))"), {"name": name},
    )


def fingerprint_of(
    *, account_id: uuid.UUID, identity_id: uuid.UUID | None, to: Sequence[str] | None,
    cc: Sequence[str] | None, bcc: Sequence[str] | None, subject: str | None,
    body_text: str | None, body_html: str | None,
    attachments: Sequence[tuple[str, str | None, bytes, str | None]],
) -> str:
    """
    A digest of the mail a request asks for, as far as a person wrote or chose
    it: from whom, to whom, what it says and its files. The draft and the
    conversation it belongs to are not in it, since a client changes those by
    itself, nor the names it makes up for pictures inside the text.

    Args:
        account_id: The account
        identity_id: The identity asked for
        to, cc, bcc: Recipients
        subject, body_text, body_html: As they were asked for
        attachments: (filename, content_type, data, content_id) of each file

    Returns:
        A hex digest, equal for two requests asking for the same mail. It is
        stored as a keyed hash of this
    """
    html = body_html or ""
    for index, (*_, content_id) in enumerate(attachments):
        if content_id:
            html = html.replace(f"cid:{content_id}", f"cid:#{index}")
    canonical = json.dumps([
        str(account_id), str(identity_id or ""), list(to or []), list(cc or []), list(bcc or []),
        subject or "", body_text or "", html,
        [[name, hashlib.sha256(data).hexdigest()] for name, _type, data, _cid in attachments],
    ])
    return hashlib.sha256(canonical.encode()).hexdigest()


async def find_submission(
    session: AsyncSession, user_id: uuid.UUID, client_key: uuid.UUID, fingerprint: str,
) -> tuple[OutboxSubmission, bool] | None:
    """
    The earlier submission carrying this key, if any -- holding the key's
    lock until the caller's transaction ends, so a concurrent request with
    the same key cannot also find none.

    Args:
        session: Active AsyncSession (caller commits)
        user_id: The user the key belongs to
        client_key: The caller's key for this composed message
        fingerprint: fingerprint_of() this request

    Returns:
        The earlier OutboxSubmission and whether it asked for the same mail,
        or None if this is the first
    """
    idempotency_key = scoped_key(user_id, client_key)
    await _lock(session, f"outbox-submission:{idempotency_key}")
    row = (await session.execute(
        select(
            OutboxSubmission,
            (OutboxSubmission.fingerprint == fingerprint).label("same_mail"),
        ).where(OutboxSubmission.idempotency_key == idempotency_key)
    )).one_or_none()
    # One stored without a fingerprint cannot be said to be the same.
    return None if row is None else (row.OutboxSubmission, bool(row.same_mail))


async def record_submission(
    session: AsyncSession, user_id: uuid.UUID, client_key: uuid.UUID, kind: str,
    target_id: uuid.UUID, fingerprint: str,
) -> None:
    """Record the row a keyed request created, in the same transaction as
    the row itself -- a request that fails before commit leaves the key
    unused, so retrying it after fixing whatever failed still works."""
    session.add(
        OutboxSubmission(
            idempotency_key=scoped_key(user_id, client_key), kind=kind, target_id=target_id,
            user_id=user_id, fingerprint=fingerprint,
        )
    )
    await session.flush()


async def draft_send_in_flight(session: AsyncSession, draft_message_id: uuid.UUID) -> bool:
    """
    Whether a send naming this draft is already staged or queued -- holding
    the draft's lock until the caller's transaction ends.

    Args:
        session: Active AsyncSession (caller commits)
        draft_message_id: The messages.id of the draft being sent

    Returns:
        True if an uncancelled staged send, or a send outbox row that is
        not dead, already names it
    """
    await _lock(session, f"outbox-draft-send:{draft_message_id}")
    staged = await session.scalar(
        select(PendingSend.id)
        .where(
            PendingSend.replaces_message_id == draft_message_id,
            PendingSend.cancelled_at.is_(None),
        )
        .limit(1)
    )
    if staged is not None:
        return True
    queued = await session.scalar(
        select(Outbox.id)
        .where(
            Outbox.replaces_message_id == draft_message_id,
            Outbox.kind == "send",
            Outbox.status != "dead",
        )
        .limit(1)
    )
    return queued is not None
