"""
Finding mail by its words, in one person's search file.

Every word asked for has to be there, as a word or as the beginning of one (a
single letter only as a word).
Hits are ordered by how well they match, then newest first:

    0  every word in the subject
    1  ... in subject or sender
    2  ... in subject, sender or recipients
    3  otherwise: at least one word is in the text alone
    4-7  the same four, where the message only has longer words beginning like
         one that was asked for

A beginning counts as the whole word inside an address: that is an identifier
somebody is typing part of. When nothing matches at all, the words of subjects
and senders that are a slip or two away from the ones typed, or contain them,
are looked up instead (tier 8), newest first.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import apsw
import numpy as np
from numpy.typing import NDArray
from rapidfuzz import process
from rapidfuzz.distance import OSA

from mail_verdict.search.file import marks, query
from mail_verdict.search.text import words_of

Docs = NDArray[np.int64]

SEARCH_FIELDS = frozenset({"subject", "from", "to", "body"})
_FIELD_TIERS = 4
FALLBACK_MATCH_TIER = 2 * _FIELD_TIERS

_COLUMNS = {"subject": "subject", "from": "sender", "to": "recipients", "body": "body"}
_ALL = tuple(_COLUMNS.values())
# Up to this many hits are looked at one by one instead of reading all messages.
_FEW = 2000
_SHORT_WORD = 6
_ALIKE = 20
# Half of all mail has a word beginning with any one letter, and finding that out
# reads most of the index: alone it is looked for as the word it is.
_LETTER = re.compile(r"[A-Za-z0-9]")
_WEB_TERM = re.compile(r'(-?)(?:"([^"]*)"|(\S+))')


@dataclass(frozen=True)
class Alternative:
    """Words that all have to be there, and words that must not."""

    words: tuple[str, ...]
    without: tuple[str, ...] = ()


Wanted = tuple[Alternative, ...]


def wanted_words(query: str) -> Wanted:
    """What the search page's text asks for: each of its words. Something
    joined by signs, like an address, stands for its parts in a row."""
    words = tuple(dict.fromkeys(word for word in query.split() if words_of(word)))
    return (Alternative(words),) if words else ()


def wanted_terms(query: str) -> Wanted:
    """The same for a query that may use "a phrase", -without and OR."""
    alternatives, words, without = [], list[str](), list[str]()
    for minus, phrase, word in _WEB_TERM.findall(query):
        if word.lower() == "or" and not minus:
            alternatives.append((words, without))
            words, without = [], []
        elif words_of(phrase or word):
            (without if minus else words).append(phrase or word)
    alternatives.append((words, without))
    return tuple(Alternative(tuple(w), tuple(o)) for w, o in alternatives if w)


@dataclass(frozen=True)
class Reach:
    """Which messages a search looks at."""

    account_ids: Sequence[uuid.UUID]
    folder_ids: Sequence[uuid.UUID] | None = None
    # The archives switched on: archived mail elsewhere is not shown.
    archive_folder_ids: Sequence[uuid.UUID] = ()
    received_after: float | None = None
    received_before: float | None = None
    is_seen: bool | None = None

    @classmethod
    def of(cls, arguments: dict[str, Any], account_ids: Iterable[uuid.UUID]) -> Reach:
        """Read back what `client.reach_arguments` wrote. The accounts are the
        asker's own, never something the arguments name."""
        folders = arguments["folder_ids"]
        return cls(
            tuple(account_ids), None if folders is None else [uuid.UUID(f) for f in folders],
            [uuid.UUID(f) for f in arguments["archive_folder_ids"]],
            arguments["received_after"], arguments["received_before"], arguments["is_seen"],
        )

    def _conditions(self) -> tuple[str, list[Any]]:
        parts = [f"account IN ({marks(self.account_ids)})"]
        values: list[Any] = [a.bytes for a in self.account_ids]
        parts.append(f"(NOT archived OR folder IN ({marks(self.archive_folder_ids)}))")
        values += [f.bytes for f in self.archive_folder_ids]
        if self.folder_ids is not None:
            parts.append(f"folder IN ({marks(self.folder_ids)})")
            values += [f.bytes for f in self.folder_ids]
        for condition, value in (
            ("received >= ?", self.received_after), ("received <= ?", self.received_before),
            ("seen = ?", self.is_seen),
        ):
            if value is not None:
                parts.append(condition)
                values.append(value)
        return " AND ".join(parts), values

    def _is_everything(self, connection: apsw.Connection) -> bool:
        if (
            self.folder_ids, self.received_after, self.received_before, self.is_seen,
        ) != (None, None, None, None):
            return False
        if connection.execute("SELECT 1 FROM message WHERE archived LIMIT 1").fetchone():
            return False
        reached = {a.bytes for a in self.account_ids}
        return all(row[0] in reached for row in connection.execute(
            "SELECT id FROM account WHERE NOT is_dav"
        ))

    def keep(self, connection: apsw.Connection, docs: Docs) -> Docs:
        """Those of `docs` that are looked at, in the order given."""
        if not len(docs) or self._is_everything(connection):
            return docs
        condition, values = self._conditions()
        if len(docs) <= _FEW:
            condition += f" AND doc IN ({marks(docs)})"
            values += docs.tolist()
        inside = _numbers(connection, f"SELECT doc AS n FROM message WHERE {condition}", values)
        kept: Docs = docs[np.isin(docs, inside, assume_unique=True)]
        return kept


class Page(NamedTuple):
    """One page of hits."""

    hits: list[tuple[uuid.UUID, int]]
    total: int
    # Where the next page starts, None on the last one.
    cursor: uuid.UUID | None


@dataclass
class Vocabulary:
    """The distinct words of a file's subjects and senders, kept while it is
    open; only what was added since is read again."""

    last: int = 0
    words: list[str] = field(default_factory=list)

    def like(self, connection: apsw.Connection, typed: str) -> list[str]:
        """The words a slip or two away from `typed`, nearest first, then
        those that contain it."""
        for self.last, word in connection.execute(
            "SELECT id, word FROM vocabulary WHERE id > ? ORDER BY id", (self.last,),
        ):
            self.words.append(word)
        near = process.extract(
            typed, self.words, scorer=OSA.distance, limit=_ALIKE,
            score_cutoff=1 if len(typed) < _SHORT_WORD else 2,
        )
        containing = [word for word in self.words if typed in word][:_ALIKE]
        return list(dict.fromkeys([match[0] for match in near] + containing))


def search(
    connection: apsw.Connection, vocabulary: Vocabulary, wanted: Wanted, reach: Reach, *,
    fields: Iterable[str], after: uuid.UUID | None, limit: int,
) -> Page:
    """
    One page of the messages that match.

    Args:
        connection: The person's file
        vocabulary: The one kept with that connection
        wanted: What to look for
        reach: Which messages are looked at
        fields: Which of SEARCH_FIELDS a word may be in
        after: The `cursor` of the page before
        limit: Hits on a page
    """
    columns = [_COLUMNS[name] for name in fields]
    found = reach.keep(connection, _matching(connection, wanted, lambda a: _all(a.words, columns)))
    if not len(found):
        return Page([], 0, None) if after else _alike(connection, vocabulary, wanted, reach, limit)
    tiers = _tiers(connection, wanted, found)
    order = np.lexsort((-found, tiers))
    if after is not None:
        tier, doc = read_cursor(after)
        order = order[(tiers[order] > tier) | ((tiers[order] == tier) & (found[order] < doc))]
    shown = [(int(found[i]), int(tiers[i])) for i in order[:limit]]
    ids = _ids_of(connection, [doc for doc, _ in shown])
    return Page(
        [(ids[doc], tier) for doc, tier in shown], len(found),
        _cursor(*reversed(shown[-1])) if len(order) > limit else None,
    )


def _tiers(connection: apsw.Connection, wanted: Wanted, found: Docs) -> NDArray[np.int64]:
    def having(expression: Callable[[Alternative], str]) -> NDArray[np.bool_]:
        there: NDArray[np.bool_] = np.isin(
            found, _matching(connection, wanted, expression), assume_unique=True,
        )
        return there

    in_addresses = ("sender", "recipients")
    whole = having(lambda a: (
        f"({_all(a.words, _ALL, whole=True)}) OR ({_all(a.words, in_addresses)})"
    ))
    tiers: NDArray[np.int64] = np.full(len(found), _FIELD_TIERS - 1, np.int64)
    for tier in reversed(range(_FIELD_TIERS - 1)):
        tiers[having(lambda a, upto=tier + 1: _all(a.words, _ALL[:upto]))] = tier  # type: ignore[misc]
    tiers[~whole] += _FIELD_TIERS
    return tiers


def _alike(
    connection: apsw.Connection, vocabulary: Vocabulary, wanted: Wanted, reach: Reach, limit: int,
) -> Page:
    def expression(alternative: Alternative) -> str | None:
        parts = []
        for word in alternative.words:
            # Two unrelated addresses of one provider are closer to each other
            # than a slip is: an address is taken as it was typed.
            meant = [word] if "@" in word else [
                like for part in words_of(word) for like in vocabulary.like(connection, part)
            ]
            if not meant:
                return None
            parts.append("(" + " OR ".join(map(_quoted, meant)) + ")")
        return "{subject sender} : (" + " AND ".join(parts) + ")"

    found = reach.keep(connection, _matching(connection, wanted, expression))[:limit]
    ids = _ids_of(connection, found.tolist())
    return Page([(ids[doc], FALLBACK_MATCH_TIER) for doc in found.tolist()], len(found), None)


def _matching(
    connection: apsw.Connection, wanted: Wanted, expression: Callable[[Alternative], str | None],
) -> Docs:
    """The messages for which `expression` of one alternative holds, and none
    of the words it excludes, newest first."""
    alternatives = []
    for alternative in wanted:
        if (positive := expression(alternative)) is None:
            continue
        excluded = " OR ".join(map(_quoted, alternative.without))
        alternatives.append(f"(({positive}) NOT ({excluded}))" if excluded else f"({positive})")
    if not alternatives:
        return np.empty(0, np.int64)
    found = _numbers(
        connection, "SELECT rowid AS n FROM words WHERE words MATCH ?",
        (" OR ".join(alternatives),),
    )
    return np.sort(found)[::-1]


def _all(words: Iterable[str], columns: Iterable[str], *, whole: bool = False) -> str:
    """Every word is in one of these columns, whole or as a beginning."""
    each = " AND ".join(
        _quoted(word) + ("" if whole or _LETTER.fullmatch(word) else "*") for word in words
    )
    return f"{{{' '.join(columns)}}} : ({each})"


def _quoted(word: str) -> str:
    """A word as the index's query language takes any text."""
    return '"{}"'.format(word.replace('"', " ").replace("\0", " "))


def _numbers(connection: apsw.Connection, select: str, values: Sequence[Any]) -> Docs:
    """The numbers `select` names `n`. They come as one text: thousands of
    rows would each become a Python object first."""
    (joined,) = query(
        connection, f"SELECT group_concat(n, ' ') FROM ({select})", values,
    ).fetchone()
    numbers: Docs = np.fromstring(joined or "", np.int64, sep=" ")
    return numbers


def _ids_of(connection: apsw.Connection, docs: Sequence[int]) -> dict[int, uuid.UUID]:
    return {
        doc: uuid.UUID(bytes=message_id) for doc, message_id in connection.execute(
            f"SELECT doc, id FROM message WHERE doc IN ({marks(docs)})", docs,
        )
    }


def _cursor(tier: int, doc: int) -> uuid.UUID:
    """A place in the order of hits. It stays valid when the message there is
    deleted meanwhile, and says nothing about whose it was."""
    return uuid.UUID(bytes=bytes([tier]) + bytes(7) + doc.to_bytes(8, signed=True))


def read_cursor(cursor: uuid.UUID) -> tuple[int, int]:
    """The tier and the message a cursor stands for.

    Raises:
        ValueError: It is not one of `Page.cursor`'s
    """
    raw = cursor.bytes
    if raw[0] >= FALLBACK_MATCH_TIER or any(raw[1:8]):
        raise ValueError("not a search cursor")
    return raw[0], int.from_bytes(raw[8:], signed=True)
