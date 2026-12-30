"""
Finding mail by its words, in one person's search file.

Every word asked for has to be there, as a word, as the beginning of one (a
single letter only as a word), or, from SHORTEST_INSIDE letters on, inside one.
Something joined by signs, like an address, may begin inside a word.
Hits are ordered by how well they match, then newest first:

    0  every word in the subject
    1  ... in subject or sender
    2  ... in subject, sender or recipients
    3  otherwise: at least one word is in the text alone
    4-7  the same four, where the message only has longer words beginning like
         one that was asked for
    8  a word asked for is only inside a longer one, like "Rechnung" in
       "Stromrechnung"; all are in subject or sender
    9  ... at least one is in recipients or text alone

A beginning counts as the whole word inside an address: that is an identifier
somebody is typing part of. When nothing matches at all, the words of subjects
and senders that are a slip or two away from the ones typed, or contain them,
are looked up instead (tier 10), newest first.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from functools import reduce
from typing import Any, NamedTuple

import apsw
import numpy as np
from numpy.typing import NDArray
from rapidfuzz import process
from rapidfuzz.distance import OSA

from mail_verdict.search.file import SHORTEST_END, SHORTEST_INSIDE, marks, query
from mail_verdict.search.text import spellings, words_of

Docs = NDArray[np.int64]
_NONE: Docs = np.empty(0, np.int64)

SEARCH_FIELDS = frozenset({"subject", "from", "to", "body"})
_FIELD_TIERS = 4
_INSIDE_TIER = 2 * _FIELD_TIERS
FALLBACK_MATCH_TIER = _INSIDE_TIER + 2

_COLUMNS = {"subject": "subject", "from": "sender", "to": "recipients", "body": "body"}
_ALL = tuple(_COLUMNS.values())
# So many beginnings are looked for at once: every message found is compared with
# each of them.
_AT_ONCE = 32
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
    """The distinct words of a file, kept while it is open: those of subjects
    and senders, of which only what was added since is read again, and the text
    of `spelling`, read again when the file has changed."""

    last: int = 0
    words: list[str] = field(default_factory=list)
    spelling: str = ""
    version: int | None = None

    def everywhere(self, connection: apsw.Connection) -> str:
        """The longer words of all mail, a newline around each."""
        # Changes with what others write; whoever searches does not write.
        (version,) = query(connection, "PRAGMA data_version").fetchone()
        if version != self.version:
            (text,) = query(connection, "SELECT group_concat(words, '') FROM spelling").fetchone()
            self.spelling, self.version = text or "", version
        return self.spelling

    def _read(self, connection: apsw.Connection) -> None:
        for self.last, word in connection.execute(
            "SELECT id, word FROM vocabulary WHERE id > ? ORDER BY id", (self.last,),
        ):
            self.words.append(word)

    def in_front(self, connection: apsw.Connection) -> str:
        """Those of subjects and senders, a newline around each."""
        self._read(connection)
        return "\n".join(["", *self.words, ""])

    def like(self, connection: apsw.Connection, typed: str) -> list[str]:
        """The words a slip or two away from `typed`, nearest first, then
        those that contain it."""
        self._read(connection)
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
    begin = _matching(connection, wanted, lambda a: _all(a.words, columns))
    longer, in_front = _inside(connection, vocabulary, wanted, columns)
    beginning = reach.keep(connection, begin)
    inside = reach.keep(connection, np.setdiff1d(longer, begin, assume_unique=True))
    found = np.concatenate((beginning, inside))
    if not len(found):
        return Page([], 0, None) if after else _alike(connection, vocabulary, wanted, reach, limit)
    tiers = np.concatenate((
        _tiers(connection, wanted, beginning),
        np.where(np.isin(inside, in_front, assume_unique=True), _INSIDE_TIER, _INSIDE_TIER + 1),
    ))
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


def _inside(
    connection: apsw.Connection, vocabulary: Vocabulary, wanted: Wanted, columns: Iterable[str],
) -> tuple[Docs, Docs]:
    """The messages that have every word, be it inside a longer one, in these
    columns, and those that have them all in subject and sender. Both empty
    where no longer word holds one that was asked for."""
    typed = set()
    for word in {word for alternative in wanted for word in alternative.words}:
        first, *others = words_of(word)
        if len(first) >= (SHORTEST_END if others else SHORTEST_INSIDE):
            typed.add(word)
    if not typed:
        return _NONE, _NONE
    spelling = vocabulary.everywhere(connection)
    longer = {word: _longer(connection, spelling, word) for word in typed}
    if not any(longer.values()):
        return _NONE, _NONE

    def all_in(columns: Iterable[str], longer: dict[str, list[str]]) -> Docs:
        return _union([
            np.setdiff1d(
                reduce(np.intersect1d, (
                    _any(connection, [_beginning(word), *longer.get(word, ())], columns)
                    for word in alternative.words
                )),
                _any(connection, list(map(_whole, alternative.without)), _ALL),
            ) for alternative in wanted
        ])

    short = vocabulary.in_front(connection)
    return all_in(columns, longer), all_in(
        _ALL[:2], {word: _longer(connection, short, word) for word in typed if longer[word]},
    )


def _longer(connection: apsw.Connection, spelling: str, typed: str) -> list[str]:
    """`_longer_as` for each way to write `typed`."""
    return [
        beginning for way, is_whole in spellings(typed) if not is_whole
        for beginning in _longer_as(connection, spelling, way)
    ]


def _longer_as(connection: apsw.Connection, spelling: str, typed: str) -> list[str]:
    """
    What to ask the index for to find `typed` further into the words of
    `spelling`: their beginnings up to the end of it, so that Stromrechnung and
    Stromrechnungen are one. Of something joined by signs, like an address, the
    first part may be the end of a longer word.
    """
    first, *others = words_of(typed)
    looked_for = f"{first}\n" if others else first
    found = set()
    at = spelling.find(looked_for)
    while at != -1:
        start = spelling.rfind("\n", 0, at) + 1
        if start != at:
            found.add(spelling[start:at + len(first)])
        at = spelling.find(looked_for, spelling.find("\n", at))
    # In order, because neighbours lie on the same pages of the index.
    beginnings = sorted(found)
    if beginnings and others:
        # What costs is the beginning at the end of a phrase, for each one again:
        # it is only asked for where the words before it are in a message that
        # has the others.
        there = _docs(connection, f'"{" ".join(others)}"*')

        def lead_there(words: list[str]) -> bool:
            leads = (_quoted(" ".join((word, *others[:-1]))) for word in words)
            return bool(np.isin(_docs(connection, " OR ".join(leads)), there).any())

        groups = [beginnings[i:i + _AT_ONCE] for i in range(0, len(beginnings), _AT_ONCE)]
        beginnings = [
            " ".join((word, *others)) for group in groups if lead_there(group)
            for word in group if lead_there([word])
        ]
    return [f'"{beginning}"*' for beginning in beginnings]


def _any(connection: apsw.Connection, meant: Sequence[str], columns: Iterable[str]) -> Docs:
    """The messages with any of these in one of these columns."""
    return _union([
        _docs(connection, f"{{{' '.join(columns)}}} : ({' OR '.join(meant[i:i + _AT_ONCE])})")
        for i in range(0, len(meant), _AT_ONCE)
    ])


def _union(parts: Sequence[Docs]) -> Docs:
    joined: Docs = np.unique(np.concatenate(parts)) if parts else _NONE
    return joined


def _alike(
    connection: apsw.Connection, vocabulary: Vocabulary, wanted: Wanted, reach: Reach, limit: int,
) -> Page:
    def expression(alternative: Alternative) -> str | None:
        parts = []
        for word in alternative.words:
            # Two unrelated addresses of one provider are closer to each other
            # than a slip is: an address is taken as it was typed.
            # One or two letters of a longer name are like everything.
            split = words_of(word)
            telling = [part for part in split if len(part) >= SHORTEST_END] or split
            for part in [word] if "@" in word else telling:
                meant = [part] if "@" in part else [
                    word for way, _ in spellings(part) for word in vocabulary.like(connection, way)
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
        excluded = " OR ".join(map(_whole, alternative.without))
        alternatives.append(f"(({positive}) NOT ({excluded}))" if excluded else f"({positive})")
    if not alternatives:
        return _NONE
    return np.sort(_docs(connection, " OR ".join(alternatives)))[::-1]


def _all(words: Iterable[str], columns: Iterable[str], *, whole: bool = False) -> str:
    """Every word is in one of these columns, whole or as a beginning."""
    each = " AND ".join((_whole if whole else _beginning)(word) for word in words)
    return f"{{{' '.join(columns)}}} : ({each})"


def _beginning(word: str) -> str:
    """The word or one that begins like it, in any spelling."""
    if _LETTER.fullmatch(word):
        return _quoted(word)
    return _either(
        _quoted(way) + ("" if is_whole else "*") for way, is_whole in spellings(word)
    )


def _whole(word: str) -> str:
    """The word in any spelling."""
    return _either(_quoted(way) for way, _ in spellings(word))


def _either(ways: Iterable[str]) -> str:
    return "({})".format(" OR ".join(ways))


def _quoted(word: str) -> str:
    """A word as the index's query language takes any text."""
    return '"{}"'.format(word.replace('"', " ").replace("\0", " "))


def _docs(connection: apsw.Connection, expression: str) -> Docs:
    return _numbers(connection, "SELECT rowid AS n FROM words WHERE words MATCH ?", (expression,))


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
