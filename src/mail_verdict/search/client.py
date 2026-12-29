"""
Asking a person's search file from the web process, and telling whether what
answered was behind the rows.

A file is filled by another process, a moment after the database changed. It
can lag for longer: right after a person's keys arrived, while a lost file is
made again, or because the writer is not running. So that no answer is taken
for the whole truth then, every answer names the journal positions it was
given at, and those are compared here with the journal itself.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, NamedTuple

from sqlalchemy import text

from mail_verdict.glacier.rows import touches_glacier
from mail_verdict.processes import search as processes

if TYPE_CHECKING:
    from mail_verdict.auth.scope import Scope
    from mail_verdict.database.connection import DatabaseConnection

# A change younger than this is on its way as usual: nothing to say about it.
_USUAL_DELAY_SECONDS = 5.0
# How long an answer waits for the asker's own last change to be in it.
_PATIENCE_SECONDS = 1.0
_LOOK_AGAIN_SECONDS = 0.03

# Per account: whether anything follows the position, how old the oldest of it
# is, and whether the position belongs to this database at all. Read from the
# table and not through journal_after(): a line that is not safe to pass yet
# is still one the file cannot have.
_BEHIND = text("""
    SELECT count(j.oldest) > 0 AS behind,
           coalesce(extract(epoch FROM now() - min(j.oldest)), 0) AS seconds,
           coalesce(bool_or(
               journal_cursor_state(p.account_id, p.xid, p.seq, p.tag) <> 'current'
           ), false) AS lost
    FROM unnest(
        CAST(:accounts AS uuid[]), CAST(:xids AS bigint[]), CAST(:seqs AS bigint[]),
        CAST(:tags AS integer[])
    ) AS p (account_id, xid, seq, tag)
    LEFT JOIN LATERAL (
        SELECT at AS oldest FROM journal
        WHERE account_id = p.account_id AND (xid, seq) > (p.xid, p.seq)
        ORDER BY xid, seq LIMIT 1
    ) j ON true
""")

# A first copy writes no lines, so what it has brought so far may be missing.
_FIRST_SYNC = text("""
    SELECT EXISTS (
        SELECT 1 FROM folders f JOIN accounts a ON a.id = f.account_id
        WHERE f.account_id = ANY(:accounts) AND a.is_active
          AND f.backfill_total IS NOT NULL AND NOT f.initial_sync_done AND f.deleted_at IS NULL
    )
""")


class Found(NamedTuple):
    """An answer. `catching_up`: the file did not hold everything yet, so
    something older or very new can be missing. Without a usable file `answer`
    is None."""

    answer: dict[str, Any] | None
    catching_up: bool


@dataclass(frozen=True)
class MailFilter:
    """Which of the asker's mail a search looks at."""

    account_id: uuid.UUID | None = None
    folder_ids: Sequence[uuid.UUID] | None = None
    received_after: datetime | None = None
    received_before: datetime | None = None
    is_seen: bool | None = None


async def ask_about_mail(
    db: DatabaseConnection, scope: Scope, operation: str, narrowed: MailFilter,
    **arguments: Any,
) -> Found:
    """
    Ask about the mail of `scope` that `narrowed` leaves.

    Raises:
        PersonLocked: They are locked
        SearchUnavailable: No search process answered
    """
    reach = replace(scope, account_ids=scope.narrow(narrowed.account_id))
    async with db.session() as session:
        archives = await touches_glacier(
            session, account_ids=reach.account_ids, folder_ids=None,
        )
    after, before = narrowed.received_after, narrowed.received_before
    return await _ask(
        db, reach, operation, reach.account_ids, own_changes=False,
        folder_ids=_texts(narrowed.folder_ids) if narrowed.folder_ids is not None else None,
        archive_folder_ids=_texts(archives), received_after=after.timestamp() if after else None,
        received_before=before.timestamp() if before else None, is_seen=narrowed.is_seen,
        **arguments,
    )


async def ask_about_people(
    db: DatabaseConnection, scope: Scope, operation: str, **arguments: Any,
) -> Found:
    """Ask about contacts and people written with. A contact just saved is in
    the answer: it waits a moment for that. Raises as `ask_about_mail`."""
    return await _ask(
        db, scope, operation, scope.dav_account_ids, own_changes=True, **arguments,
    )


async def _ask(
    db: DatabaseConnection, scope: Scope, operation: str, accounts: Iterable[uuid.UUID], *,
    own_changes: bool, **arguments: Any,
) -> Found:
    wanted = [str(account) for account in accounts]
    until = time.monotonic() + _PATIENCE_SECONDS
    while True:
        answer = await processes.ask(scope, operation, **arguments)
        state = answer.pop("state")
        behind, seconds, lost = await _behind(db, {a: state[a] for a in wanted if a in state})
        if not (own_changes and behind and time.monotonic() < until):
            break
        await asyncio.sleep(_LOOK_AGAIN_SECONDS)
    complete = all(account in state and state[account][3] for account in wanted)
    async with db.session() as session:
        syncing = await session.scalar(
            _FIRST_SYNC, {"accounts": [uuid.UUID(a) for a in wanted]},
        )
    return Found(
        answer or None,
        bool(lost or syncing or not complete or seconds > _USUAL_DELAY_SECONDS),
    )


async def _behind(
    db: DatabaseConnection, positions: dict[str, list[Any]],
) -> tuple[bool, float, bool]:
    if not positions:
        return False, 0.0, False
    async with db.session() as session:
        row = (await session.execute(_BEHIND, {
            "accounts": [uuid.UUID(a) for a in positions],
            "xids": [p[0] for p in positions.values()],
            "seqs": [p[1] for p in positions.values()],
            "tags": [p[2] for p in positions.values()],
        })).one()
    return row.behind, float(row.seconds), row.lost


def _texts(ids: Iterable[uuid.UUID]) -> list[str]:
    return [str(i) for i in ids]
