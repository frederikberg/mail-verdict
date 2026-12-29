"""
Finds statements that ask the database to compute on a sealed column.

`Sealed`'s comparator refuses operators where a statement is written. Nothing
in SQLAlchemy lets a type refuse to be a function argument, a sort or group
key, a member of a row value, or a deduplicated column, and Postgres accepts
most of those on bytea: `sha256(body)`, `DISTINCT ON (message_id)`, `UNION`.
The answer is then wrong and nothing says so.

`offences` lists such uses in one Core or ORM statement. Walking a statement
costs more than most queries, so this is a listener for the test suite
(`watch`), not for production. `text()` cannot be inspected this way.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from sqlalchemy import Engine, event
from sqlalchemy.dialects.postgresql.ext import DistinctOnClause
from sqlalchemy.sql import operators, visitors
from sqlalchemy.sql.dml import Insert, Update
from sqlalchemy.sql.elements import (
    BinaryExpression,
    BindParameter,
    ClauseList,
    ColumnElement,
    Grouping,
    Label,
    TypeCoerce,
)
from sqlalchemy.sql.functions import Function, count
from sqlalchemy.sql.selectable import CompoundSelect, ScalarSelect, Select

from mail_verdict.seal.types import Sealed

# Wrapping a column in one of these computes nothing on it.
_TRANSPARENT = (Label, Grouping, TypeCoerce, BindParameter, ScalarSelect, count)
_DEDUPLICATING = ("UNION", "EXCEPT", "EXCEPT ALL", "INTERSECT", "INTERSECT ALL")


def offences(statement: Any) -> list[str]:
    """Every use of a sealed column the database would answer wrongly."""
    return sorted(set(_walk(statement)))


def watch(engine: Engine, report: Callable[[str, Any], None]) -> None:
    """Call `report(offence, statement)` for each offence of each statement
    the engine is about to execute."""

    @event.listens_for(engine, "before_execute")
    def _inspect(
        _conn: Any, statement: Any, _multiparams: Any, _params: Any, _options: Any,
    ) -> None:
        for offence in offences(statement):
            report(offence, statement)


def _walk(statement: Any) -> Iterator[str]:
    for node in visitors.iterate(statement):
        if isinstance(node, Select):
            for clause, columns in (
                ("ORDER BY", node._order_by_clauses),
                ("GROUP BY", node._group_by_clauses),
                ("DISTINCT ON", node._distinct_on),
            ):
                yield from (f"{clause} {name}" for name in _sealed_among(columns))
            on_some = node._distinct_on or any(
                isinstance(child, DistinctOnClause) for child in node.get_children()
            )
            if node._distinct and not on_some:
                yield from (f"DISTINCT {name}" for name in _sealed_among(node.selected_columns))
        elif isinstance(node, DistinctOnClause):
            yield from (f"DISTINCT ON {name}" for name in _sealed_among(node.get_children()))
        elif isinstance(node, CompoundSelect):
            keyword = str(node.keyword.value)
            if keyword in _DEDUPLICATING:
                yield from (f"{keyword} {name}" for name in _sealed_among(node.selected_columns))
        elif isinstance(node, (Insert, Update)):
            continue
        elif isinstance(node, Function) and node.name == "octet_length":
            # Says how long the stored bytes are, which is what it is used for.
            continue
        elif isinstance(node, ColumnElement) and not isinstance(node, _TRANSPARENT):
            if isinstance(node, BinaryExpression) and node.operator in (
                operators.is_, operators.is_not,
            ):
                continue
            name = getattr(node, "name", None) or type(node).__name__
            yield from (f"{name}({column})" for column in _sealed_among(_operands(node)))


def _operands(node: Any) -> Iterator[Any]:
    """A node's direct operands, through the lists and parentheses SQLAlchemy
    puts in between."""
    for child in node.get_children():
        if isinstance(child, (ClauseList, Grouping)):
            yield from _operands(child)
        elif isinstance(child, ColumnElement):
            yield child


def _sealed_among(columns: Any) -> Iterator[str]:
    for column in columns:
        while isinstance(column, (Label, Grouping, TypeCoerce)):
            column = column.clause if isinstance(column, TypeCoerce) else column.element
        kind = getattr(column, "type", None)
        if isinstance(kind, Sealed) and not isinstance(column, BindParameter):
            yield kind.domain
