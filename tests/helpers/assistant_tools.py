"""
Fixtures for the assistant's domain tools: a call context over a scope the
test chooses, and a database stand-in that answers each query with a canned
row, for the few tools whose loaders cannot be replaced.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from mail_verdict.assistant.tools.base import ToolContext
from mail_verdict.auth.scope import Scope


def context(
    accounts: set[uuid.UUID] | None = None, *, db: Any = None,
    timezone: str | None = "Europe/Berlin",
) -> ToolContext:
    """A call context for a person owning exactly these mail accounts."""
    scope = Scope(
        user_id=uuid.uuid4(), is_admin=False, account_ids=frozenset(accounts or set()),
        dav_account_ids=frozenset(),
    )
    return ToolContext(
        db=db, scope=scope, owner_is_admin=False, chat_id=uuid.uuid4(), run_id=uuid.uuid4(),
        timezone=timezone,
    )


class _Result:
    def __init__(self, row: Any) -> None:
        self._row = row

    def one_or_none(self) -> Any:
        return self._row

    def one(self) -> Any:
        return self._row


class _Session:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    async def execute(self, *args: Any, **kwargs: Any) -> _Result:
        return _Result(self._rows.pop(0) if self._rows else None)

    async def scalar(self, *args: Any, **kwargs: Any) -> Any:
        return self._rows.pop(0) if self._rows else None


class FakeDatabase:
    """`session()` yields a session answering each execute, in order, with
    the next canned row (or None once they run out)."""

    def __init__(self, *rows: Any) -> None:
        self.rows = list(rows)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[_Session]:
        yield _Session(self.rows)
