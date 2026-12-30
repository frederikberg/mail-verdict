"""
Every change to a person's search file.

Each function runs inside a transaction of its caller's, which also moves the
account's position (`file.store_progress`). All of them can run twice.
"""

from __future__ import annotations

import json
import uuid
import zlib
from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

import apsw
import numpy as np

from mail_verdict.correspondents.harvest import Sighting
from mail_verdict.embeddings.vectors import signs_of
from mail_verdict.search.file import DOCS_PER_SECOND, SHORTEST_END, doc_base, marks, query
from mail_verdict.search.text import distinct_words, fold, words_of

_FIRST = datetime.min.replace(tzinfo=UTC)
_CHUNK = 512
_MERGE_PAGES = 200
_VOCABULARY_LENGTHS = range(3, 41)
# Longer ones are what links and signatures are made of.
_SPELLING_LENGTHS = range(SHORTEST_END + 1, 41)
# So many that a large mailbox has about a kilobyte in each: a new mail reads one
# for every word.
_SPELLING_PARTS = 4096


@dataclass(frozen=True, slots=True)
class MailEntry:
    """What is indexed of one message."""

    id: uuid.UUID
    account_id: uuid.UUID
    folder_id: uuid.UUID
    msg_key: bytes
    received_at: datetime | None
    is_seen: bool
    is_archived: bool
    subject: str
    sender: str
    recipients: str
    body: str
    vector: bytes | None
    sightings: Sequence[Sighting]


@dataclass(frozen=True, slots=True)
class ContactEntry:
    """What is indexed of one contact or group of contacts."""

    id: uuid.UUID
    account_id: uuid.UUID
    book_id: uuid.UUID
    name: str
    emails: Sequence[str]
    is_group: bool
    # How many contacts a group lists.
    members: int
    categories: Sequence[str]
    # `kind`, `url` and `version` of its photo, if it has one.
    photo: dict[str, str | None] | None
    updated_at: datetime
    organization: str


def remove_mail(connection: apsw.Connection, ids: Collection[uuid.UUID]) -> None:
    """Forget messages. Whom they were exchanged with stays."""
    wanted = [message_id.bytes for message_id in ids]
    docs = [
        doc for (doc,) in connection.execute(
            f"DELETE FROM message WHERE id IN ({marks(wanted)}) RETURNING doc", wanted,
        )
    ] if wanted else []
    connection.executemany("DELETE FROM words WHERE rowid = ?", ((doc,) for doc in docs))
    _remove_vectors(connection, docs)


def add_mail(connection: apsw.Connection, entries: Iterable[MailEntry]) -> int:
    """
    Index messages. One that is indexed already is left as it is: a mail can
    come both as news and from filling in old ones.

    Returns:
        How many were new
    """
    entries = list(entries)
    known = _known(connection, [entry.id for entry in entries])
    # The word index writes out what it has gathered whenever a number goes
    # down, so they go in upwards; within a second the id decides.
    new = sorted(
        {entry.id: entry for entry in entries if entry.id not in known}.values(),
        key=lambda e: (e.received_at or _FIRST, e.id),
    )
    docs: list[tuple[int, MailEntry]] = []
    for entry in new:
        doc = _free_doc(connection, entry.received_at)
        connection.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                doc, entry.id.bytes, entry.account_id.bytes, entry.folder_id.bytes, entry.msg_key,
                entry.received_at.timestamp() if entry.received_at else None, entry.is_seen,
                entry.is_archived,
            ),
        )
        docs.append((doc, entry))
    docs.sort(key=lambda pair: pair[0])
    connection.executemany(
        "INSERT INTO words (rowid, subject, sender, recipients, body) VALUES (?, ?, ?, ?, ?)",
        ((doc, e.subject, e.sender, e.recipients, e.body) for doc, e in docs),
    )
    connection.executemany(
        "INSERT OR IGNORE INTO vocabulary (word) VALUES (?)",
        ((word,) for word in sorted({
            word for _, e in docs for word in words_of(f"{e.subject} {e.sender}")
            if len(word) in _VOCABULARY_LENGTHS
        })),
    )
    _add_spelling(connection, distinct_words(
        text for _, e in docs for text in (e.subject, e.sender, e.recipients, e.body)
    ))
    _add_vectors(connection, [(doc, e.vector) for doc, e in docs if e.vector is not None])
    for _, entry in docs:
        see(connection, entry.account_id, entry.msg_key, entry.sightings)
    return len(docs)


def update_marks(
    connection: apsw.Connection, changes: Iterable[tuple[uuid.UUID, uuid.UUID, bool]],
) -> None:
    """Where messages lie and whether they are read: id, folder, read."""
    connection.executemany(
        "UPDATE message SET folder = ?, seen = ? WHERE id = ?",
        ((folder.bytes, seen, message_id.bytes) for message_id, folder, seen in changes),
    )


def set_vectors(
    connection: apsw.Connection, vectors: Iterable[tuple[uuid.UUID, bytes]],
) -> None:
    """Give indexed messages their vectors; one that is not indexed is left out."""
    by_id = dict(vectors)
    docs = [(doc, by_id[message_id]) for message_id, doc in _known(connection, by_id).items()]
    _remove_vectors(connection, [doc for doc, _ in docs])
    _add_vectors(connection, docs)


def clear_vectors(connection: apsw.Connection) -> None:
    """Forget every vector: those of another model are not comparable."""
    for table in ("vector", "signs", "signs_tail"):
        connection.execute(f"DELETE FROM {table}")


def see(
    connection: apsw.Connection, account_id: uuid.UUID, msg_key: bytes,
    sightings: Iterable[Sighting],
) -> None:
    """Remember whom a message was exchanged with."""
    for sighting in sightings:
        at = sighting.at.timestamp() if sighting.at else None
        ((n,),) = connection.execute(
            "INSERT INTO correspondent (account, address, name, named_at) VALUES (?1, ?2, ?3, ?4) "
            "ON CONFLICT (account, address) DO UPDATE SET "
            # The name of the latest message that had one.
            "name = iif(?3 IS NOT NULL AND coalesce(?4, 0) >= coalesce(named_at, 0), ?3, name), "
            "named_at = iif(?3 IS NOT NULL AND coalesce(?4, 0) >= coalesce(named_at, 0), "
            "?4, named_at) RETURNING n",
            (account_id.bytes, sighting.address, sighting.name, at if sighting.name else None),
        ).fetchall()
        connection.execute(
            "INSERT OR IGNORE INTO sighting VALUES (?, ?, ?, ?)",
            (n, sighting.direction == "sent", msg_key, at),
        )


def unsee(connection: apsw.Connection, msg_keys: Iterable[bytes]) -> None:
    """Forget whom messages were exchanged with: they turned out to be junk."""
    connection.executemany("DELETE FROM sighting WHERE msg_key = ?", ((k,) for k in msg_keys))


def remove_contacts(connection: apsw.Connection, ids: Iterable[uuid.UUID]) -> None:
    """Forget contacts."""
    for contact_id in ids:
        connection.execute("DELETE FROM contact WHERE id = ?", (contact_id.bytes,))
        connection.execute("DELETE FROM contact_email WHERE contact = ?", (contact_id.bytes,))


def put_contacts(connection: apsw.Connection, entries: Iterable[ContactEntry]) -> None:
    """Index contacts, in place of what was there of them."""
    for entry in entries:
        remove_contacts(connection, [entry.id])
        emails = [email.strip() for email in entry.emails if email and email.strip()]
        connection.execute(
            f"INSERT INTO contact VALUES ({marks(range(12))})",
            (
                entry.id.bytes, entry.account_id.bytes, entry.book_id.bytes, entry.name,
                fold(entry.name), json.dumps(emails), entry.is_group, entry.members,
                json.dumps(list(entry.categories)),
                None if entry.photo is None else json.dumps(entry.photo),
                entry.updated_at.timestamp(), fold(entry.organization),
            ),
        )
        connection.executemany(
            "INSERT OR IGNORE INTO contact_email VALUES (?, ?)",
            ((email.lower(), entry.id.bytes) for email in emails),
        )


def remove_account(connection: apsw.Connection, account_id: uuid.UUID, limit: int) -> bool:
    """
    Forget `limit` messages of an account that is no longer the person's, and
    with the last of them everything else of it.

    Returns:
        Whether more is left
    """
    key = (account_id.bytes,)
    ids = [
        uuid.UUID(bytes=row[0]) for row in
        connection.execute("SELECT id FROM message WHERE account = ? LIMIT ?", (*key, limit))
    ]
    remove_mail(connection, ids)
    if len(ids) == limit:
        return True
    connection.execute(
        "DELETE FROM sighting WHERE correspondent IN "
        "(SELECT n FROM correspondent WHERE account = ?)", key,
    )
    connection.execute("DELETE FROM correspondent WHERE account = ?", key)
    connection.execute(
        "DELETE FROM contact_email WHERE contact IN (SELECT id FROM contact WHERE account = ?)",
        key,
    )
    connection.execute("DELETE FROM contact WHERE account = ?", key)
    connection.execute("DELETE FROM account WHERE id = ?", key)
    return False


def merge_some(connection: apsw.Connection) -> bool:
    """
    Merge a few pages of the word index.

    Returns:
        Whether it is worth coming back
    """
    before = connection.total_changes()
    connection.execute(
        "INSERT INTO words (words, rank) VALUES ('merge', ?)", (_MERGE_PAGES,),
    )
    return connection.total_changes() - before > 1


def _known(
    connection: apsw.Connection, ids: Collection[uuid.UUID],
) -> dict[uuid.UUID, int]:
    """The `doc` of each of these messages that is indexed."""
    wanted = [message_id.bytes for message_id in ids]
    return {
        uuid.UUID(bytes=row[0]): row[1] for row in connection.execute(
            f"SELECT id, doc FROM message WHERE id IN ({marks(wanted)})", wanted,
        )
    }


def _free_doc(connection: apsw.Connection, received_at: datetime | None) -> int:
    base = doc_base(received_at)
    size = 1 << 60 if received_at is None else DOCS_PER_SECOND
    while True:
        (highest,) = query(
            connection, "SELECT max(doc) FROM message WHERE doc >= ? AND doc < ?",
            (base, base + size),
        ).fetchone()
        if highest is None:
            return base
        if highest + 1 < base + size:
            return int(highest) + 1
        base += size


def _add_spelling(connection: apsw.Connection, words: Iterable[str]) -> None:
    parts: defaultdict[int, list[str]] = defaultdict(list)
    for word in words:
        if len(word) in _SPELLING_LENGTHS:
            parts[zlib.crc32(word.encode()) % _SPELLING_PARTS].append(word)
    for part, theirs in parts.items():
        row = query(connection, "SELECT words FROM spelling WHERE part = ?", (part,)).fetchone()
        known = row[0] if row else "\n"
        if new := sorted(set(theirs).difference(known.split("\n"))):
            connection.execute(
                "INSERT OR REPLACE INTO spelling VALUES (?, ?)",
                (part, known + "".join(f"{word}\n" for word in new)),
            )


def _add_vectors(connection: apsw.Connection, vectors: list[tuple[int, bytes]]) -> None:
    connection.executemany(
        "INSERT OR REPLACE INTO vector (doc, chunk, value) VALUES (?, NULL, ?)", vectors,
    )
    connection.executemany(
        "INSERT OR REPLACE INTO signs_tail VALUES (?, ?)",
        ((doc, signs_of(value)) for doc, value in vectors),
    )
    while True:
        rows = query(
            connection, "SELECT doc, bits FROM signs_tail ORDER BY doc LIMIT ?", (_CHUNK,),
        ).fetchall()
        if len(rows) < _CHUNK:
            return
        docs = np.array([doc for doc, _ in rows], np.int64)
        connection.execute(
            "INSERT INTO signs (docs, bits) VALUES (?, ?)",
            (docs.tobytes(), b"".join(bits for _, bits in rows)),
        )
        chunk = connection.last_insert_rowid()
        connection.executemany(
            "UPDATE vector SET chunk = ? WHERE doc = ?", ((chunk, doc) for doc, _ in rows),
        )
        connection.execute("DELETE FROM signs_tail WHERE doc <= ?", (rows[-1][0],))


def _remove_vectors(connection: apsw.Connection, docs: Collection[int]) -> None:
    """Take vectors out, and their bits out of their chunks: a number can be
    given to another message."""
    gone: defaultdict[int, list[int]] = defaultdict(list)
    for doc in docs:
        for (chunk,) in query(
            connection, "DELETE FROM vector WHERE doc = ? RETURNING chunk", (doc,),
        ).fetchall():
            if chunk is None:
                connection.execute("DELETE FROM signs_tail WHERE doc = ?", (doc,))
            else:
                gone[chunk].append(doc)
    for chunk, theirs in gone.items():
        ((stored, bits),) = query(
            connection, "SELECT docs, bits FROM signs WHERE chunk = ?", (chunk,),
        ).fetchall()
        kept = np.frombuffer(stored, np.int64)
        stays = ~np.isin(kept, theirs)
        if not stays.any():
            connection.execute("DELETE FROM signs WHERE chunk = ?", (chunk,))
            continue
        rows = np.frombuffer(bits, np.uint8).reshape(len(kept), -1)
        connection.execute(
            "UPDATE signs SET docs = ?, bits = ? WHERE chunk = ?",
            (kept[stays].tobytes(), rows[stays].tobytes(), chunk),
        )
