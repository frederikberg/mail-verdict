"""
The writer of the search files: whatever happens to it, a file ends up holding
what the rows hold, an answer from a file that lags says so, and nothing it
writes can be read without the person's keys.
"""

from __future__ import annotations

import asyncio
import random
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import apsw
import pytest
from sqlalchemy import text

from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    AccountPrefs,
    DavAccount,
    DavCollection,
    DavObject,
    Folder,
    GlacierMessage,
    Message,
    MessageEmbedding,
)
from mail_verdict.embeddings.vectors import pack
from mail_verdict.seal.codec import SealKey
from mail_verdict.seal.keys import KeySet, Vault, unlocked, unsealed
from mail_verdict.search import contacts, writer
from mail_verdict.search.client import MailFilter
from mail_verdict.search.file import file_path, open_file
from mail_verdict.search.mail import MailPage, search_mail
from tests.helpers import writer_process
from tests.helpers.auth import user_scope
from tests.helpers.mail_rows import insert_row, msg_key_named, set_owner
from tests.helpers.sealed_pg import TEST_KEYS
from tests.helpers.search_files import TEST_LOCK_KEY, SearchFiles, searched
from tests.pg.test_message_embeddings import _unique_model

pytestmark = pytest.mark.asyncio

_START = datetime(2026, 1, 1, tzinfo=UTC)


class _Person:
    """Somebody of their own, with one account, so that a test's file holds
    this test's mail alone."""

    def __init__(self, db: DatabaseConnection) -> None:
        self.db, self.user_id, self.account_id = db, uuid.uuid4(), uuid.uuid4()
        self.inbox, self.archive = uuid.uuid4(), uuid.uuid4()
        self.uid = 0

    async def make(self) -> _Person:
        async with self.db.session() as session:
            await session.execute(
                text("INSERT INTO users (id, display_name, content_version) VALUES (:id, 'P', 1)"),
                {"id": self.user_id},
            )
            await insert_row(session, Account, id=self.account_id, name="Mail", is_active=True)
            await set_owner(session, self.account_id, self.user_id)
            for folder_id, name in ((self.inbox, "INBOX"), (self.archive, "Archive")):
                await insert_row(
                    session, Folder, id=folder_id, account_id=self.account_id, imap_name=name,
                    initial_sync_done=True, backfill_total=0,
                )
        TEST_KEYS.vault_of(self.user_id)
        return self

    @property
    def scope(self) -> Scope:
        return user_scope(self.user_id, [self.account_id])

    async def mail(self, subject: str, **values: Any) -> uuid.UUID:
        self.uid += 1
        message_id = uuid.uuid4()
        async with self.db.session() as session:
            await insert_row(session, Message, **{
                "id": message_id, "account_id": self.account_id, "folder_id": self.inbox,
                "imap_uid": self.uid, "thread_id": uuid.uuid4(), "subject": subject,
                "message_id": f"<{message_id}@x>", "from_addr": "a@example.com",
                "received_at": _START + timedelta(minutes=self.uid), **values,
            })
        return message_id

    async def run(self, statement: str, **values: Any) -> None:
        async with self.db.session() as session:
            await session.execute(text(statement), {"account": self.account_id, **values})

    async def search(self, query: str, **narrowed: Any) -> MailPage:
        with unsealed(TEST_KEYS.ring_of_everything(self.user_id)):
            return await search_mail(
                self.db, self.scope, query, MailFilter(**narrowed), limit=200,
            )

    async def found(self, query: str, **narrowed: Any) -> set[uuid.UUID]:
        page = await self.search(query, **narrowed)
        assert not page.catching_up
        return {hit.message.id for hit in page.hits}

    def file(self, directory: Path) -> Path:
        return file_path(directory, self.user_id, TEST_KEYS.ring_of_everything(self.user_id))


async def _until(condition: Callable[[], Awaitable[bool]], seconds: float = 60) -> None:
    ends = time.monotonic() + seconds
    while not await condition():
        assert time.monotonic() < ends, "did not happen in time"
        await asyncio.sleep(0.05)


async def test_killed_at_random_moments_a_file_ends_equal_to_the_rows(
    migrated_db: DatabaseConnection, search_files: SearchFiles, tmp_path: Path, tables_url: str,
) -> None:
    """SIGKILL while old mail is filled in, while changes come and while
    vectors arrive, again and again. At the end each message is there once, where
    its row says, under the words its row holds."""
    search_files.follows = False
    rng = random.Random(1)
    person = await _Person(migrated_db).make()
    model = _unique_model()
    words: dict[uuid.UUID, str] = {}

    async def add(count: int) -> None:
        async with migrated_db.session() as session:
            for _ in range(count):
                person.uid += 1
                message_id, word = uuid.uuid4(), f"w{uuid.uuid4().hex}"
                words[message_id] = word
                await insert_row(
                    session, Message, id=message_id, account_id=person.account_id,
                    folder_id=person.inbox, imap_uid=person.uid, thread_id=uuid.uuid4(),
                    message_id=f"<{message_id}@x>", subject=f"Common {word}",
                    from_addr=f"p{person.uid % 40}@example.com", body_text=f"text {word}",
                    received_at=_START + timedelta(seconds=rng.randrange(400)),
                )
                await insert_row(
                    session, MessageEmbedding, user_id=person.user_id,
                    account_id=person.account_id, msg_key=str(message_id), message_id=message_id,
                    model=model, status="done", dimensions=64,
                    embedding=pack([rng.gauss(0, 1) for _ in range(64)]),
                )

    await add(500)
    vault = TEST_KEYS.vault_of(person.user_id)
    assert vault is not None and vault.person is not None
    task = writer_process.Task(
        tables_url, tmp_path, TEST_LOCK_KEY + 1, person.user_id,
        Vault(vault.person, dict(vault.accounts), vault.search_file_key), model,
    )
    path = person.file(tmp_path)
    ring = TEST_KEYS.ring_of_everything(person.user_id)
    finished: list[bool] = []
    for _ in range(4):
        process = writer_process.start(task)
        try:
            await add(rng.randrange(1, 30))
            some = rng.sample(sorted(words), 20)
            await person.run(
                "UPDATE messages SET folder_id = :to, is_seen = NOT is_seen "
                "WHERE id = ANY(:ids)", to=person.archive, ids=some[:10],
            )
            await person.run(
                "UPDATE messages SET expunged_at = now() WHERE id = ANY(:ids)", ids=some[10:],
            )
            # From the moment it writes, anywhere in what it does then.
            log = path.with_name(f"{path.name}-wal")
            before = _changed(log)
            await _until(lambda: _is(lambda: _changed(log) != before))  # noqa: B023
            await asyncio.sleep(rng.random() * 0.5)
            finished.append(await _is(lambda: _complete(path, ring, None)))
        finally:
            process.kill()
            process.wait()

    assert not all(finished), "every kill came after the work was done"
    async with migrated_db.session() as session:
        rows = {
            row.id.bytes: (row.folder_id.bytes, int(row.is_seen))
            for row in await session.execute(
                text(
                    "SELECT id, folder_id, is_seen FROM messages "
                    "WHERE account_id = :a AND expunged_at IS NULL"
                ), {"a": person.account_id},
            )
        }

    def here() -> dict[bytes, tuple[bytes, int]]:
        connection = open_file(path, ring, write=False)
        try:
            return {
                row[0]: (row[1], row[2])
                for row in connection.execute("SELECT id, folder, seen FROM message")
            }
        finally:
            connection.close()

    process = writer_process.start(task)
    try:
        await _until(lambda: _is(lambda: here() == rows and _complete(path, ring, len(rows))))
    finally:
        process.kill()
        process.wait()

    connection = open_file(path, ring, write=False)
    by_word = {
        message_id: connection.execute(
            "SELECT m.id FROM words JOIN message m ON m.doc = words.rowid WHERE words MATCH ?",
            (f"subject : {words[uuid.UUID(bytes=message_id)]}",),
        ).fetchall()
        for message_id in rows
    }
    assert all(found == [(message_id,)] for message_id, found in by_word.items())
    everything = connection.execute(
        "SELECT count(*) FROM words WHERE words MATCH 'common'",
    ).fetchall()
    assert everything == [(len(rows),)]
    connection.close()


def _changed(path: Path) -> tuple[int, int] | None:
    return (path.stat().st_size, path.stat().st_mtime_ns) if path.exists() else None


async def _is(condition: Callable[[], bool]) -> bool:
    return await asyncio.to_thread(condition)


def _complete(path: Path, ring: Any, count: int | None) -> bool:
    """Whether everything is said to be there; with `count`, that many vectors too."""
    try:
        connection = open_file(path, ring, write=False)
    except apsw.Error:
        return False
    try:
        return bool(
            connection.execute("SELECT min(complete) FROM account").fetchall() == [(1,)]
            and count in (
                None, connection.execute("SELECT count(*) FROM vector").fetchall()[0][0],
            )
        )
    finally:
        connection.close()


async def test_the_running_writer_finds_what_changes(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    """With nobody asking it to: a message, its removal, one archived by this
    server, and a vector the embedding job hands over."""
    search_files.follows = False
    person = await _Person(migrated_db).make()
    model = _unique_model()
    search_files.settings.semantic |= {"model": model, "active_model": None}
    await search_files.writer.start()
    try:
        first = await person.mail("Quokka one")
        await _until(lambda: _finds(person, "quokka", {first}))

        archive_folder = uuid.uuid4()
        archived = uuid.uuid4()
        async with migrated_db.session() as session:
            await insert_row(
                session, AccountPrefs, user_id=person.user_id, account_id=person.account_id,
                glacier_enabled=True, glacier_folder_id=archive_folder,
            )
            await insert_row(
                session, GlacierMessage, id=archived, user_id=person.user_id,
                account_id=person.account_id, folder_id=archive_folder, thread_id=uuid.uuid4(),
                msg_key="cold", subject="Quokka cold", state="glaciered",
                visible_at=datetime.now(UTC), received_at=_START,
            )
        await _until(lambda: _finds(person, "quokka", {first, archived}))
        await person.run("UPDATE glacier_messages SET visible_at = NULL WHERE id = :id",
                         id=archived)
        await person.run("UPDATE messages SET expunged_at = now() WHERE id = :id", id=first)
        await _until(lambda: _finds(person, "quokka", set()))

        second = await person.mail("Numbat")
        await _until(lambda: _finds(person, "numbat", {second}))
        async with migrated_db.session() as session:
            await insert_row(
                session, MessageEmbedding, user_id=person.user_id, account_id=person.account_id,
                msg_key=str(second), message_id=second, model=model, status="done",
                embedding=pack([1.0] * 64),
            )
        search_files.writer.vector_written(
            person.account_id, msg_key_named(person.account_id, str(second)),
        )
        ring = TEST_KEYS.ring_of_everything(person.user_id)
        path = person.file(search_files.directory)
        await _until(lambda: _is(lambda: _complete(path, ring, 1)))
    finally:
        await search_files.writer.stop()


async def test_whoever_is_cancelled_waits_for_the_batch_being_written(
    migrated_db: DatabaseConnection, search_files: SearchFiles, monkeypatch: pytest.MonkeyPatch,
) -> None:
    person = await _Person(migrated_db).make()
    await person.mail("Quokka")
    add_mail, writing, go = writer.fill.add_mail, threading.Event(), threading.Event()

    def held(*arguments: Any) -> int:
        writing.set()
        go.wait(20)
        return add_mail(*arguments)

    monkeypatch.setattr(writer.fill, "add_mail", held)
    settling = asyncio.create_task(search_files.writer.settle([person.account_id]))
    try:
        assert await asyncio.to_thread(writing.wait, 20)
        settling.cancel()
        await asyncio.wait({settling}, timeout=0.3)
        assert not settling.done(), "the file is still in use"
    finally:
        go.set()
    with pytest.raises(asyncio.CancelledError):
        await settling
    # It closes the files, which fails for one another thread is using.
    await search_files.writer.stop()


async def _finds(person: _Person, query: str, wanted: set[uuid.UUID]) -> bool:
    return {hit.message.id for hit in (await person.search(query)).hits} == wanted


async def test_an_answer_says_when_mail_can_be_missing(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    person = await _Person(migrated_db).make()
    search_files.follows = False
    old = await person.mail("Wombat old")

    async def says() -> tuple[int, bool]:
        with unsealed(TEST_KEYS.ring_of_everything(person.user_id)):
            page = await searched(
                q="wombat", account_id=None, folder_ids=None, fields=None, before=None, limit=50,
                scope=person.scope,
            )
        return len(page.results), page.catching_up

    assert await says() == (0, True), "there is no file yet"
    await search_files.writer.settle([person.account_id])
    assert await says() == (1, False)

    # A change on its way is nothing to mention; one that nobody picks up is.
    new = await person.mail("Wombat new")
    assert await says() == (1, False)
    await person.run(
        "UPDATE journal SET at = now() - interval '1 minute' WHERE account_id = :account",
    )
    assert await says() == (1, True)
    await search_files.writer.settle([person.account_id])
    assert await says() == (2, False)

    # A first sync names nothing it brings.
    await person.run(
        "UPDATE folders SET initial_sync_done = false WHERE account_id = :account "
        "AND id = :inbox", inbox=person.inbox,
    )
    assert await says() == (2, True)
    await person.run("UPDATE folders SET initial_sync_done = true WHERE account_id = :account")
    await search_files.writer.settle([person.account_id])

    # A place in another database's journal, as after a restore.
    ring = TEST_KEYS.ring_of_everything(person.user_id)
    path = person.file(search_files.directory)
    await search_files.writer.stop()
    connection = open_file(path, ring, write=True)
    connection.execute("UPDATE account SET seq = seq + 1000000, xid = xid + 1000000, tag = 1")
    connection.close()
    assert await says() == (2, True)
    await search_files.writer.settle([person.account_id])
    assert await says() == (2, False)
    assert await person.found("wombat") == {old, new}


async def test_a_file_being_filled_has_the_newest_mail_first_and_says_so(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    person = await _Person(migrated_db).make()
    search_files.follows = False
    async with migrated_db.session() as session:
        for number in range(900):
            await insert_row(
                session, Message, id=uuid.uuid4(), account_id=person.account_id,
                folder_id=person.inbox, imap_uid=number, thread_id=uuid.uuid4(),
                message_id=f"<{uuid.uuid4()}@x>", subject=f"Bilby n{number}",
                received_at=_START + timedelta(minutes=number),
            )
    await search_files.writer.settle([])
    for account in search_files.writer._accounts.values():
        if account.id == person.account_id:
            account.not_before = 0.0
    await search_files.writer.turn()

    page = await person.search("bilby")
    assert page.catching_up and page.total == 400
    assert page.hits[0].message.subject == "Bilby n899"
    assert not (await person.search("n3")).hits

    while await search_files.writer.turn():
        pass
    assert len(await person.found("n3")) == 111  # n3, n3x, n3xx
    assert (await person.search("bilby")).total == 900


async def test_a_damaged_file_is_made_again(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    person = await _Person(migrated_db).make()
    kept = await person.mail("Kookaburra")
    await search_files.writer.settle([person.account_id])
    search_files.follows = False
    await search_files.writer.stop()
    path = person.file(search_files.directory)
    size = path.stat().st_size
    with path.open("r+b") as file:
        file.write(b"\x5a" * size)

    page = await person.search("kookaburra")
    assert (page.hits, page.catching_up) == ([], True)
    await search_files.writer.settle([person.account_id])
    assert await person.found("kookaburra") == {kept}


async def test_nothing_on_disk_can_be_read_and_locking_lets_go_of_it(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    person = await _Person(migrated_db).make()
    word = "plaintextplatypus"
    await person.mail(
        f"Subject {word}", body_text=f"{word} " * 400, from_addr=f"{word}@example.com",
    )
    assert len(await person.found(word)) == 1
    files = [p for p in search_files.directory.iterdir() if p.is_file()]
    assert any(str(person.user_id) in p.name for p in files)
    for path in files:
        content = path.read_bytes()
        assert word.encode() not in content.lower() and b"SQLite format 3" not in content
        assert path.stat().st_mode & 0o077 == 0, path.name

    held = search_files._lookup._files
    assert person.user_id in held
    TEST_KEYS.lock(person.user_id)
    try:
        assert person.user_id not in held
        await search_files.writer.turn()
        assert person.user_id not in search_files.writer._files
    finally:
        TEST_KEYS.unlock(person.user_id)


async def test_changing_all_locks_makes_a_new_file_and_removes_the_old_one(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    person = await _Person(migrated_db).make()
    message = await person.mail("Echidna")
    assert await person.found("echidna") == {message}
    before = person.file(search_files.directory)
    vault = unlocked().vault_of(person.user_id)
    assert vault is not None and vault.person is not None
    old = vault.person
    vault.take_over(Vault(
        KeySet(SealKey.generate(), (old.current,)), vault.accounts, b"\x07" * 32,
    ))
    TEST_KEYS._persons[person.user_id] = (vault.person, b"\x07" * 32)

    assert await person.found("echidna") == {message}
    after = person.file(search_files.directory)
    assert after != before and after.exists() and not before.exists()


async def test_after_changing_all_locks_search_goes_on_without_any_news(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    """The running writer makes the file of the new keys by itself: no mail
    changes, and nobody waits for a poll or the hourly comparison."""
    search_files.follows = False
    person = await _Person(migrated_db).make()
    message = await person.mail("Echidna")
    await search_files.writer.start()
    try:
        await _until(lambda: _finds(person, "echidna", {message}))
        before = person.file(search_files.directory)
        # Past the moments in which a mail's own news is still looked for.
        await asyncio.sleep(sum(writer._AGAIN_SECONDS) + 0.5)
        vault = unlocked().vault_of(person.user_id)
        assert vault is not None and vault.person is not None
        changed = Vault(
            KeySet(SealKey.generate(), (vault.person.current,)), vault.accounts, b"\x07" * 32,
        )
        assert changed.person is not None
        TEST_KEYS._persons[person.user_id] = (changed.person, b"\x07" * 32)
        unlocked().hold(person.user_id, changed)

        await _until(lambda: _finds(person, "echidna", {message}), seconds=2)
        await _until(lambda: _is(lambda: not before.exists()))
    finally:
        await search_files.writer.stop()


async def test_an_account_given_away_leaves_the_file(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    """The file goes with the last account, and the new owner's has the mail."""
    person, other = await _Person(migrated_db).make(), await _Person(migrated_db).make()
    message = await person.mail("Bandicoot")
    assert await person.found("bandicoot") == {message}
    path = person.file(search_files.directory)
    assert path.exists()
    async with migrated_db.session() as session:
        await set_owner(session, person.account_id, other.user_id)
    other.account_id, mine = person.account_id, other.account_id
    assert await other.found("bandicoot") == {message}
    assert not path.exists()
    # Handed back: only what is still theirs stays in the other's file.
    async with migrated_db.session() as session:
        await set_owner(session, person.account_id, person.user_id)
    other.account_id = mine
    assert await person.found("bandicoot") == {message}
    await other.search("anything")
    connection = open_file(
        other.file(search_files.directory), TEST_KEYS.ring_of_everything(other.user_id),
        write=False,
    )
    assert connection.execute("SELECT count(*) FROM message").fetchall() == [(0,)]
    connection.close()


async def test_a_contact_just_saved_waits_for_the_writer(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    person = await _Person(migrated_db).make()
    dav, book = uuid.uuid4(), uuid.uuid4()
    async with migrated_db.session() as session:
        await insert_row(session, DavAccount, id=dav, key_holder_id=person.user_id, name="Dav")
        await insert_row(
            session, DavCollection, id=book, account_id=dav, kind="addressbook",
            slug="b", display_name="B", initial_sync_done=True,
        )
    scope = user_scope(person.user_id, [], [dav])
    await search_files.writer.settle([dav])
    search_files.follows = False

    async def save() -> None:
        async with migrated_db.session() as session:
            await insert_row(
                session, DavObject, id=uuid.uuid4(), account_id=dav, collection_id=book,
                kind="addressbook",
                data="BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Ada\r\nCATEGORIES:C\r\nEND:VCARD\r\n",
            )

    async def late() -> None:
        await asyncio.sleep(0.3)
        await search_files.writer.settle([dav])

    await save()
    with unsealed(TEST_KEYS.ring_of_everything(person.user_id)):
        groups, _ = await asyncio.gather(
            contacts.contact_groups(migrated_db, scope, [book]), late(),
        )
        assert (groups.categories, groups.catching_up) == ({"C": 1}, False)
        await save()
        started = time.monotonic()
        groups = await contacts.contact_groups(migrated_db, scope, [book])
        # Nobody writes: it waits about a second and answers with what is there.
        assert groups.categories == {"C": 1} and time.monotonic() - started < 5
