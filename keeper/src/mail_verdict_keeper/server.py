"""The keeper as a service.

Usage: python -m mail_verdict_keeper.server

Environment, all required (the image sets what does not depend on the install):
  KEEPER_PORT          where this copy listens
  KEEPER_COPIES        how many copies the install runs
  KEEPER_PEERS         host:port names behind which all copies are found, comma separated; a name
                       may list several addresses. Empty with one copy
  KEEPER_PULL_SECONDS  how often copies compare what they hold
  KEEPER_TRIPWIRE      "on" exits when a foreign process appears in the container; "off"
  KEEPER_GATE          "secrets": KEEPER_SECRETS is a folder with one secret file per role
                       "kubernetes": KEEPER_SHAPES names the ConfigMaps of expected pods, comma
                       separated, KEEPER_AUDIENCE the audience of callers' tokens, KEEPER_TOKEN
                       the file with this copy's own such token

Answers are JSON. 200; 400 malformed; 401 caller not proven; 403 not for this role; 409 version
outdated, read the database again; 421 the secret was sealed to another copy; 422 does not open;
423 locked; 503 this copy cannot answer now, ask another one.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable, MutableMapping
from pathlib import Path
from typing import Any

import uvicorn
from cryptography.exceptions import InvalidTag

from mail_verdict_keeper.gate import Caller, Gate, RefusedError, SharedSecretGate, UnavailableError
from mail_verdict_keeper.keeper import AnswerError, Body, Keeper
from mail_verdict_keeper.kube import RECIPIENT_PATH, Api, KubernetesGate
from mail_verdict_keeper.memory import harden
from mail_verdict_keeper.notice import say
from mail_verdict_keeper.sealing import b64
from mail_verdict_keeper.store import OutdatedError
from mail_verdict_keeper.tripwire import Tripwire

MAX_BODY = 1_000_000

Handler = Callable[[Caller, Body], Awaitable[Body]]
Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]


class Application:
    """The ASGI application of one copy: every request behind the gate."""

    def __init__(self, keeper: Keeper, tripwire: Tripwire | None = None) -> None:
        """`tripwire` is watched for as long as the application runs."""
        self.keeper, self._tripwire = keeper, tripwire
        self._tasks: list[asyncio.Task[None]] = []
        self._handlers: dict[str, Handler] = {
            "/peer/pull": keeper.peer_pull,
            "/peer/nudge": keeper.peer_nudge,
            "/transport": keeper.transport_key,
            "/create": keeper.create,
            "/unlock": keeper.unlock,
            "/drill": keeper.drill,
            "/openers/add": keeper.add_opener,
            "/keys": keeper.keys,
            "/keys/new": keeper.new_keys,
            "/change": keeper.change,
            "/check": keeper.check,
            "/tags/check": keeper.check_tags,
            "/state": keeper.state,
        }

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """One ASGI event stream."""
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
        elif scope["type"] == "http":
            status, body, headers = await self._answer(scope, receive)
            head = [(b"content-type", b"application/json")]
            head += [(name.encode(), value.encode()) for name, value in headers.items()]
            await send({"type": "http.response.start", "status": status, "headers": head})
            await send({"type": "http.response.body", "body": body})

    async def _lifespan(self, receive: Receive, send: Send) -> None:
        """Fill in the background while already answering; watch the tripwire."""
        while True:
            event = await receive()
            if event["type"] == "lifespan.startup":
                self._tasks.append(asyncio.create_task(self.keeper.keep_filled()))
                if self._tripwire:
                    self._tasks.append(asyncio.create_task(self._tripwire.watch()))
                await send({"type": "lifespan.startup.complete"})
            else:
                for task in self._tasks:
                    task.cancel()
                await send({"type": "lifespan.shutdown.complete"})
                return

    async def _answer(self, scope: Scope, receive: Receive) -> tuple[int, bytes, dict[str, str]]:
        """Status, body and headers for one request."""
        path, method = scope["path"], scope["method"]
        if method == "GET" and path == "/ready":
            # For the platform: ready once filled, so that a rolling update waits for the hand-over.
            return (200 if self.keeper.filled else 503), b"{}", {}
        if method == "GET" and path == RECIPIENT_PATH:
            return 200, b64(self.keeper.recipient.public).encode(), {}
        handler = self._handlers.get(path)
        if handler is None or method != "POST":
            return 404, b"{}", {}
        raw = b""
        while True:
            event = await receive()
            raw += event.get("body", b"")
            if len(raw) > MAX_BODY:
                return 413, b"{}", {}
            if not event.get("more_body"):
                break
        headers = {
            name.decode("latin-1"): value.decode("latin-1") for name, value in scope["headers"]
        }
        remote = scope["client"][0] if scope.get("client") else ""
        gate = self.keeper.gate
        try:
            caller = await gate.caller(path, headers, raw, remote)
        except RefusedError:
            return 401, b"{}", {}
        except UnavailableError:
            return 503, b'{"state":"callers cannot be checked"}', {}
        status, body = await self._handle(handler, caller, path, raw)
        reply = json.dumps(body, separators=(",", ":")).encode()
        return status, reply, gate.sign_reply(caller, raw, str(status).encode() + reply)

    async def _handle(
        self, handler: Handler, caller: Caller, path: str, raw: bytes
    ) -> tuple[int, Body]:
        """Run one request and turn what goes wrong into its answer."""
        try:
            if not path.startswith("/peer/"):
                await self.keeper.awake()
            return 200, await handler(caller, json.loads(raw))
        except AnswerError as error:
            return error.status, {"state": error.state}
        except OutdatedError:
            return 409, {"state": "outdated"}
        except InvalidTag:
            return 422, {"state": "does not open"}
        except RefusedError as error:
            return 403, {"state": str(error)}
        except MemoryError:
            say("the secret region is full: a request was turned away")
            return 503, {"state": "no room"}
        except KeyError, TypeError, ValueError, IndexError, AttributeError:
            return 400, {"state": "malformed"}


def gate_from_environment() -> Gate:
    """The gate KEEPER_GATE names."""
    kind = os.environ["KEEPER_GATE"]
    if kind == "secrets":
        return SharedSecretGate(Path(os.environ["KEEPER_SECRETS"]), "keeper")
    if kind == "kubernetes":
        return KubernetesGate(
            Api.in_cluster(),
            [name for name in os.environ["KEEPER_SHAPES"].split(",") if name],
            os.environ["KEEPER_AUDIENCE"],
            Path(os.environ["KEEPER_TOKEN"]),
        )
    raise ValueError(f"KEEPER_GATE is '{kind}', not 'secrets' or 'kubernetes'")


def main() -> None:
    """Start one copy."""
    harden()
    port, copies = int(os.environ["KEEPER_PORT"]), int(os.environ["KEEPER_COPIES"])
    peers = [name for name in os.environ["KEEPER_PEERS"].split(",") if name]
    if copies < 1 or (copies > 1) != bool(peers):
        raise ValueError(
            "KEEPER_PEERS names the copies when there are several, and is empty for one"
        )
    switch = {"on": True, "off": False}[os.environ["KEEPER_TRIPWIRE"]]
    keeper = Keeper(
        gate_from_environment(), peers, copies, port, float(os.environ["KEEPER_PULL_SECONDS"])
    )
    # Looked at only now: making the secret region started a process of the keeper's own.
    tripwire = Tripwire() if switch else None
    say(
        f"keeper {keeper.boot} up: {copies} copies, keys in {keeper.arena.kind}, "
        f"tripwire {'on' if switch else 'off'}"
    )
    uvicorn.run(
        Application(keeper, tripwire),
        host="0.0.0.0",
        port=port,
        access_log=False,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
