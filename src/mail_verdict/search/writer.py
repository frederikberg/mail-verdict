"""
Keeps every unlocked person's search file up to date. Runs in the writer
process and is the only thing that writes one.

Two ways lead to a complete file, and both can stop anywhere and go on:

- The journal names what changed. The position reached is in the file, moved
  in the transaction that indexed.
- Comparing the file with the rows finds what the journal does not name: all
  of it after a file was lost, what a first sync or a deleted folder brought
  (they write no line per message), and archived mail, which is in tables of
  this server's own. It runs when an account's keys arrive, after such a line,
  and once an hour. What it finds missing is read newest first.

So that nobody waits for anybody else, one turn gives everybody with news a
batch, then one person with old mail to read a batch, and hands on. The word
index leaves pieces behind that have to be merged; that waits until nothing
else is left, goes in small steps, and rests after each, or it would push
other people's files out of the disk cache.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from functools import partial
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Any

import apsw
from sqlalchemy import select, text

from mail_verdict.background.people import opened
from mail_verdict.database.models import User
from mail_verdict.embeddings.provider import resolve_active_embedding_model
from mail_verdict.embeddings.repository import EmbeddingRepository
from mail_verdict.postimap.journal import (
    BEGINNING,
    Position,
    lines_after,
    position_now,
    position_of,
    state_of,
)
from mail_verdict.postimap.listener import PostimapEvent
from mail_verdict.processes import STOP_GRACE_SECONDS
from mail_verdict.seal.keys import current_ring, unlocked, when_locked
from mail_verdict.search import fill, rows
from mail_verdict.search.file import (
    DAMAGED,
    MODEL,
    OUTDATED,
    VECTORS_PENDING,
    AccountProgress,
    damage_mark,
    file_path,
    marks,
    meta_of,
    open_file,
    progress_of,
    remove_file,
    store_progress,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection

    from mail_verdict.auth.scope import Scope
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.database.models import JournalLine
    from mail_verdict.settings.service import SettingsService

logger = logging.getLogger(__name__)

# What the trigger on glacier_messages notifies, with the account: that table is
# this server's own, so PostIMAP's journal does not name its changes.
ARCHIVE_CHANNEL = "mail_verdict_archive"

_JOURNAL_BATCH = 200
_FILL_BATCH = 400
# A card can be mostly photo.
_CONTACT_BATCH = 50
_OPEN_FILES = 8

_POLL_SECONDS = 5.0
_COMPARE_SECONDS = 3600.0
# While a first sync runs, which names nothing it brings.
_COMPARE_SYNCING_SECONDS = 15.0
# A deleted folder's messages go once the mail server confirmed it.
_FOLDER_GONE_SECONDS = 30.0
_ARCHIVE_SETTLES_SECONDS = 1.0
# A NOTIFY can arrive before its line may be read: look again this soon.
_AGAIN_SECONDS = (0.02, 0.05, 0.1, 0.2, 0.5, 1.0, 2.0)
_MODEL_CHECK_SECONDS = 30.0
_REST_AFTER_MERGE = 3
_AFTER_ERROR_SECONDS = 30.0
# How long whoever stops waits for a batch that is being written; what is left
# of the process's time goes to what stops after it.
_BATCH_ENDS_SECONDS = STOP_GRACE_SECONDS - 3.0


@dataclass(eq=False)
class _Account:
    """What is known of one account's place in its person's file."""

    id: uuid.UUID
    user_id: uuid.UUID
    is_dav: bool
    position: Position = BEGINNING
    # What is not in the file yet, newest first: messages (or contacts), and
    # keys of messages that are there without their vector.
    missing: deque[uuid.UUID] = field(default_factory=deque)
    vectors: deque[bytes] = field(default_factory=deque)
    compare_at: float = 0.0
    # Tries left to find the lines a NOTIFY announced, and when.
    again: int = 0
    again_at: float = 0.0
    not_before: float = 0.0


class SearchFileWriter:
    """The writer's loop."""

    def __init__(
        self, db: DatabaseConnection, directory: Path, lock_key: int, settings: SettingsService,
        *, prune_models: bool,
    ) -> None:
        """
        Args:
            db: Database connection
            directory: Where the files are
            lock_key: Advisory lock that keeps a second server from writing them
            settings: Which embedding model search answers from
            prune_models: Whether vectors of a model a person's search has
                moved on from are deleted from the database
        """
        self._db, self._directory, self._lock_key = db, directory, lock_key
        self._settings, self._prune = settings, prune_models
        self._embeddings = EmbeddingRepository(db)
        self._arrivals = unlocked().arrivals()
        self._accounts: dict[uuid.UUID, _Account] = {}
        self._people: set[uuid.UUID] = set()
        # Which key each of them has, by its id: a file opens with one only.
        self._keys: dict[uuid.UUID, bytes] = {}
        self._news: set[uuid.UUID] = set()
        self._reload = True
        self._files: OrderedDict[uuid.UUID, tuple[Path, apsw.Connection]] = OrderedDict()
        self._untidy: OrderedDict[uuid.UUID, None] = OrderedDict()
        self._turns: deque[uuid.UUID] = deque()
        # Per person: the model their file holds, and when to look again
        # whether it can be the configured one.
        self._models: dict[uuid.UUID, str] = {}
        self._model_checked: dict[uuid.UUID, float] = {}
        self._rest_until = 0.0
        self._task: asyncio.Task[None] | None = None
        when_locked(self._forget)

    async def start(self) -> None:
        """Start the loop."""
        self._directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._task = asyncio.create_task(self._lead(), name="search-file-writer")

    async def stop(self) -> None:
        """Stop after the batch at hand."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        while self._files:
            self._files.popitem()[1][1].close()

    # --- What it is told ---------------------------------------------------

    async def on_change(self, event: PostimapEvent) -> None:
        """PostIMAP wrote a line."""
        account_id = uuid.UUID(event.account_id)
        if event.type in ("account", "dav_account") or account_id not in self._accounts:
            self._reload = True
        self._news.add(account_id)
        self._arrivals.nudge()

    def _archive_changed(self, _connection: Any, _pid: int, _channel: str, payload: str) -> None:
        """Archived mail of an account came, went or was read."""
        if (account := self._accounts.get(uuid.UUID(payload))) is not None:
            # A run over many messages says so for each.
            account.compare_at = min(
                account.compare_at, time.monotonic() + _ARCHIVE_SETTLES_SECONDS,
            )
            self._arrivals.nudge()

    def vector_written(self, account_id: uuid.UUID, msg_key: bytes) -> None:
        """A message's vector is in its row now."""
        if (account := self._accounts.get(account_id)) is not None:
            account.vectors.appendleft(msg_key)
            self._arrivals.nudge()

    def _forget(self, user_id: uuid.UUID) -> None:
        """Somebody was locked."""
        self._people.discard(user_id)
        self._untidy.pop(user_id, None)
        self._accounts = {a.id: a for a in self._accounts.values() if a.user_id != user_id}
        # Closed by the loop, which may be writing to it.
        self._arrivals.nudge()

    # --- The loop ----------------------------------------------------------

    async def _lead(self) -> None:
        """Work for as long as this server holds the lock."""
        while True:
            try:
                async with self._db.lock_connection() as conn:
                    if await conn.scalar(
                        text("SELECT pg_try_advisory_lock(:key)"), {"key": self._lock_key},
                    ):
                        await conn.commit()
                        await self._remove_abandoned()
                        raw = (await conn.get_raw_connection()).driver_connection
                        assert raw is not None
                        await raw.add_listener(ARCHIVE_CHANNEL, self._archive_changed)
                        # Whatever was announced before that is found by looking.
                        self._people.clear()
                        for account in self._accounts.values():
                            account.compare_at = 0.0
                        await self._work(conn)
            except Exception:
                logger.exception("Writing search files stopped; starting again")
            await asyncio.sleep(_POLL_SECONDS)

    async def _work(self, conn: AsyncConnection) -> None:
        polled = 0.0
        while True:
            if time.monotonic() - polled >= _POLL_SECONDS:
                polled = time.monotonic()
                # A lost connection has lost the lock: it raises here.
                await conn.execute(text("SELECT 1"))
                await conn.commit()
                self._reload = True
                await self._poll()
            if await self.turn():
                await asyncio.sleep(0)
                continue
            if await self._merge_step():
                await asyncio.sleep(0)
                continue
            await self._arrivals.wait(max(self._next_due(polled + _POLL_SECONDS), 0.0))

    def _next_due(self, poll_at: float) -> float:
        due = [poll_at]
        for account in self._accounts.values():
            due.append(max(account.compare_at, account.not_before))
            if account.again:
                due.append(max(account.again_at, account.not_before))
        if self._may_merge():
            due.append(self._rest_until)
        return min(due) - time.monotonic()

    async def _poll(self) -> None:
        """What a lost NOTIFY left unsaid."""
        async with self._db.session() as session:
            self._news.update(await rows.accounts_behind(
                session, {a.id: a.position for a in self._accounts.values()},
            ))

    async def turn(self) -> bool:
        """
        A batch of news for everybody who has some, then a batch of old mail
        for one person.

        Returns:
            Whether more can be done right away
        """
        await self._meet_people()
        now = time.monotonic()
        news, self._news = self._news, set()
        for account_id in news:
            if (account := self._accounts.get(account_id)) is not None:
                account.again, account.again_at = len(_AGAIN_SECONDS), now
        more = False
        with_lines = await self._with_lines(now)
        wanted = str(self._settings.get("semantic")["model"])
        for account in list(self._accounts.values()):
            if account.not_before <= now and (
                account.id in with_lines or account.vectors or account.compare_at <= now
                or self._may_switch(account, wanted, now)
            ):
                more = await self._try(account, self._follow) or more
        waiting = {a.user_id for a in self._accounts.values() if a.missing and a.not_before <= now}
        self._turns.extend(waiting - set(self._turns))
        while self._turns:
            user_id = self._turns.popleft()
            if user_id in waiting:
                for account in list(self._accounts.values()):
                    if account.user_id == user_id and account.missing:
                        await self._try(account, self._fill_in)
                return True
        return more

    def _may_switch(self, account: _Account, wanted: str, now: float) -> bool:
        """Whether to see if this person's search can move to the configured
        model, which nothing else in their account may give a reason for."""
        return (
            not account.is_dav and self._models.get(account.user_id, wanted) != wanted
            and self._model_checked.get(account.user_id, 0.0) <= now
        )

    async def _with_lines(self, now: float) -> set[uuid.UUID]:
        """Of the accounts announced to have changed, those with a line to read
        by now. One query for all, before anybody's mail is opened. They stay
        announced for a moment: another line can be on its way."""
        due = [a for a in self._accounts.values() if a.again and a.again_at <= now]
        if not due:
            return set()
        for account in due:
            account.again_at = now + _AGAIN_SECONDS[-account.again]
            account.again -= 1
        async with self._db.session() as session:
            return set(await rows.accounts_behind(session, {a.id: a.position for a in due}))

    async def settle(self, account_ids: Collection[uuid.UUID]) -> None:
        """Bring these accounts up to date and return: for tests, which have
        no loop running."""
        self._directory.mkdir(parents=True, exist_ok=True)
        self._reload = True
        await self._meet_people()
        self._model_checked.clear()
        for account in self._accounts.values():
            account.not_before = 0.0 if account.id in account_ids else float("inf")
            account.compare_at = 0.0
        while await self.turn():
            pass

    async def _meet_people(self) -> None:
        ready = set(unlocked().ready_people())
        for user_id in [u for u in self._files if u not in ready]:
            self._files.pop(user_id)[1].close()
        self._notice_changed_locks(ready)
        for user_id in ready - self._people:
            # Pieces a killed writer left behind are found only by asking.
            self._untidy[user_id] = None
        if not self._reload and ready == self._people:
            return
        self._people, self._reload = ready, False
        async with self._db.session() as session:
            found = await rows.accounts_of(session, ready)
        # Deleted, or somebody else's now.
        gone = {
            a.user_id for a in self._accounts.values()
            if a.id not in found or found[a.id][0] != a.user_id
        }
        self._accounts = {
            account_id: known if (known := self._accounts.get(account_id)) is not None
            and known.user_id == user_id else _Account(account_id, user_id, is_dav)
            for account_id, (user_id, is_dav) in found.items()
        }
        # An account that went is taken out with the next step of its person's
        # others; with the last one goes the file.
        for account in self._accounts.values():
            if account.user_id in gone:
                account.compare_at = 0.0
        for user_id in gone - {a.user_id for a in self._accounts.values()}:
            if (held := self._files.pop(user_id, None)) is not None:
                held[1].close()
            for path in self._directory.glob(f"{user_id}-*.db"):
                remove_file(path)

    def _notice_changed_locks(self, ready: Collection[uuid.UUID]) -> None:
        """Whoever changed all locks has no file under the new key yet, and no
        mail has to change for it to be made."""
        keys = {
            user_id: vault.person.current.key_id for user_id in ready
            if (vault := unlocked().vault_of(user_id)) is not None and vault.person is not None
        }
        for account in self._accounts.values():
            held = self._keys.get(account.user_id)
            if held is not None and keys.get(account.user_id, held) != held:
                account.compare_at = account.not_before = 0.0
        self._keys = keys

    async def _try(
        self, account: _Account, step: Callable[[Scope, apsw.Connection, _Account], Any],
    ) -> bool:
        """Run one step for an account; one that fails keeps nobody else."""
        try:
            async with opened(self._db, account.user_id) as (scope, _):
                return bool(await step(scope, self._file(account.user_id), account))
        except DAMAGED:
            logger.warning("A search file was damaged; it is made again")
            self._start_over(account.user_id)
            account.not_before = time.monotonic() + 1
        except Exception:
            logger.exception(
                "Could not write a search file",
                extra={"user_id": str(account.user_id), "account_id": str(account.id)},
            )
            account.not_before = time.monotonic() + _AFTER_ERROR_SECONDS
        return False

    # --- Files -------------------------------------------------------------

    def _file(self, user_id: uuid.UUID) -> apsw.Connection:
        """The person's file, or a new one in place of one that cannot be used."""
        ring = current_ring()
        path = file_path(self._directory, user_id, ring)
        held = self._files.pop(user_id, None)
        if held is not None and (held[0] != path or damage_mark(path).exists()):
            held[1].close()
            held = None
        if held is None:
            for other in self._directory.glob(f"{user_id}-*.db"):
                # Of keys this person replaced, or found damaged by a reader.
                if other != path or damage_mark(path).exists():
                    remove_file(other)
            if not path.exists():
                self._forget_progress(user_id)
            try:
                held = (path, open_file(path, ring, write=True))
            except (*DAMAGED, OUTDATED):
                logger.info("A search file cannot be used; it is made again")
                remove_file(path)
                self._forget_progress(user_id)
                held = (path, open_file(path, ring, write=True))
        self._files[user_id] = held
        if len(self._files) > _OPEN_FILES:
            self._files.popitem(last=False)[1][1].close()
        return held[1]

    def _start_over(self, user_id: uuid.UUID) -> None:
        if (held := self._files.pop(user_id, None)) is not None:
            held[1].close()
            remove_file(held[0])
        self._forget_progress(user_id)

    def _forget_progress(self, user_id: uuid.UUID) -> None:
        for account in self._accounts.values():
            if account.user_id == user_id:
                account.missing.clear()
                account.vectors.clear()
                account.compare_at = account.not_before = 0.0

    async def _remove_abandoned(self) -> None:
        """Files of people who are gone."""
        async with self._db.session() as session:
            known = {str(user_id) for user_id in await session.scalars(select(User.id))}
        for path in self._directory.glob("*.db"):
            if path.name[:36] not in known:
                remove_file(path)

    def _may_merge(self) -> bool:
        return bool(self._untidy) and not any(a.missing for a in self._accounts.values())

    async def _merge_step(self) -> bool:
        """
        Merge a little of one word index, if the last step was long enough ago.

        Returns:
            Whether anything was done
        """
        started = time.monotonic()
        if started < self._rest_until or not self._may_merge():
            return False
        user_id, _ = self._untidy.popitem(last=False)
        try:
            async with opened(self._db, user_id):
                connection = self._file(user_id)
                if await _write(connection, partial(fill.merge_some, connection)):
                    self._untidy[user_id] = None
        except DAMAGED:
            self._start_over(user_id)
        except Exception:
            logger.exception("Could not merge a word index", extra={"user_id": str(user_id)})
        self._rest_until = time.monotonic() + _REST_AFTER_MERGE * (time.monotonic() - started)
        return True

    # --- Steps of one account ----------------------------------------------

    async def _follow(
        self, scope: Scope, connection: apsw.Connection, account: _Account,
    ) -> bool:
        """What is new: lines of the journal, vectors, and a comparison if one
        is due. Returns whether more lines or vectors wait."""
        progress = progress_of(connection)
        for gone in progress.keys() - scope.account_ids - scope.dav_account_ids:
            # Its rows are gone, or somebody else's.
            while await _write(
                connection, partial(fill.remove_account, connection, gone, _FILL_BATCH),
            ):
                pass
        if not account.is_dav and meta_of(connection, MODEL) is None:
            await self._settle_model(scope, connection, account)
        known = progress.get(account.id)
        async with self._db.session() as session:
            if known is None or await state_of(session, account.id, known.position) != "current":
                # Not indexed yet, or lines are missing: take changes from
                # here on, and compare.
                known = AccountProgress(await position_now(session), False, account.is_dav)
                account.compare_at = 0.0
            lines = await lines_after(session, account.id, known.position, _JOURNAL_BATCH)
        if lines:
            known = known._replace(position=position_of(lines[-1]))
            follow = self._follow_contacts if account.is_dav else self._follow_mail
            await follow(connection, account, lines, known)
        account.position = known.position
        if account.compare_at <= time.monotonic() and len(lines) < _JOURNAL_BATCH:
            compare = self._compare_contacts if account.is_dav else self._compare_mail
            await compare(connection, account, known)
        if account.vectors:
            await self._take_vectors(connection, account)
        if not account.is_dav:
            await self._settle_model(scope, connection, account)
        if len(lines) == _JOURNAL_BATCH:
            self._news.add(account.id)
        return len(lines) == _JOURNAL_BATCH or bool(account.vectors)

    async def _follow_mail(
        self, connection: apsw.Connection, account: _Account, lines: Sequence[JournalLine],
        reached: AccountProgress,
    ) -> None:
        now = time.monotonic()
        named: dict[uuid.UUID, set[str]] = {}
        keys: set[bytes] = set()
        for line in lines:
            if line.type == "message":
                changed = {"envelope"} if line.op == "insert" else set(line.changed or ())
                named.setdefault(uuid.UUID(line.row_id), set()).update(changed)
                if line.msg_key and (line.op != "update" or "expunged_at" in changed):
                    keys.add(line.msg_key)
            elif line.type == "folder" and line.op == "sync_complete":
                account.compare_at = 0.0
            elif line.type == "folder" and (
                line.op == "delete" or "deleted_at" in (line.changed or ())
            ):
                account.compare_at = min(account.compare_at, now + _FOLDER_GONE_SECONDS)
        async with self._db.session() as session:
            here = {row.id: row for row in await rows.placed(session, named)}
            archived = await rows.archived_under(session, account.id, keys) if keys else {}
            indexed = _indexed(connection, named)
            # The text of a message never changes under one id; its envelope can.
            again = {i for i in here if i in indexed and "envelope" in named[i]
                     and "folder_id" not in named[i] and "is_seen" not in named[i]}
            wanted = [i for i in here if i not in indexed or i in again]
            wanted += [i for i, is_shown in archived.items() if is_shown]
            moved = [i for i in here if i in indexed and "folder_id" in named[i]]
            exchanged, junk = (
                await rows.sightings_of(session, account.id, moved) if moved else ([], [])
            )
        gone = [i for i in named if i not in here]
        gone += [i for i, is_shown in archived.items() if not is_shown]

        def write() -> None:
            fill.remove_mail(connection, [*gone, *again])
            fill.update_marks(connection, [(r.id, r.folder_id, r.is_seen) for r in here.values()])
            for msg_key, sightings in exchanged:
                fill.see(connection, account.id, msg_key, sightings)
            fill.unsee(connection, junk)

        await self._index(connection, account, wanted, before=write, reached=reached)

    async def _follow_contacts(
        self, connection: apsw.Connection, account: _Account, lines: Sequence[JournalLine],
        reached: AccountProgress,
    ) -> None:
        named = {uuid.UUID(line.row_id) for line in lines if line.type == "dav_object"}
        if any(line.type == "dav_collection" and line.op != "update" for line in lines):
            account.compare_at = 0.0
        async with self._db.session() as session:
            entries = await rows.contact_entries(session, account.id, named) if named else []

        def write() -> None:
            fill.remove_contacts(connection, named - {entry.id for entry in entries})
            fill.put_contacts(connection, entries)
            store_progress(connection, account.id, reached)

        await _write(connection, write)

    async def _compare_mail(
        self, connection: apsw.Connection, account: _Account, known: AccountProgress,
    ) -> None:
        model = meta_of(connection, MODEL) or ""
        async with self._db.session() as session:
            syncing = await rows.is_first_sync_running(session, account.id)
            there = await rows.all_placed(session, account.id)
            with_vector = await rows.keys_with_vector(session, account.id, model)

        def compare() -> tuple[list[uuid.UUID], list[Any], list[uuid.UUID], list[bytes]]:
            here = {
                row[0]: row[1:] for row in connection.execute(
                    "SELECT m.id, m.folder, m.seen, m.msg_key, m.archived, v.doc IS NOT NULL "
                    "FROM message m LEFT JOIN vector v ON v.doc = m.doc WHERE m.account = ?",
                    (account.id.bytes,),
                )
            }
            missing, moved = [], []
            for row in there:
                found = here.get(row.id.bytes)
                if found is None:
                    missing.append(row.id)
                elif (found[0], bool(found[1])) != (row.folder_id.bytes, row.is_seen):
                    moved.append((row.id, row.folder_id, row.is_seen))
            exist = {row.id.bytes for row in there}
            gone = [uuid.UUID(bytes=i) for i in here if i not in exist]
            bare = {i for i, found in here.items() if not found[4]}
            bare_archived = {found[2] for i, found in here.items() if i in bare and found[3]}
            vectors = [
                key for key, message_id in with_vector
                if (message_id.bytes in bare if message_id else key in bare_archived)
            ]
            return missing, moved, gone, vectors

        missing, moved, gone, vectors = await _on_a_thread(compare)
        for some in batched(gone, _FILL_BATCH):
            await _write(connection, partial(fill.remove_mail, connection, some))
        for changed in batched(moved, _FILL_BATCH):
            await _write(connection, partial(fill.update_marks, connection, changed))
        account.missing, account.vectors = deque(missing), deque(vectors)
        account.compare_at = time.monotonic() + (
            _COMPARE_SYNCING_SECONDS if syncing else _COMPARE_SECONDS
        )
        await _write(connection, lambda: store_progress(
            connection, account.id, known._replace(complete=not missing),
        ))

    async def _compare_contacts(
        self, connection: apsw.Connection, account: _Account, known: AccountProgress,
    ) -> None:
        async with self._db.session() as session:
            there = await rows.all_contacts(session, account.id)
        here = {
            uuid.UUID(bytes=row[0]): row[1] for row in connection.execute(
                "SELECT id, updated FROM contact WHERE account = ?", (account.id.bytes,),
            )
        }
        account.missing = deque(i for i, at in there.items() if here.get(i) != at.timestamp())
        account.compare_at = time.monotonic() + _COMPARE_SECONDS

        def write() -> None:
            fill.remove_contacts(connection, here.keys() - there.keys())
            store_progress(
                connection, account.id, known._replace(complete=not account.missing),
            )

        await _write(connection, write)

    async def _fill_in(
        self, scope: Scope, connection: apsw.Connection, account: _Account,
    ) -> None:
        """The next batch of what a comparison found missing."""
        size = min(_CONTACT_BATCH if account.is_dav else _FILL_BATCH, len(account.missing))
        batch = [account.missing.popleft() for _ in range(size)]
        try:
            reached = progress_of(connection)[account.id]._replace(complete=not account.missing)
            if account.is_dav:
                async with self._db.session() as session:
                    entries = await rows.contact_entries(session, account.id, batch)

                def write() -> None:
                    fill.put_contacts(connection, entries)
                    store_progress(connection, account.id, reached)

                await _write(connection, write)
            else:
                await self._index(connection, account, batch, reached=reached)
                await self._settle_model(scope, connection, account)
        except BaseException:
            account.missing.extendleft(reversed(batch))
            raise

    async def _index(
        self, connection: apsw.Connection, account: _Account, ids: Sequence[uuid.UUID], *,
        before: Callable[[], None] | None = None, reached: AccountProgress,
    ) -> None:
        """Index messages, and move the account's position with the last of
        them. `before` runs first, in the first transaction."""
        model = meta_of(connection, MODEL) or ""
        async with self._db.session() as session:
            batches = await rows.in_batches(session, ids) if ids else [[]]
        for number, batch in enumerate(batches):
            async with self._db.session() as session:
                entries = await rows.mail_entries(session, account.id, batch, model)

            def write(number: int, entries: list[fill.MailEntry]) -> int:
                if number == 0 and before is not None:
                    before()
                added = fill.add_mail(connection, entries)
                if number == len(batches) - 1:
                    store_progress(connection, account.id, reached)
                return added

            if await _write(connection, partial(write, number, entries)):
                self._untidy[account.user_id] = None

    async def _take_vectors(self, connection: apsw.Connection, account: _Account) -> None:
        model = meta_of(connection, MODEL) or ""
        keys = [account.vectors.popleft() for _ in range(min(_FILL_BATCH, len(account.vectors)))]
        async with self._db.session() as session:
            found = await rows.vectors_under(session, account.id, model, keys)
        archived = {
            row[0]: uuid.UUID(bytes=row[1]) for row in connection.execute(
                "SELECT msg_key, id FROM message WHERE account = ? AND archived "
                f"AND msg_key IN ({marks(keys)})", (account.id.bytes, *keys),
            )
        }
        vectors = [
            (owner, vector) for key, message_id, vector in found
            if (owner := message_id or archived.get(key)) is not None
        ]
        await _write(connection, lambda: fill.set_vectors(connection, vectors))

    # --- The embedding model -----------------------------------------------

    async def _settle_model(
        self, scope: Scope, connection: apsw.Connection, account: _Account,
    ) -> None:
        """Which model's vectors the file holds: the configured one as soon as
        all this person's mail has been tried with it, until then the one
        before, so that a search never compares two models or half a mailbox."""
        settings = self._settings.get("semantic")
        wanted, before = str(settings["model"]), resolve_active_embedding_model(settings)
        model = meta_of(connection, MODEL)
        if model is not None:
            self._models[scope.require_user()] = model
        if model is not None and meta_of(connection, VECTORS_PENDING) is not None:
            await self._finish_switch(scope, connection)
        if model == wanted:
            return
        now = time.monotonic()
        if model is not None and now < self._model_checked.get(scope.require_user(), 0.0):
            return
        self._model_checked[scope.require_user()] = now + _MODEL_CHECK_SECONDS
        if wanted != before or model is not None:
            readiness = await self._embeddings.cutover_readiness(
                target_model=wanted, active_model=model or before,
                account_ids=scope.account_ids,
            )
            if not readiness.ready:
                if model is not None:
                    return
                wanted = before

        def switch() -> None:
            fill.clear_vectors(connection)
            connection.executemany(
                "INSERT OR REPLACE INTO meta VALUES (?, ?)",
                [(MODEL, wanted), (VECTORS_PENDING, 1)],
            )

        await _write(connection, switch)
        self._models[scope.require_user()] = wanted
        for other in self._accounts.values():
            if other.user_id == account.user_id and not other.is_dav:
                other.compare_at = 0.0

    async def _finish_switch(self, scope: Scope, connection: apsw.Connection) -> None:
        """Say so once every vector of the model switched to is there."""
        theirs = [
            a for a in self._accounts.values() if a.user_id == scope.user_id and not a.is_dav
        ]
        if any(a.compare_at <= time.monotonic() or a.missing or a.vectors for a in theirs):
            return
        await _write(connection, lambda: connection.execute(
            "DELETE FROM meta WHERE name = ?", (VECTORS_PENDING,),
        ))
        settings = self._settings.get("semantic")
        if self._prune and meta_of(connection, MODEL) == str(settings["model"]):
            await self._embeddings.prune_models_other_than(
                {str(settings["model"])}, scope.account_ids,
            )


async def _write[T](connection: apsw.Connection, change: Callable[[], T]) -> T:
    """Run a change in one transaction, on a thread: this process also has
    vectors to fetch and other people's keys to keep in step."""

    def run() -> T:
        connection.execute("BEGIN IMMEDIATE")
        try:
            result = change()
            connection.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(apsw.Error):
                connection.execute("ROLLBACK")
            raise
        return result

    return await _on_a_thread(run)


async def _on_a_thread[T](work: Callable[[], T]) -> T:
    """Run something that uses a file on a thread. A thread cannot be
    cancelled: whoever is, waits for it, so that the file is free afterwards
    to be closed or written to."""
    running = asyncio.create_task(asyncio.to_thread(work))
    try:
        return await asyncio.shield(running)
    except asyncio.CancelledError:
        await asyncio.wait({running}, timeout=_BATCH_ENDS_SECONDS)
        raise


def _indexed(connection: apsw.Connection, ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
    wanted = [message_id.bytes for message_id in ids]
    return {
        uuid.UUID(bytes=row[0]) for row in connection.execute(
            f"SELECT id FROM message WHERE id IN ({marks(wanted)})", wanted,
        )
    }
