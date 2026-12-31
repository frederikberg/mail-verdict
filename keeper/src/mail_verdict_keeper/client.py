"""What the app and the sync service use to talk to the copies.

A caller passes the version it has just read from the database's primary, never one it remembers,
and repeats every person's version to every copy with `tell` every few seconds and right after a
copy starts: that is how a copy that missed a key change drops the old key.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from mail_verdict_keeper import sealing
from mail_verdict_keeper.gate import ClientGate, RefusedError
from mail_verdict_keeper.memory import Arena, Secret
from mail_verdict_keeper.recipient import Recipient
from mail_verdict_keeper.sealing import KEY, b64, unb64
from mail_verdict_keeper.store import OutdatedError, Version
from mail_verdict_keeper.wire import addresses, ask

FILLING_PATIENCE = 6.0
FILLING_PAUSE = 0.2

Body = dict[str, Any]

__all__ = [
    "KeeperClient",
    "LockedError",
    "OutdatedError",
    "RefusedError",
    "RejectedError",
    "UnreachableError",
    "Version",
    "seal_secret",
]


class LockedError(Exception):
    """Every copy that answered says the person is locked."""


class UnreachableError(Exception):
    """No copy could answer: none reachable, or none able to check this caller right now."""


class RejectedError(Exception):
    """The request itself was not accepted; `status` and the text say why."""

    def __init__(self, status: int, state: str) -> None:
        """`state` is the keeper's own word for it."""
        super().__init__(f"{status} {state}")
        self.status, self.state = status, state


def seal_secret(arena: Arena, transport: Body, person: str, opener: str, secret: bytes) -> Body:
    """Seal a way in's secret to the copy whose `transport` answer this is.

    For secrets that reach the server unsealed: a browser's cookie, an agent key, a Mail Key.
    Phones seal theirs themselves. The result is merged into the body of a request.
    """
    with arena.scratch(len(secret)) as plain:
        plain.view[:] = secret
        info = sealing.secret_info(person, opener)
        sealed = sealing.seal(plain, unb64(transport["hybrid"]), info)
    return {"copy": transport["copy"], "secret": b64(sealed), "classic": False}


class KeeperClient:
    """Asks one copy after the other until one can answer."""

    def __init__(self, gate: ClientGate, names: list[str], arena: Arena, recipient: Recipient):
        """`names` are host:port names, one of which may stand for all copies.

        Keys arrive sealed to `recipient` and are opened into `arena`.
        """
        self.gate, self.names, self.arena, self.recipient = gate, names, arena, recipient
        self.http = httpx.AsyncClient()
        self._last_good: tuple[str, int] | None = None
        self._newest: dict[str, int] = {}

    def _not_set_back(self, person: str, version: Version) -> None:
        """Refuse a generation below one this process has read: the database was set back."""
        if version.generation < self._newest.get(person, 0):
            raise OutdatedError
        self._newest[person] = version.generation

    async def call(self, path: str, body: Body) -> Body:
        """The first useful answer of any copy.

        "Locked" needs every copy that answered to say so, and none of them still being filled.
        """
        waited = 0.0
        while True:
            states: set[int] = set()
            found = await addresses(self.names)
            for address in sorted(found, key=lambda a: a != self._last_good):
                try:
                    status, reply = await ask(self.http, self.gate, address, path, body)
                except httpx.HTTPError:
                    continue
                self._last_good = address
                if status == 200:
                    return reply
                if status == 409:
                    raise OutdatedError
                if status not in (421, 423, 503):
                    raise RejectedError(status, str(reply.get("state")))
                states.add(status)
            if 503 in states and waited < FILLING_PATIENCE:
                waited += FILLING_PAUSE
                await asyncio.sleep(FILLING_PAUSE)
                continue
            if 421 in states:
                raise RejectedError(421, "the copy this secret was sealed to is gone")
            raise LockedError if 423 in states else UnreachableError

    async def request(self, path: str, person: str, version: Version, **fields: Any) -> Body:
        """One request about a person under the version just read from the database."""
        self._not_set_back(person, version)
        return await self.call(path, {"person": person, **version._asdict(), **fields})

    async def transport(self, copy: str | None = None) -> Body:
        """A copy's transport key, for a device or `seal_secret` to seal a secret to.

        With `copy`, the key of that copy and no other: two secrets that travel in one request
        are sealed to the same one.
        """
        if copy is None:
            return await self.call("/transport", {})
        for address in await addresses(self.names):
            try:
                status, reply = await ask(self.http, self.gate, address, "/transport", {})
            except httpx.HTTPError:
                continue
            if status == 200 and reply["copy"] == copy:
                return reply
        raise RejectedError(421, "the copy this secret was sealed to is gone")

    async def keys(self, person: str, version: Version, wrapped: list[Body]) -> list[Secret]:
        """A person's account or data keys, in this process's own secret memory, in order."""
        public, port = b64(self.recipient.public), self.recipient.port
        reply = await self.request(
            "/keys", person, version, public=public, port=port, wrapped=wrapped
        )
        if json.loads(reply["keys"]) != [person, [[item["kind"], item["id"]] for item in wrapped]]:
            raise RefusedError("answer for another question")
        if not wrapped:
            return []
        info = sealing.handover_info(reply["keys"])
        with self.recipient.open(unb64(reply["sealed"]), info).dropping() as plain:
            keys = [self.arena.take(KEY) for _ in wrapped]
            for index, key in enumerate(keys):
                key.view[:] = plain.view[index * KEY : (index + 1) * KEY]
            return keys

    async def tell(self, persons: dict[str, Version]) -> dict[tuple[str, int], Body]:
        """Send the database's versions to every copy; the answers of those that were reached.

        Each answer says who is unlocked at that copy and whether the copy is filled. A person
        whose version was set back is left out, so nobody is told the older one and no answer
        names them; everybody else goes on.
        """
        persons = {p: v for p, v in persons.items() if v.generation >= self._newest.get(p, 0)}
        self._newest |= {person: version.generation for person, version in persons.items()}

        async def one(address: tuple[str, int]) -> tuple[tuple[str, int], Body] | None:
            """One copy."""
            try:
                status, reply = await ask(
                    self.http, self.gate, address, "/state", {"persons": persons}
                )
            except httpx.HTTPError, RefusedError:
                return None
            return (address, reply) if status == 200 else None

        answers = await asyncio.gather(*(one(a) for a in await addresses(self.names)))
        return dict(answer for answer in answers if answer)
