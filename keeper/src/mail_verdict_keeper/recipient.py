"""The key pair that keys for this process are sealed to.

On Kubernetes a keeper seals keys only to the public key a pod shows at its own address, so a
process that asks for keys there also runs `serve`. With a shared secret the request's MAC
vouches for the key and nothing listens.
"""

from __future__ import annotations

import asyncio

from mail_verdict_keeper import sealing
from mail_verdict_keeper.memory import Arena, Secret

_REQUEST_LIMIT = 4096


class Recipient:
    """One key pair per run of the process, private half in secret memory."""

    def __init__(self, arena: Arena, port: int = 0) -> None:
        """`port` is where `serve` listens; it travels in every request for keys."""
        self._arena, self.port = arena, port
        self._pair = sealing.random_pair(arena)
        self.public = sealing.public_half(self._pair)

    def open(self, sealed: bytes, info: bytes) -> Secret:
        """Open what a keeper sealed to this process; InvalidTag when it was not."""
        return sealing.unseal(self._arena, sealed, self._pair, info)

    async def serve(self, host: str = "0.0.0.0") -> asyncio.Server:
        """Answer every HTTP request on the port with the public half, in base64."""
        body = sealing.b64(self.public).encode()
        head = f"HTTP/1.1 200 OK\r\ncontent-length: {len(body)}\r\nconnection: close\r\n\r\n"

        async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            """One connection: wait for the end of the request head, reply, close."""
            try:
                async with asyncio.timeout(2):
                    await reader.readuntil(b"\r\n\r\n")
                writer.write(head.encode() + body)
                await writer.drain()
            except asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError, TimeoutError:
                pass
            finally:
                writer.close()

        return await asyncio.start_server(answer, host, self.port, limit=_REQUEST_LIMIT)
