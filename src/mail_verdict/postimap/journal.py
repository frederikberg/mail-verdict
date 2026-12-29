"""
Reading PostIMAP's journal without missing a line.

A NOTIFY is gone when nobody listens; the journal keeps every change for
weeks. A reader stores its position per account -- the transaction and the line
number, with that line's tag -- and asks for what comes after it. Who reads,
and what happens with the lines, is `background/journal.py`'s; the search file
keeps its positions inside itself.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import timedelta
from typing import Literal, NamedTuple

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.database.models import JournalCursor, JournalLine, Message
from mail_verdict.postimap.listener import PostimapEvent

CursorState = Literal["current", "gap", "stale"]


class Position(NamedTuple):
    """The last line a reader handled in one account's journal."""

    xid: int
    seq: int
    tag: int | None


# Before the first line of an account. A new account's journal is read from
# here: its first sync wrote no lines.
BEGINNING = Position(0, 0, None)


class Behind(NamedTuple):
    """An account whose journal a reader has not read to its end."""

    account_id: uuid.UUID
    user_id: uuid.UUID
    position: Position
    state: CursorState


# A cursor that is not `current` counts as behind also when nothing follows it:
# after a restore its number lies in the future.
_BEHIND = text("""
    SELECT o.account_id, o.user_id, COALESCE(c.xid, 0) AS xid, COALESCE(c.seq, 0) AS seq, c.tag,
           journal_cursor_state(o.account_id, COALESCE(c.xid, 0), COALESCE(c.seq, 0), c.tag)
               AS state
    FROM (
        SELECT account_id, user_id FROM account_owners WHERE :mail
        UNION ALL
        SELECT dav_account_id, user_id FROM dav_account_owners WHERE :dav
    ) o
    LEFT JOIN journal_cursors c ON c.consumer = :consumer AND c.account_id = o.account_id
    WHERE o.user_id = ANY(:people)
      AND (
          journal_cursor_state(o.account_id, COALESCE(c.xid, 0), COALESCE(c.seq, 0), c.tag)
              <> 'current'
          OR EXISTS (
              SELECT 1 FROM journal_after(
                  o.account_id, COALESCE(c.xid, 0), COALESCE(c.seq, 0), 1
              )
          )
      )
""")


async def accounts_behind(
    session: AsyncSession, consumer: str, people: Sequence[uuid.UUID], *, mail: bool, dav: bool,
) -> list[Behind]:
    """The mail and DAV accounts of `people` with lines `consumer` has not read."""
    rows = await session.execute(
        _BEHIND, {"consumer": consumer, "people": list(people), "mail": mail, "dav": dav},
    )
    return [
        Behind(r.account_id, r.user_id, Position(r.xid, r.seq, r.tag), r.state) for r in rows
    ]


async def lines_after(
    session: AsyncSession, account_id: uuid.UUID, position: Position, limit: int,
) -> list[JournalLine]:
    """The next lines of an account's journal, in the order they are safe to
    read in: none can still appear before the last one returned."""
    after = text("SELECT * FROM journal_after(:account, :xid, :seq, :limit)").bindparams(
        account=account_id, xid=position.xid, seq=position.seq, limit=limit,
    )
    return list(await session.scalars(
        select(JournalLine).from_statement(after.columns(*JournalLine.__table__.columns))
    ))


def position_of(line: JournalLine) -> Position:
    """The position after a line was handled."""
    return Position(line.xid, line.seq, line.tag)


async def position_now(session: AsyncSession) -> Position:
    """After everything that can be read now. A reader with a gap takes this
    first and then compares its own state with the tables, so that nothing
    falls between the two."""
    row = (await session.execute(text("SELECT xid, seq FROM journal_now()"))).one()
    return Position(row.xid, row.seq, None)


async def state_of(
    session: AsyncSession, account_id: uuid.UUID, position: Position,
) -> CursorState:
    """Whether a stored position can be read on from."""
    state: CursorState = await session.scalar(
        text("SELECT journal_cursor_state(:account, :xid, :seq, CAST(:tag AS integer))"),
        {"account": account_id, **position._asdict()},
    )
    return state


async def store_position(
    session: AsyncSession, consumer: str, account_id: uuid.UUID, user_id: uuid.UUID,
    position: Position,
) -> None:
    """Remember how far `consumer` has come."""
    values = {"user_id": user_id, **position._asdict(), "updated_at": func.now()}
    await session.execute(
        pg_insert(JournalCursor)
        .values(consumer=consumer, account_id=account_id, **values)
        .on_conflict_do_update(index_elements=["consumer", "account_id"], set_=values)
    )


# Mail reaches the tables a little after it arrived; how far before a reader's
# last look a gap is searched for it. Readers handle a mail twice without harm.
_ARRIVAL_MARGIN = timedelta(hours=1)


async def arrivals_since(
    session: AsyncSession, consumer: str, account_id: uuid.UUID,
) -> list[PostimapEvent]:
    """
    The mail that arrived in a gap of a reader's journal, oldest first, each as
    the line that is gone would have announced it. Told by when the mail itself
    arrived, so mail mirrored again during the gap is not among it.
    """
    looked = await session.scalar(
        select(JournalCursor.updated_at).where(
            JournalCursor.consumer == consumer, JournalCursor.account_id == account_id,
        )
    )
    if looked is None:
        return []
    rows = await session.execute(
        select(Message.id, Message.folder_id, Message.received_at, Message.msg_key).where(
            Message.account_id == account_id, Message.expunged_at.is_(None),
            Message.received_at > looked - _ARRIVAL_MARGIN,
        ).order_by(Message.received_at)
    )
    return [
        PostimapEvent(
            v=2, type="message", op="insert", id=str(row.id), account_id=str(account_id),
            folder_id=str(row.folder_id), origin="sync", at=row.received_at,
            msg_key=row.msg_key,
        )
        for row in rows
    ]
