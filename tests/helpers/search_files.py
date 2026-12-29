"""
The search files of a pg test, without the processes beside a running server.

`SearchFiles` stands where the web process asks the search processes. It runs
the real writer over the test's database and the real operations over the file
that makes, in this process and with the keys the test holds. Each question
first brings the files up to date, so a test seeds rows and searches. One about
files that lag turns that off (`follows = False`) and calls `writer` itself.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from mail_verdict.api.schemas import SearchRequest, SearchResponse
from mail_verdict.api.search import search_messages
from mail_verdict.auth.scope import Scope
from mail_verdict.background.registry import SearchOperation
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.processes.search import SearchClient
from mail_verdict.seal.errors import PersonLocked
from mail_verdict.seal.keys import ring_for
from mail_verdict.search.file import remove_file
from mail_verdict.search.lookup import _OPERATIONS, Lookup
from mail_verdict.search.writer import SearchFileWriter
from mail_verdict.settings.defaults import SETTING_DEFAULTS, SettingCategory
from mail_verdict.settings.service import SettingsService

TEST_LOCK_KEY = 761_040_900


async def searched(*, scope: Scope, **asked: Any) -> SearchResponse:
    """The text search route, asked with the parts of its body."""
    return await search_messages(SearchRequest(**asked), scope)


class SemanticSettings:
    """The `semantic` settings a test changes in place."""

    def __init__(self) -> None:
        self.semantic: dict[str, Any] = dict(SETTING_DEFAULTS[SettingCategory.SEMANTIC])

    def get(self, _category: str) -> Mapping[str, Any]:
        """As SettingsService.get."""
        return self.semantic


class SearchFiles(SearchClient):
    """A search client that answers here."""

    def __init__(self, db: DatabaseConnection, directory: Path) -> None:
        super().__init__([])
        self.db, self.directory = db, directory
        self.settings = SemanticSettings()
        self.writer = self.new_writer()
        self.follows = True
        lookup = Lookup(directory)
        self._lookup = lookup
        self._answers: dict[str, SearchOperation] = {
            name: lookup.operation(answer) for name, answer in _OPERATIONS.items()
        }

    def new_writer(self) -> SearchFileWriter:
        """Another writer over the same files, as after a restart."""
        return SearchFileWriter(
            self.db, self.directory, TEST_LOCK_KEY, cast(SettingsService, self.settings),
            prune_models=True,
        )

    async def embed_with(self, model: str, before: str | None = None) -> None:
        """Make `model` the configured one, with nobody's files filled yet.
        `before` is the one searches are answered from until it is ready."""
        await self.writer.stop()
        for path in self.directory.glob("*.db"):
            remove_file(path)
        self.settings.semantic |= {"model": model, "active_model": before}
        self.writer = self.new_writer()

    async def ask(self, scope: Scope, operation: str, **arguments: Any) -> Any:
        """As SearchClient.ask, with what crosses the socket turned to JSON."""
        if self.follows:
            await self.writer.settle(scope.account_ids | scope.dav_account_ids)
        user_id = scope.require_user()
        ring = ring_for(user_id, scope.account_ids | scope.dav_account_ids)
        if ring is None:
            raise PersonLocked("locked in this test")
        theirs = replace(scope, keys=ring)
        with theirs.unsealed():
            answer = await self._answers[operation](theirs, json.loads(json.dumps(arguments)))
        return json.loads(json.dumps(answer))
