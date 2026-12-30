"""
Mail that came in while nobody could be told: one line per account.

After a pause -- the server was down, its person was locked, their provider
could not be reached -- everything that arrived meanwhile appears at once.
Mail that arrived more than ANNOUNCED_LATE before it would be announced is
not, whatever date its sender wrote: its
alert becomes a record (kind `mail_in_summary`, `object_id` naming the
summary) that is shown nowhere and only keeps the mail from being announced
again, and the account gets one alert, "12 new messages".

The account's summary waits until SETTLES passed without another late mail and
none is still on its way through the pipeline, at most LONGEST_WAIT. Mail that
turns up after it was sent raises the number on the same alert, so the account
never has two. It counts what is unread and in a folder mail arrives in, so
spam and mail a rule filed away are not in it, and it is withdrawn once nothing
it counts is left unread (`settle_summaries`, called by alerts/resolve.py).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import timedelta
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import func, select, text, update

from mail_verdict.core.folder_roles import EFFECTIVE_ROLE_SQL
from mail_verdict.database.models import Account, Alert

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

KIND = "mail_summary"
RECORD_KIND = "mail_in_summary"

ANNOUNCED_LATE = timedelta(minutes=30)
SETTLES = timedelta(seconds=30)
LONGEST_WAIT = timedelta(minutes=10)

# The mail a summary `s` stands for that is still worth telling: found by its
# key, since another client moving it gives it a new row.
_LEFT = f"""
    FROM alerts r
    JOIN messages m ON m.account_id = r.account_id
        AND m.msg_key = decode(split_part(r.dedupe_key, ':', 3), 'hex')
    JOIN folders f ON f.id = m.folder_id
    LEFT JOIN folder_prefs fp ON fp.folder_id = f.id
    WHERE r.kind = '{RECORD_KIND}' AND r.object_id = s.id
      AND m.expunged_at IS NULL AND NOT m.is_seen AND NOT m.is_draft
      AND coalesce({EFFECTIVE_ROLE_SQL}, 'inbox') = 'inbox'
"""


class Due(NamedTuple):
    """A summary to send now, and the folders its mail is in."""

    alert: Alert
    folder_ids: list[uuid.UUID]


async def add_to_summary(
    session: AsyncSession, *, user_id: uuid.UUID, account_id: uuid.UUID,
    alert_ids: Collection[uuid.UUID],
) -> None:
    """Have an account's one line stand for these staged mail alerts. The
    caller holds their rows and commits."""
    summary_id = await session.scalar(
        select(Alert.id).where(
            Alert.kind == KIND, Alert.account_id == account_id, Alert.user_id == user_id,
            Alert.dismissed_at.is_(None),
        ).order_by(Alert.created_at.desc()).limit(1).with_for_update()
    )
    if summary_id is None:
        summary_id = uuid.uuid4()
        session.add(Alert(
            id=summary_id, kind=KIND, user_id=user_id, account_id=account_id, url="/",
            dedupe_key=f"mail-summary:{account_id}:{summary_id}",
            deliver_at=func.now() + SETTLES,
        ))
        await session.flush()
    else:
        await session.execute(
            update(Alert).where(Alert.id == summary_id)
            .values(delivered_at=None, deliver_at=func.now() + SETTLES)
            .execution_options(synchronize_session=False)
        )
    await session.execute(
        update(Alert).where(Alert.id.in_(alert_ids)).values(
            kind=RECORD_KIND, object_id=summary_id, delivered_at=func.now(),
            title=None, body=None, url=None,
        ).execution_options(synchronize_session=False)
    )


async def take_due(session: AsyncSession, user_id: uuid.UUID) -> tuple[list[Due], list[uuid.UUID]]:
    """
    Stamp a person's summaries that have settled as delivered, with their words.

    Returns:
        Those to send, and the ids of those nothing is left of, dismissed
    """
    rows = (await session.execute(
        text(f"""
            SELECT s.id,
                   (SELECT count(DISTINCT m.msg_key) {_LEFT}) AS mails,
                   (SELECT array_agg(DISTINCT m.folder_id) {_LEFT}) AS folder_ids
            FROM alerts s
            WHERE s.kind = '{KIND}' AND s.user_id = :user_id
              AND s.delivered_at IS NULL AND s.dismissed_at IS NULL
              AND (
                  s.created_at <= now() - CAST(:longest AS interval)
                  OR s.deliver_at <= now() AND NOT EXISTS (
                      SELECT 1 FROM alerts w
                      WHERE w.kind = 'mail' AND w.account_id = s.account_id
                        AND w.delivered_at IS NULL AND w.dismissed_at IS NULL
                  )
              )
            FOR UPDATE OF s SKIP LOCKED
        """),
        {"user_id": user_id, "longest": LONGEST_WAIT},
    )).all()
    due, empty = [], []
    for row in rows:
        alert = await session.get(Alert, row.id, populate_existing=True)
        assert alert is not None
        alert.delivered_at = await session.scalar(select(func.now()))
        if not row.mails:
            alert.dismissed_at = alert.delivered_at
            empty.append(alert.id)
            continue
        name = await session.scalar(select(Account.name).where(Account.id == alert.account_id))
        alert.title = "1 new message" if row.mails == 1 else f"{row.mails} new messages"
        alert.body = f"{name} · came in while MailVerdict was catching up"
        due.append(Due(alert, list(row.folder_ids)))
    return due, empty


async def settle_summaries(session: AsyncSession, account_ids: str, **params: object) -> list[
    uuid.UUID
]:
    """
    Dismiss the sent summaries nothing is left of.

    Args:
        session: Active AsyncSession (caller commits)
        account_ids: SQL for the accounts looked at -- one of alerts/resolve.py's
            fixed fragments, never caller-supplied text
        params: What it refers to

    Returns:
        The ids dismissed
    """
    result = await session.execute(
        text(f"""
            UPDATE alerts s SET dismissed_at = now()
            WHERE s.kind = '{KIND}' AND s.delivered_at IS NOT NULL AND s.dismissed_at IS NULL
              AND s.account_id IN ({account_ids})
              AND NOT EXISTS (SELECT 1 {_LEFT})
            RETURNING s.id
        """),
        params,
    )
    return list(result.scalars().all())
