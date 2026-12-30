"""One person's search file: where it is, how it opens, what is in it."""

from __future__ import annotations

import uuid
from collections.abc import Sequence, Sized
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

import apsw

from mail_verdict.postimap.journal import Position
from mail_verdict.seal.keys import KeyRing

# A file of another version is filled again from the rows.
_VERSION = 3

_CACHE_KIB = 2048
_WRITER_CACHE_KIB = 16384
_BUSY_TIMEOUT_MS = 5000

# What a file says that has to be made again: damaged, of another key, or of
# another version.
DAMAGED = (apsw.NotADBError, apsw.CorruptError)
OUTDATED = apsw.SchemaChangeError

# - `account`: how far each mail or DAV account is indexed. The position moves
#   in the transaction that indexed, so a writer that was killed goes on where
#   it stopped. `complete`: everything the rows held at that position is here.
# - `message.doc` sorts by date (`doc_base`); the word index, `vector` and the
#   sign bits are keyed by it.
# - `words`: contentless, so the text itself is not kept again. FTS5 merges its
#   pieces only when asked (`fill.merge_some`); left to itself, one new mail
#   can wait seconds for a merge.
# - `vocabulary`: the distinct words of subjects and senders, which a word
#   that finds nothing is compared with.
# - `spelling`: every distinct word that is long enough to have a typed one
#   inside, a newline before and after each, dealt to a fixed number of rows by
#   checksum. The word index only finds how a word begins; this is read through
#   for what is further in. A word stays when its last message goes.
# - `vector`: int8, one row each; `signs`: their sign bits in chunks, which one
#   pass reads to pick candidates; `signs_tail`: those not in a full chunk yet.
# - `sighting`: that a message names a person mail was exchanged with. Keyed by
#   the message's durable key, so a message that moves is seen once.
_SCHEMA = f"""
CREATE TABLE meta (name TEXT PRIMARY KEY, value) WITHOUT ROWID;
CREATE TABLE account (
    id BLOB PRIMARY KEY, xid INTEGER NOT NULL, seq INTEGER NOT NULL, tag INTEGER,
    complete INTEGER NOT NULL, is_dav INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE message (
    doc INTEGER PRIMARY KEY, id BLOB NOT NULL UNIQUE, account BLOB NOT NULL,
    folder BLOB NOT NULL, msg_key BLOB NOT NULL, received REAL, seen INTEGER NOT NULL,
    archived INTEGER NOT NULL
);
CREATE INDEX message_by_key ON message (account, msg_key);
CREATE INDEX message_archived ON message (archived) WHERE archived;
CREATE VIRTUAL TABLE words USING fts5(
    subject, sender, recipients, body, content='', contentless_delete=1, prefix='3 5',
    tokenize='unicode61 remove_diacritics 2'
);
INSERT INTO words (words, rank) VALUES
    ('automerge', 0), ('crisismerge', 1999), ('usermerge', 4), ('hashsize', 33554432);
CREATE TABLE vocabulary (id INTEGER PRIMARY KEY, word TEXT NOT NULL UNIQUE);
CREATE TABLE spelling (part INTEGER PRIMARY KEY, words TEXT NOT NULL);
CREATE TABLE vector (doc INTEGER PRIMARY KEY, chunk INTEGER, value BLOB NOT NULL);
CREATE TABLE signs (chunk INTEGER PRIMARY KEY, docs BLOB NOT NULL, bits BLOB NOT NULL);
CREATE TABLE signs_tail (doc INTEGER PRIMARY KEY, bits BLOB NOT NULL);
CREATE TABLE correspondent (
    n INTEGER PRIMARY KEY, account BLOB NOT NULL, address TEXT NOT NULL, name TEXT, named_at REAL,
    UNIQUE (account, address)
);
CREATE TABLE sighting (
    correspondent INTEGER NOT NULL, sent INTEGER NOT NULL, msg_key BLOB NOT NULL, at REAL,
    PRIMARY KEY (correspondent, sent, msg_key)
) WITHOUT ROWID;
CREATE INDEX sighting_by_key ON sighting (msg_key);
CREATE TABLE contact (
    id BLOB PRIMARY KEY, account BLOB NOT NULL, book BLOB NOT NULL, name TEXT NOT NULL,
    sort TEXT NOT NULL, emails TEXT NOT NULL, is_group INTEGER NOT NULL, members INTEGER NOT NULL,
    categories TEXT NOT NULL, photo TEXT, updated REAL NOT NULL, organization TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE contact_email (
    email TEXT NOT NULL, contact BLOB NOT NULL, PRIMARY KEY (email, contact)
) WITHOUT ROWID;
CREATE INDEX contact_email_by_contact ON contact_email (contact);
PRAGMA user_version = {_VERSION};
"""

# From how many letters on what was typed is also looked for inside longer words.
# Three stand in the middle of most German mail.
SHORTEST_INSIDE = 4
# The end of a word says more when something follows it, as in an address.
SHORTEST_END = 3

# A second of `doc` numbers. More would make every entry of the word index
# larger; a second with more messages runs into the next one.
DOCS_PER_SECOND = 64
# Mail without a date comes after all that has one.
_NO_DATE = -(1 << 62)


class AccountProgress(NamedTuple):
    """How far one account is indexed."""

    position: Position
    complete: bool
    is_dav: bool = False


def doc_base(received_at: datetime | None) -> int:
    """The first `doc` number of the second a message arrived in."""
    if received_at is None:
        return _NO_DATE
    return int(received_at.timestamp() // 1) * DOCS_PER_SECOND


def file_path(directory: Path, user_id: uuid.UUID, ring: KeyRing) -> Path:
    """The person's file. It is named after the key it opens with, so a person
    who changed all locks gets a new one, and the old one is left behind."""
    return directory / f"{user_id}-{ring.person_keys().current.key_id.hex()}.db"


def damage_mark(path: Path) -> Path:
    """Whoever only reads leaves this beside a file found damaged; the writer
    then makes it again."""
    return path.with_name(f"{path.name}-damaged")


def remove_file(path: Path) -> None:
    """Delete a search file with everything beside it."""
    for suffix in ("", "-wal", "-shm", "-journal", "-damaged"):
        path.with_name(f"{path.name}{suffix}").unlink(missing_ok=True)


def open_file(path: Path, ring: KeyRing, *, write: bool) -> apsw.Connection:
    """
    Open a person's file.

    Args:
        path: `file_path` of the same person and ring
        ring: The person's keys
        write: Create it and its tables where missing. Only the writer does

    Raises:
        apsw.CantOpenError: There is no file yet
        apsw.Error: One of `DAMAGED`, or `OUTDATED`
    """
    flags = apsw.SQLITE_OPEN_READONLY
    if write:
        flags = apsw.SQLITE_OPEN_READWRITE | apsw.SQLITE_OPEN_CREATE
        path.touch(mode=0o600)
    connection = apsw.Connection(str(path), flags=flags)
    try:
        connection.set_busy_timeout(_BUSY_TIMEOUT_MS)
        connection.execute("PRAGMA cipher='chacha20'")
        connection.execute(f"PRAGMA key='raw:{ring.search_file_key().hex()}'")
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.execute(f"PRAGMA cache_size=-{_WRITER_CACHE_KIB if write else _CACHE_KIB}")
        if write:
            connection.execute("PRAGMA journal_mode=WAL").fetchall()
            connection.execute("PRAGMA synchronous=NORMAL")
        (version,) = query(connection, "PRAGMA user_version").fetchone()
        if write and version == 0:
            with connection:
                connection.execute(_SCHEMA)
        elif version != _VERSION:
            raise OUTDATED("a search file of another version")
    except BaseException:
        connection.close()
        raise
    return connection


def progress_of(connection: apsw.Connection) -> dict[uuid.UUID, AccountProgress]:
    """How far each account is indexed. One that is absent is not at all."""
    return {
        uuid.UUID(bytes=row[0]): AccountProgress(
            Position(*row[1:4]), bool(row[4]), bool(row[5]),
        )
        for row in connection.execute("SELECT id, xid, seq, tag, complete, is_dav FROM account")
    }


def store_progress(
    connection: apsw.Connection, account_id: uuid.UUID, progress: AccountProgress,
) -> None:
    """Move an account's position, in the transaction that indexed."""
    connection.execute(
        "INSERT OR REPLACE INTO account VALUES (?, ?, ?, ?, ?, ?)",
        (account_id.bytes, *progress.position, progress.complete, progress.is_dav),
    )


def meta_of(connection: apsw.Connection, name: str) -> str | None:
    """A single value kept with the file."""
    row = connection.execute("SELECT value FROM meta WHERE name = ?", (name,)).fetchone()
    return None if row is None else row[0]


def query(
    connection: apsw.Connection, statement: str, values: Sequence[Any] = (),
) -> Any:
    """Run a statement whose rows the caller knows the types of."""
    return connection.execute(statement, values)


def marks(values: Sized) -> str:
    """The placeholders of an IN list."""
    return ",".join("?" * len(values))


# The embedding model the file's vectors are of. A person's search answers from
# this one until all their mail has a vector of a newly configured one.
MODEL = "model"
# Set while the vectors of a model just switched to are still being read.
VECTORS_PENDING = "vectors_pending"
