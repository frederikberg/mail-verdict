"""One request to one copy, and finding the copies. Used by copies and by callers."""

from __future__ import annotations

import asyncio
import json
import socket
from typing import Any, cast

import httpx

from mail_verdict_keeper.gate import ClientGate, RefusedError

PATIENCE = httpx.Timeout(4.0, connect=1.0)
"""For callers. Longer than NUDGE: a copy answers an unlock only after it has nudged the others."""
NUDGE = httpx.Timeout(1.0, connect=0.5)
"""For copies: what a frozen copy may cost an unlock."""


def url(host: str, port: int | str, path: str) -> str:
    """A plain-HTTP URL for an address, IPv6 included."""
    return f"http://[{host}]:{port}{path}" if ":" in host else f"http://{host}:{port}{path}"


async def addresses(names: list[str]) -> list[tuple[str, int]]:
    """Every (host, port) behind the given host:port names.

    One name may stand for all copies, as a headless Service or a network alias lists them.
    """
    loop = asyncio.get_running_loop()
    found: set[tuple[str, int]] = set()
    for name in names:
        host, port = name.rsplit(":", 1)
        try:
            infos = await loop.getaddrinfo(host.strip("[]"), int(port), type=socket.SOCK_STREAM)
        except socket.gaierror:
            continue
        found |= {(cast(str, info[4][0]), int(port)) for info in infos}
    return sorted(found)


async def ask(
    http: httpx.AsyncClient,
    gate: ClientGate,
    address: tuple[str, int],
    path: str,
    body: dict[str, Any],
    timeout: httpx.Timeout = PATIENCE,
) -> tuple[int, dict[str, Any]]:
    """The status and the JSON answer of one copy.

    Raises httpx.HTTPError when nobody answers and RefusedError when the copy does not accept
    this caller or the reply is forged.
    """
    raw = json.dumps(body, separators=(",", ":")).encode()
    reply = await http.post(
        url(*address, path), content=raw, headers=gate.sign_request(path, raw), timeout=timeout
    )
    if reply.status_code == 401:
        raise RefusedError(f"{address[0]} does not accept this caller")
    gate.check_reply(dict(reply.headers), raw, str(reply.status_code).encode() + reply.content)
    try:
        answer = reply.json()
    except ValueError as error:
        raise RefusedError(f"{address[0]} did not answer as a keeper") from error
    return reply.status_code, answer
