"""
Asking the search processes, and answering there.

The web process asks over a socket file, one connection per question, a length
and JSON each way. A person's questions go to the same process as long as it is
not busy, so that their file stays open in one place. What can be asked is what
areas registered with `Background.search_operation`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import struct
import time
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from mail_verdict.auth.scope import Scope
from mail_verdict.seal.errors import PersonLocked
from mail_verdict.seal.keys import ring_for

if TYPE_CHECKING:
    from mail_verdict.background.registry import SearchOperation

logger = logging.getLogger(__name__)

_LENGTH = struct.Struct("!I")
_BUSY = 2
_PATIENCE_SECONDS = 15.0
# The server answers requests a moment before its search processes listen, and
# one that ended is back after about as long.
_STARTING_SECONDS = 10.0
_LOOK_AGAIN_SECONDS = 0.1


class SearchUnavailable(Exception):
    """No search process answered. They are started again by themselves."""


async def _send(writer: asyncio.StreamWriter, message: Any) -> None:
    body = json.dumps(message, separators=(",", ":")).encode()
    writer.write(_LENGTH.pack(len(body)) + body)
    await writer.drain()


async def _receive(reader: asyncio.StreamReader) -> Any:
    (length,) = _LENGTH.unpack(await reader.readexactly(_LENGTH.size))
    return json.loads(await reader.readexactly(length))


class SearchServer:
    """The answering side, in a search process."""

    def __init__(self, operations: Mapping[str, SearchOperation], path: str) -> None:
        self._operations, self._path = operations, path
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        """Listen on the socket file."""
        self._server = await asyncio.start_unix_server(self._answer, self._path)

    async def stop(self) -> None:
        """Stop listening."""
        if self._server is not None:
            self._server.close()

    async def _answer(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            try:
                await _send(writer, await self._result(await _receive(reader)))
            finally:
                writer.close()

    async def _result(self, question: dict[str, Any]) -> dict[str, Any]:
        user_id = uuid.UUID(question["user_id"])
        accounts, dav_accounts = (
            frozenset(uuid.UUID(a) for a in question[name])
            for name in ("account_ids", "dav_account_ids")
        )
        # The asker's reach as the web process determined it: the scope of an
        # access key stays as narrow here.
        scope = Scope(
            user_id=user_id, is_admin=False, account_ids=accounts,
            dav_account_ids=dav_accounts, keys=ring_for(user_id, accounts | dav_accounts),
        )
        try:
            with scope.unsealed():
                answer = await self._operations[question["operation"]](
                    scope, question["arguments"],
                )
            return {"answer": answer}
        except PersonLocked:
            return {"error": "locked"}
        except Exception:
            logger.exception("A search failed", extra={"operation": question["operation"]})
            return {"error": "failed"}


class SearchClient:
    """The asking side, in the web process."""

    def __init__(self, paths: list[str]) -> None:
        self._paths = paths
        self._asked = [0] * len(paths)

    async def ask(self, scope: Scope, operation: str, **arguments: Any) -> Any:
        """
        Have a search process answer.

        Args:
            scope: Who asks, and which accounts they reach
            operation: A name registered with `search_operation`
            arguments: What it is given, as JSON values

        Raises:
            PersonLocked: The search process has no keys of theirs
            SearchUnavailable: No search process answered
        """
        user_id = scope.require_user()
        home = user_id.int % len(self._paths)
        order = sorted(
            range(len(self._paths)),
            key=lambda i: (self._asked[i] // _BUSY, i != home),
        )
        question = {
            "user_id": str(user_id), "account_ids": [str(a) for a in scope.account_ids],
            "dav_account_ids": [str(a) for a in scope.dav_account_ids],
            "operation": operation, "arguments": arguments,
        }
        started = time.monotonic()
        while True:
            reply, listening = await self._first_answer(order, question)
            if reply is not None:
                return reply["answer"]
            if listening or time.monotonic() - started > _STARTING_SECONDS:
                raise SearchUnavailable("no search process answered")
            await asyncio.sleep(_LOOK_AGAIN_SECONDS)

    async def _first_answer(
        self, order: list[int], question: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, bool]:
        """What the first process that can answer replies, None if none does,
        and whether any was listening."""
        listening = False
        for index in order:
            self._asked[index] += 1
            try:
                async with asyncio.timeout(_PATIENCE_SECONDS):
                    reader, writer = await asyncio.open_unix_connection(self._paths[index])
                    try:
                        await _send(writer, question)
                        reply = await _receive(reader)
                    finally:
                        writer.close()
            except FileNotFoundError, ConnectionRefusedError:
                continue
            except OSError, asyncio.IncompleteReadError, TimeoutError:
                listening = True
                continue
            finally:
                self._asked[index] -= 1
            if reply.get("error") == "locked":
                raise PersonLocked("the search process has no keys of this person")
            listening = True
            if "error" not in reply:
                return reply, True
        return None, listening


_client: SearchClient | None = None


def set_search_client(client: SearchClient | None) -> None:
    """Configure how searches are asked."""
    global _client
    _client = client


async def ask(scope: Scope, operation: str, **arguments: Any) -> Any:
    """`SearchClient.ask` of the running server."""
    if _client is None:
        raise SearchUnavailable("the search processes are not running")
    return await _client.ask(scope, operation, **arguments)
