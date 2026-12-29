"""Answers questions from people's search files, in the search processes."""

from __future__ import annotations

import asyncio
import base64
import logging
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import apsw

from mail_verdict.auth.scope import Scope
from mail_verdict.background.registry import SearchOperation
from mail_verdict.seal.keys import current_ring, when_locked
from mail_verdict.search import meaning, people, words
from mail_verdict.search.file import (
    DAMAGED,
    MODEL,
    OUTDATED,
    VECTORS_PENDING,
    damage_mark,
    file_path,
    meta_of,
    open_file,
    progress_of,
)

if TYPE_CHECKING:
    from mail_verdict.background.registry import Background

logger = logging.getLogger(__name__)

_OPEN_FILES = 32


@dataclass
class _Open:
    """A file kept open. One question at a time uses it."""

    path: Path
    inode: int
    connection: apsw.Connection
    vocabulary: words.Vocabulary = field(default_factory=words.Vocabulary)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def close(self) -> None:
        """Close it once nobody uses it."""
        with self.lock:
            self.connection.close()


Answer = Callable[[_Open, Scope, dict[str, Any]], dict[str, Any]]


class Lookup:
    """The operations of the search processes, and the files they keep open:
    the least recently used is closed first, and a person's own as soon as
    they are locked."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._files: OrderedDict[uuid.UUID, _Open] = OrderedDict()
        self._lock = threading.Lock()
        when_locked(self.close)

    def register(self, background: Background) -> None:
        """Offer every operation."""
        for name, answer in _OPERATIONS.items():
            background.search_operation(name, self.operation(answer))

    def operation(self, answer: Answer) -> SearchOperation:
        """`answer` as an operation: it runs on a thread, and beside what it
        returns stands `state`, how far each account was indexed. Where there
        is no usable file it does not run, and `state` is all there is."""

        async def run(scope: Scope, arguments: dict[str, Any]) -> dict[str, Any]:
            return await asyncio.to_thread(self._run, answer, scope, arguments)

        return run

    def close(self, user_id: uuid.UUID) -> None:
        """Forget a person's file, once whoever is reading it is done."""
        with self._lock:
            held = self._files.pop(user_id, None)
        if held is not None:
            threading.Thread(target=held.close, daemon=True).start()

    def _run(self, answer: Answer, scope: Scope, arguments: dict[str, Any]) -> dict[str, Any]:
        user_id, ring = scope.require_user(), current_ring()
        while True:
            path = file_path(self._directory, user_id, ring)
            try:
                held = self._open(user_id, path)
                with held.lock, held.connection:
                    state = {
                        str(account): [*progress.position, progress.complete]
                        for account, progress in progress_of(held.connection).items()
                    }
                    return {**answer(held, scope, arguments), "state": state}
            except apsw.ConnectionClosedError:
                # Closed before its turn came: the file was made again, others
                # needed the place, or they are locked, which raises above.
                continue
            except apsw.CantOpenError, OUTDATED:
                return {"state": {}}
            except DAMAGED:
                logger.warning("A search file is damaged; it will be made again")
                self.close(user_id)
                with suppress(OSError):
                    damage_mark(path).touch()
                return {"state": {}}

    def _open(self, user_id: uuid.UUID, path: Path) -> _Open:
        try:
            inode = path.stat().st_ino
        except OSError:
            raise apsw.CantOpenError("no search file yet") from None
        with self._lock:
            held = self._files.get(user_id)
            if held is not None and (held.path, held.inode) == (path, inode):
                self._files.move_to_end(user_id)
                return held
        # Changed all locks, or the writer made the file again.
        self.close(user_id)
        held = _Open(path, inode, open_file(path, current_ring(), write=False))
        with self._lock:
            self._files[user_id] = held
            spare = len(self._files) > _OPEN_FILES
            oldest = next(iter(self._files))
        if spare:
            self.close(oldest)
        return held


def _words(held: _Open, scope: Scope, arguments: dict[str, Any]) -> dict[str, Any]:
    read = words.wanted_terms if arguments["terms"] else words.wanted_words
    after = arguments["after"]
    page = words.search(
        held.connection, held.vocabulary, read(arguments["query"]),
        words.Reach.of(arguments, scope.account_ids), fields=arguments["fields"],
        after=uuid.UUID(after) if after else None, limit=arguments["limit"],
    )
    return {
        "hits": [[str(message_id), tier] for message_id, tier in page.hits], "total": page.total,
        "cursor": str(page.cursor) if page.cursor else None,
    }


def _model(held: _Open, _scope: Scope, _arguments: dict[str, Any]) -> dict[str, Any]:
    return {"model": meta_of(held.connection, MODEL)}


def _meaning(held: _Open, scope: Scope, arguments: dict[str, Any]) -> dict[str, Any]:
    if meta_of(held.connection, MODEL) != arguments["model"]:
        # Switched to another model since the text was embedded.
        return {"hits": [], "vectors_pending": True}
    hits = meaning.nearest(
        held.connection, base64.b64decode(arguments["vector"]),
        words.Reach.of(arguments, scope.account_ids), arguments["limit"],
    )
    return {
        "hits": [[str(message_id), alike] for message_id, alike in hits],
        "vectors_pending": meta_of(held.connection, VECTORS_PENDING) is not None,
    }


def _books(scope: Scope, arguments: dict[str, Any]) -> list[uuid.UUID]:
    """The address books named; what they hold of another person's is not in
    this file. A key without contacts reaches none."""
    return [uuid.UUID(b) for b in arguments["books"]] if scope.dav_account_ids else []


def _contacts(held: _Open, scope: Scope, arguments: dict[str, Any]) -> dict[str, Any]:
    after = arguments["after"]
    return people.contacts(
        held.connection, _books(scope, arguments), text=arguments["query"],
        uids=arguments["uids"], category=arguments["category"],
        after=(after[0], uuid.UUID(after[1])) if after else None, limit=arguments["limit"],
    )


def _contacts_with(held: _Open, scope: Scope, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"contacts": people.contacts_with(
        held.connection, _books(scope, arguments), arguments["addresses"],
    )}


def _contact_groups(held: _Open, scope: Scope, arguments: dict[str, Any]) -> dict[str, Any]:
    return people.groups(held.connection, _books(scope, arguments))


def _contact_photos(held: _Open, scope: Scope, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"photos": people.photos(held.connection, _books(scope, arguments))}


def _recent_contacts(held: _Open, scope: Scope, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"contacts": people.recent_contacts(
        held.connection, _books(scope, arguments), list(scope.account_ids), arguments["own"],
        arguments["limit"],
    )}


def _correspondents(held: _Open, scope: Scope, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"people": people.correspondents(
        held.connection, list(scope.account_ids), arguments["query"], arguments["exclude"],
        arguments["limit"],
    )}


def _written_to(held: _Open, scope: Scope, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"addresses": people.written_to(
        held.connection, list(scope.account_ids), arguments["addresses"],
    )}


_OPERATIONS: dict[str, Answer] = {
    "words": _words, "model": _model, "meaning": _meaning, "contacts": _contacts,
    "contacts_with": _contacts_with, "contact_groups": _contact_groups,
    "contact_photos": _contact_photos, "recent_contacts": _recent_contacts,
    "correspondents": _correspondents, "written_to": _written_to,
}
