"""One person's search file: where it is, how it opens, what is in it."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import apsw

from mail_verdict.postimap.journal import BEGINNING, Position
from mail_verdict.seal.keys import KeyRing

_CACHE_KIB = 2048
_WRITER_CACHE_KIB = 16384
_BUSY_TIMEOUT_MS = 5000

# `account`: how far each account is indexed. The journal position and the
# place where filling in old mail goes on move in the same transaction as the
# index, so new mail, a file left behind and a lost one are one code path, and
# a writer that was killed goes on where it stopped.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS account (
    id TEXT PRIMARY KEY, xid INTEGER NOT NULL, seq INTEGER NOT NULL, tag INTEGER,
    before_at TEXT, before_id TEXT, complete INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS message (
    doc INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, account TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(
    subject, sender, content='', contentless_delete=1, prefix='3 5',
    tokenize='unicode61 remove_diacritics 2'
);
"""


@dataclass(frozen=True)
class AccountProgress:
    """How far one account is indexed."""

    position: Position
    # The oldest message indexed while filling in, newest first; None before
    # the first one.
    before: tuple[datetime, uuid.UUID] | None
    complete: bool


def file_path(directory: Path, user_id: uuid.UUID, ring: KeyRing) -> Path:
    """The person's file. It is named after the key it opens with, so a person
    who changed all locks gets a new one, and the old one is left behind."""
    return directory / f"{user_id}-{ring.person_keys().current.key_id.hex()}.db"


def open_file(path: Path, ring: KeyRing, *, write: bool) -> apsw.Connection:
    """
    Open a person's file.

    Args:
        path: `file_path` of the same person and ring
        ring: The person's keys
        write: Create it and its tables where missing. Only the writer does

    Raises:
        apsw.CantOpenError: There is no file yet
        apsw.NotADBError: It is damaged, or of another key
    """
    flags = apsw.SQLITE_OPEN_READONLY
    if write:
        flags = apsw.SQLITE_OPEN_READWRITE | apsw.SQLITE_OPEN_CREATE
    connection = apsw.Connection(str(path), flags=flags)
    connection.set_busy_timeout(_BUSY_TIMEOUT_MS)
    connection.execute("PRAGMA cipher='chacha20'")
    connection.execute(f"PRAGMA key='raw:{ring.search_file_key().hex()}'")
    connection.execute("PRAGMA temp_store=MEMORY")
    connection.execute(f"PRAGMA cache_size=-{_WRITER_CACHE_KIB if write else _CACHE_KIB}")
    if write:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute(_SCHEMA)
    else:
        connection.execute("SELECT count(*) FROM account").fetchall()
    return connection


def progress_of(connection: apsw.Connection, account_id: uuid.UUID) -> AccountProgress | None:
    """How far an account is indexed; None if nothing of it is."""
    row = connection.execute(
        "SELECT xid, seq, tag, before_at, before_id, complete FROM account WHERE id = ?",
        (str(account_id),),
    ).fetchone()
    if row is None:
        return None
    before = (datetime.fromisoformat(row[3]), uuid.UUID(row[4])) if row[3] else None
    return AccountProgress(Position(*row[:3]), before, bool(row[5]))


def store_progress(
    connection: apsw.Connection, account_id: uuid.UUID, progress: AccountProgress,
) -> None:
    """Move an account's positions, in the transaction that indexed."""
    at, message_id = progress.before or (None, None)
    connection.execute(
        "INSERT OR REPLACE INTO account VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            str(account_id), *progress.position, at.isoformat() if at else None,
            str(message_id) if message_id else None, progress.complete,
        ),
    )


__all__ = [
    "BEGINNING", "AccountProgress", "file_path", "open_file", "progress_of", "store_progress",
]
