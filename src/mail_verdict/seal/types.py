"""
The SQLAlchemy types that seal.

A model declares a sealed column in place of its Text or JSONB one:

    subject: Mapped[str | None] = mapped_column(Sealed("message.subject"))

Selecting the column, or an entity carrying it, decrypts; inserting or
updating encrypts; NULL stays NULL. That holds through joins, aliases,
subqueries and UNION ALL, since SQLAlchemy carries the type along. It does not
hold for `text()`, which has no types: such a statement names them with
`.columns(...)` for what it returns and typed `bindparam()`s for what it writes.

Two rows holding the same text hold different bytes, so the database cannot
compare, sort, group or search a sealed column. Comparing one in Python raises
SealedExpression where the statement is built. A column that is looked up by
equality has a `BlindIndex` column beside it and names it (`blind=`); `==` and
`in_()` on the sealed column then go to that one.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, Literal

from sqlalchemy import ARRAY, Column, LargeBinary, any_, bindparam, func, type_coerce
from sqlalchemy.engine import Dialect
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import ColumnElement, Null, TextClause
from sqlalchemy.types import TypeDecorator

from mail_verdict.seal.codec import BLIND_HASH_LEN, DIGEST_LEN, SEALED_OVERHEAD, key_id_of
from mail_verdict.seal.errors import SealedExpression
from mail_verdict.seal.keys import KeyedBy, current_ring, lookup_keys, writing_key

Holds = Literal["text", "json", "bytes"]


class SealedComparator(TypeDecorator.Comparator[Any]):
    """What a statement may do with a sealed column: test it for NULL, and
    test it for equality through its blind index."""

    def operate(
        self, op: operators.OperatorType, *other: Any, **kwargs: Any,
    ) -> ColumnElement[Any]:
        """Rewrite equality to the blind index; refuse everything else."""
        operand: Any = other[0] if other else None
        if hasattr(operand, "__clause_element__"):
            operand = operand.__clause_element__()
        if op in (operators.is_, operators.is_not) or (
            op in (operators.eq, operators.ne) and (operand is None or isinstance(operand, Null))
        ):
            return super().operate(op, *other, **kwargs)
        if op is operators.eq and self._is_this_column(operand):
            return super().operate(op, *other, **kwargs)
        sealed = self._sealed()
        if sealed.blind is not None and op is operators.eq:
            index = self._blind_column(self.expr)
            if isinstance(operand, ColumnElement):
                theirs = operand.type
                if isinstance(theirs, Sealed) and theirs.domain == sealed.domain:
                    return index == self._blind_column(operand)
            else:
                return index == any_(self._probe(operand))
        if sealed.blind is not None and op is operators.in_op and isinstance(
            operand, (list, tuple, set, frozenset),
        ):
            return self._blind_column(self.expr) == any_(self._probe(list(operand)))
        raise SealedExpression(
            f"{sealed.domain} is sealed: the database cannot apply {op.__name__} to it"
        )

    def reverse_operate(
        self, op: operators.OperatorType, other: Any, **kwargs: Any,
    ) -> ColumnElement[Any]:
        """`value == column` reaches `operate` already; the rest is refused."""
        raise SealedExpression(
            f"{self._sealed().domain} is sealed: the database cannot apply {op.__name__} to it"
        )

    def _is_this_column(self, operand: Any) -> bool:
        """Whether the other side is this very column. A dict keyed by columns
        asks that of a copy it is handed, as the ORM does while it brings
        loaded objects in line with an UPDATE; no content is compared."""
        return isinstance(operand, ColumnElement) and hash(operand) == hash(self.expr)

    def _sealed(self) -> Sealed:
        sealed = self.expr.type
        assert isinstance(sealed, Sealed)
        return sealed

    def _probe(self, wanted: Any) -> ColumnElement[Any]:
        sealed = self._sealed()
        return bindparam(
            None, wanted, unique=True, type_=BlindProbe(sealed.domain, sealed.keyed_by),
        )

    @staticmethod
    def _blind_column(expr: Any) -> ColumnElement[Any]:
        """The blind index beside a sealed column, in the same table, alias
        or subquery."""
        name = expr.type.blind
        table = getattr(expr, "table", None)
        if table is None or name not in table.c:
            raise SealedExpression(
                f"{expr.type.domain} is compared where its blind index {name} was not selected"
            )
        found: ColumnElement[Any] = table.c[name]
        return found


class Sealed(TypeDecorator[Any]):
    """
    A column encrypted by the application.

    Args:
        domain: What the value is, bound into the encryption. Two columns
            whose bytes are copied into each other in SQL share one domain.
        holds: The Python value: text, any JSON value, or bytes
        keyed_by: Sealed with the mail account's key or the person's own
        blind: Name of the BlindIndex column equality lookups use
        compress: Off for content that is compressed already
    """

    impl = LargeBinary
    cache_ok = True
    comparator_factory = SealedComparator  # type: ignore[assignment]

    def __init__(
        self, domain: str, holds: Holds = "text", *, keyed_by: KeyedBy = "account",
        blind: str | None = None, compress: bool = True,
    ) -> None:
        super().__init__()
        self.domain = domain
        self.holds = holds
        self.keyed_by = keyed_by
        self.blind = blind
        self.compress = compress

    def process_bind_param(self, value: Any, dialect: Dialect) -> bytes | None:
        """Seal a value on its way into a statement."""
        if value is None:
            return None
        if self.holds == "text":
            plaintext = value.encode()
        elif self.holds == "json":
            plaintext = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        else:
            plaintext = value
        return writing_key(self.keyed_by).seal(plaintext, self.domain, compress=self.compress)

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        """Open a value read from a row."""
        if value is None:
            return None
        ring = current_ring()
        plaintext = ring.key_with_id(key_id_of(value, self.domain), self.domain).open(
            value, self.domain,
        )
        if self.holds == "text":
            return plaintext.decode()
        return json.loads(plaintext) if self.holds == "json" else plaintext


class BlindIndex(TypeDecorator[Any]):
    """The keyed hash of a sealed column's content. Written from that content;
    read back as the hash, which says only whether two rows hold the same."""

    impl = LargeBinary
    cache_ok = True
    length = BLIND_HASH_LEN

    def __init__(self, domain: str, *, keyed_by: KeyedBy = "account") -> None:
        super().__init__()
        self.domain = domain
        self.keyed_by = keyed_by

    def process_bind_param(self, value: str | bytes | None, dialect: Dialect) -> bytes | None:
        """Hash the content for the account or person being written for."""
        if value is None:
            return None
        return writing_key(self.keyed_by).blind_hash(value, self.domain, self.length)


class HashBytes(TypeDecorator[Any]):
    """A hash somebody else computed: the sync service's `msg_key`, or one
    copied from another row. Stored and compared as the bytes it is."""

    impl = LargeBinary
    cache_ok = True

    def __init__(self, domain: str, *, keyed_by: KeyedBy = "account") -> None:
        super().__init__()
        self.domain = domain
        self.keyed_by = keyed_by


class BlindSet(TypeDecorator[Any]):
    """One blind hash per text of a list, distinct and in byte order, so that
    the database can tell which entry was added or removed. Written from the
    list; read back as the hashes."""

    impl = ARRAY(LargeBinary)
    cache_ok = True

    def __init__(self, domain: str, *, keyed_by: KeyedBy = "account") -> None:
        super().__init__()
        self.domain = domain
        self.keyed_by = keyed_by

    def process_bind_param(
        self, value: Sequence[str] | None, dialect: Dialect,
    ) -> list[bytes] | None:
        """Hash each text for the account or person being written for."""
        if value is None:
            return None
        if not value:
            return []
        key = writing_key(self.keyed_by)
        return sorted({key.blind_hash(text, self.domain) for text in value})


class ContentDigest(BlindIndex):
    """A BlindIndex at full length, beside content whose identity decides
    something that cannot be undone. Two sealed copies of one message differ in
    every byte; their digests are equal."""

    cache_ok = True
    length = DIGEST_LEN


class BlindProbe(TypeDecorator[Any]):
    """The hashes to look for: every wanted text under every key in reach."""

    impl = ARRAY(LargeBinary)
    cache_ok = True

    def __init__(self, domain: str, keyed_by: KeyedBy) -> None:
        super().__init__()
        self.domain = domain
        self.keyed_by = keyed_by

    def process_bind_param(
        self, value: str | Sequence[str] | None, dialect: Dialect,
    ) -> list[bytes] | None:
        """Hash each wanted text under each key."""
        if value is None:
            return None
        wanted = [value] if isinstance(value, str) else [v for v in value if v is not None]
        keys = lookup_keys(self.keyed_by)
        return [key.blind_hash(text, self.domain) for text in wanted for key in keys]


def sealed_columns(table: Any) -> list[Column[Any]]:
    """The sealed columns of a table."""
    return [column for column in table.columns if isinstance(column.type, Sealed)]


def sealed_param(column: Any) -> Any:
    """How a `text()` statement writes a sealed or blind column: a bindparam
    carrying the column's type, named like the column."""
    return bindparam(column.key, type_=column.type)


def opened(statement: TextClause, *columns: Any) -> TextClause:
    """A `text()` query with the sealed columns it returns named, so they come
    back opened. A column the query renamed is passed as `column.label(name)`."""
    return statement.columns(**{column.key: column.type for column in columns})  # type: ignore[return-value]


def stored(column: Any) -> ColumnElement[Any]:
    """The column's bytes as they are stored, for code that opens them itself
    (`open_stored`, `digest_of_stored`) or compares a hash it already holds."""
    return type_coerce(column, LargeBinary)


def open_stored(column: Any, sealed: Any) -> Any:
    """Open stored bytes of `column`, for a thread that takes the opening of
    many rows off the event loop."""
    return column.type.process_result_value(sealed, None)


def content_size(column: Any) -> ColumnElement[int]:
    """SQL: how many bytes the content of a column sealed with
    `compress=False` has, without opening it."""
    assert not column.type.compress
    return func.octet_length(stored(column)) - SEALED_OVERHEAD


def digest_of_stored(column: Any, sealed: bytes) -> bytes:
    """Open stored bytes of `column` and compute the ContentDigest of what is
    in them. CPU-bound in proportion to the size: call it off the event loop."""
    domain = column.type.domain
    key = current_ring().key_with_id(key_id_of(sealed, domain), domain)
    return key.blind_hash(key.open(sealed, domain), domain, DIGEST_LEN)


def blind_set_of(column: str) -> Any:
    """The default of a BlindSet column: the list in the column it stands for,
    empty when that one holds none."""

    def content(context: Any) -> Any:
        return context.get_current_parameters().get(column) or []

    return content


def blind_of_folded(column: str) -> Any:
    """`blind_of` for text that counts as the same whatever its case."""

    def content(context: Any) -> Any:
        value = context.get_current_parameters().get(column)
        return None if value is None else value.lower()

    return content


def blind_of(column: str) -> Any:
    """The default of a blind column: the content of the column it stands for,
    from the row being inserted. A row whose blind column was forgotten looks
    like one without content, and its lookups miss without an error."""

    def content(context: Any) -> Any:
        return context.get_current_parameters().get(column)

    return content
