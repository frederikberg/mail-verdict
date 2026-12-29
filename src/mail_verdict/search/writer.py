"""
Keeps every unlocked person's search file up to date. Runs in the writer
process and is the only thing that writes one.

One account after another: first what the journal says has changed, then one
batch of older mail, newest first, until all of it is there. Between two
batches everybody else has their turn.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import apsw
from sqlalchemy import select, tuple_

from mail_verdict.auth.scope import Scope
from mail_verdict.background.people import opened
from mail_verdict.database.models import Message
from mail_verdict.postimap.journal import lines_after, position_now, position_of, state_of
from mail_verdict.postimap.listener import PostimapEvent
from mail_verdict.seal.keys import current_ring, unlocked
from mail_verdict.search.file import (
    AccountProgress,
    file_path,
    open_file,
    progress_of,
    store_progress,
)

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

logger = logging.getLogger(__name__)

_JOURNAL_BATCH = 200
_FILL_BATCH = 400
_POLL_SECONDS = 5.0
# Mail without a date is filled in last, with the oldest.
_NO_DATE = datetime(1970, 1, 1, tzinfo=UTC)


class _Entry(NamedTuple):
    """What is indexed of one message."""

    id: uuid.UUID
    subject: str
    sender: str


class SearchFileWriter:
    """The writer's loop."""

    def __init__(self, db: DatabaseConnection, directory: Path, lock_key: int) -> None:
        """
        Args:
            db: Database connection
            directory: Where the files are
            lock_key: Advisory lock that keeps a second server from writing them
        """
        self._db, self._directory, self._lock_key = db, directory, lock_key
        self._arrivals = unlocked().arrivals()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start the loop."""
        self._directory.mkdir(parents=True, exist_ok=True)
        self._task = asyncio.create_task(self._loop(), name="search-file-writer")

    async def stop(self) -> None:
        """Stop after the batch at hand."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def nudge(self, _event: PostimapEvent) -> None:
        """Something changed: look now."""
        self._arrivals.nudge()

    async def _loop(self) -> None:
        while True:
            more = False
            async with self._db.advisory_lock(self._lock_key) as acquired:
                for user_id in unlocked().ready_people() if acquired else ():
                    try:
                        more = await self.bring_up_to_date(user_id) or more
                    except Exception:
                        logger.exception(
                            "Could not write a search file", extra={"user_id": str(user_id)},
                        )
            if not more:
                await self._arrivals.wait(_POLL_SECONDS)

    async def bring_up_to_date(self, user_id: uuid.UUID) -> bool:
        """
        One step for one person: a batch of changes and a batch of older mail
        for each of their accounts.

        Returns:
            Whether more is waiting
        """
        more = False
        async with opened(self._db, user_id) as (scope, _):
            ring = current_ring()
            path = file_path(self._directory, user_id, ring)
            self._remove_left_behind(user_id, path)
            with contextlib.closing(self._opened_file(path)) as connection:
                for account_id in scope.account_ids:
                    more = await self._account(connection, scope, account_id) or more
        return more

    def _opened_file(self, path: Path) -> apsw.Connection:
        """The person's file, or a new one in place of one that is damaged."""
        try:
            return open_file(path, current_ring(), write=True)
        except apsw.NotADBError:
            logger.warning("A search file was damaged; it is made again")
            _remove(path)
            return open_file(path, current_ring(), write=True)

    def _remove_left_behind(self, user_id: uuid.UUID, path: Path) -> None:
        """Files of keys this person replaced."""
        for other in self._directory.glob(f"{user_id}-*.db"):
            if other != path:
                _remove(other)

    async def _account(
        self, connection: apsw.Connection, scope: Scope, account_id: uuid.UUID,
    ) -> bool:
        progress = progress_of(connection, account_id)
        async with self._db.session() as session:
            if progress is None or (
                await state_of(session, account_id, progress.position) != "current"
            ):
                # Nothing indexed, or lines are missing: go through all mail
                # again and take changes from here on.
                progress = AccountProgress(await position_now(session), None, False)
            lines = await lines_after(session, account_id, progress.position, _JOURNAL_BATCH)
            changed = {uuid.UUID(line.row_id) for line in lines if line.type == "message"}
            present = await self._entries(session, Message.id.in_(changed)) if changed else []
            older: list[_Entry] = []
            before, complete = progress.before, progress.complete
            if not complete:
                older, before, complete = await self._older(session, account_id, before)
        # On a thread of its own: this process has other people's keys to keep
        # in step meanwhile.
        await asyncio.to_thread(
            _write, connection, account_id, changed, [*present, *older],
            AccountProgress(position_of(lines[-1]) if lines else progress.position,
                            before, complete),
        )
        return len(lines) == _JOURNAL_BATCH or not complete

    async def _entries(self, session: Any, condition: Any) -> list[_Entry]:
        rows = await session.execute(
            select(Message.id, Message.envelope).where(condition, Message.expunged_at.is_(None))
        )
        return [_entry(row.id, row.envelope) for row in rows]

    async def _older(
        self, session: Any, account_id: uuid.UUID, before: tuple[datetime, uuid.UUID] | None,
    ) -> tuple[list[_Entry], tuple[datetime, uuid.UUID] | None, bool]:
        """The next batch of old mail, where to go on after it, and whether
        that was the last."""
        dated = select(
            Message.id, Message.envelope, Message.received_at,
        ).where(Message.account_id == account_id, Message.expunged_at.is_(None))
        query = dated.where(Message.received_at.is_not(None))
        if before is not None:
            query = query.where(tuple_(Message.received_at, Message.id) < before)
        rows = (await session.execute(
            query.order_by(Message.received_at.desc(), Message.id.desc()).limit(_FILL_BATCH)
        )).all()
        if len(rows) == _FILL_BATCH:
            last = (rows[-1].received_at, rows[-1].id)
            return [_entry(r.id, r.envelope) for r in rows], last, False
        undated = (await session.execute(dated.where(Message.received_at.is_(None)))).all()
        return [_entry(r.id, r.envelope) for r in (*rows, *undated)], before, True


def _entry(message_id: uuid.UUID, envelope: dict[str, Any]) -> _Entry:
    return _Entry(message_id, envelope.get("subject") or "", envelope.get("from") or "")


def _write(
    connection: apsw.Connection, account_id: uuid.UUID, changed: set[uuid.UUID],
    entries: Sequence[_Entry], progress: AccountProgress,
) -> None:
    """Index and move the positions, in one transaction."""
    with connection:
        for message_id in changed | {entry.id for entry in entries}:
            # Also before indexing: a message can come by both ways.
            for (doc,) in connection.execute(
                "DELETE FROM message WHERE id = ? RETURNING doc", (str(message_id),),
            ).fetchall():
                connection.execute("DELETE FROM words WHERE rowid = ?", (doc,))
        for entry in {entry.id: entry for entry in entries}.values():
            connection.execute(
                "INSERT INTO message (id, account) VALUES (?, ?)",
                (str(entry.id), str(account_id)),
            )
            connection.execute(
                "INSERT INTO words (rowid, subject, sender) VALUES (?, ?, ?)",
                (connection.last_insert_rowid(), entry.subject, entry.sender),
            )
        store_progress(connection, account_id, progress)


def _remove(path: Path) -> None:
    for name in (path, path.with_name(f"{path.name}-wal"), path.with_name(f"{path.name}-shm")):
        name.unlink(missing_ok=True)
