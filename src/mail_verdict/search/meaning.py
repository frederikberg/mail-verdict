"""Finding mail by nearness of vectors, in one person's search file. Nothing is
kept in memory between two searches."""

from __future__ import annotations

import uuid

import apsw
import numpy as np

from mail_verdict.embeddings.vectors import signs_of, unpack
from mail_verdict.search.file import marks, query
from mail_verdict.search.words import Reach

# How many of the messages whose sign bits agree best are compared exactly.
_CANDIDATES = 1000


def nearest(
    connection: apsw.Connection, vector: bytes, reach: Reach, limit: int,
) -> list[tuple[uuid.UUID, float]]:
    """
    The messages whose vectors point most nearly where `vector` does.

    Whatever `reach` leaves out is left out before the nearest are picked, so
    a narrow search finds as much as there is.

    Returns:
        Message ids with their cosine similarity, nearest first
    """
    wanted = signs_of(vector)
    width = len(wanted)
    numbers, bits = [], []
    for docs, stored in connection.execute("SELECT docs, bits FROM signs"):
        if len(stored) == len(docs) // 8 * width:
            numbers.append(docs)
            bits.append(stored)
    for doc, stored in connection.execute("SELECT doc, bits FROM signs_tail"):
        if len(stored) == width:
            numbers.append(np.int64(doc).tobytes())
            bits.append(stored)
    if not numbers:
        return []
    docs = np.frombuffer(b"".join(numbers), np.int64)
    signs = np.frombuffer(b"".join(bits), np.uint64).reshape(len(docs), -1)
    if (kept := reach.keep(connection, docs)) is not docs:
        inside = np.isin(docs, kept, assume_unique=True)
        docs, signs = docs[inside], signs[inside]
    if not len(docs):
        return []
    differing = np.bitwise_count(signs ^ np.frombuffer(wanted, np.uint64)).sum(axis=1)
    count = min(_CANDIDATES, len(docs))
    picked = np.sort(docs[np.argpartition(differing, count - 1)[:count]]).tolist()
    rows = query(
        connection, "SELECT m.id, v.value FROM vector v JOIN message m ON m.doc = v.doc "
        f"WHERE v.doc IN ({marks(picked)})", picked,
    ).fetchall()
    asked = unpack(vector)
    values = unpack(b"".join(value for _, value in rows)).reshape(len(rows), -1)
    lengths = np.linalg.norm(values, axis=1) * np.linalg.norm(asked)
    alike = values @ asked / np.where(lengths == 0, 1, lengths)
    return [
        (uuid.UUID(bytes=rows[i][0]), float(alike[i])) for i in np.argsort(-alike)[:limit]
    ]
