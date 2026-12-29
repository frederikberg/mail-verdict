"""Answers searches from a person's file, in the search processes."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import apsw

from mail_verdict.auth.scope import Scope
from mail_verdict.seal.keys import current_ring
from mail_verdict.search.file import file_path, open_file, progress_of

_LIMIT = 50


class Lookup:
    """The operations of the search processes."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    async def words(self, scope: Scope, arguments: dict[str, Any]) -> dict[str, Any]:
        """
        The messages whose subject or sender has every word asked for, or a
        word beginning with it.

        Args:
            scope: Whose mail, and which accounts
            arguments: `query`, the text typed

        Returns:
            `ids` of messages, and `catching_up`: the file is not complete yet,
            so older mail can be missing
        """
        terms = " ".join(
            '"{}"*'.format(word.replace('"', '""')) for word in arguments["query"].split()
        )
        if not terms:
            return {"ids": [], "catching_up": False}
        path = file_path(self._directory, scope.require_user(), current_ring())
        accounts = [str(account) for account in scope.account_ids]
        return await asyncio.to_thread(self._words, path, terms, accounts)

    def _words(self, path: Path, terms: str, accounts: Iterable[str]) -> dict[str, Any]:
        try:
            opened = open_file(path, current_ring(), write=False)
        except apsw.CantOpenError, apsw.NotADBError, apsw.SQLError:
            # Not written yet.
            return {"ids": [], "catching_up": True}
        with contextlib.closing(opened) as connection:
            wanted = set(accounts)
            found = connection.execute(
                "SELECT m.id, m.account FROM words JOIN message m ON m.doc = words.rowid "
                "WHERE words MATCH ? ORDER BY m.doc DESC", (terms,),
            )
            ids = [message_id for message_id, account in found if account in wanted][:_LIMIT]
            states = [progress_of(connection, uuid.UUID(account)) for account in wanted]
        return {
            "ids": ids,
            "catching_up": any(state is None or not state.complete for state in states),
        }
