"""
Keeps ciphertext from passing for content.

A `text()` query that forgets to name a sealed column (`types.opened`) gets
the stored bytes back. Nothing about bytes is wrong to Python: they are true,
they concatenate, an f-string prints them, and written into an unsealed bytea
column they arrive as somebody's message. So every connection hands sealed
values out as `SealedBytes`, which can be opened and nothing else: turning
one into text raises, and so does sending one back to the database.
"""

from __future__ import annotations

from typing import Any, NoReturn

from sqlalchemy import Engine, event

from mail_verdict.seal.codec import MAGIC
from mail_verdict.seal.errors import SealedExpression


class SealedBytes(bytes):
    """A sealed value as it came from the database."""

    def _refuse(self, *_args: object, **_kwargs: object) -> NoReturn:
        raise SealedExpression("a sealed value was used as if it were content")

    __str__ = __format__ = decode = hex = __add__ = __radd__ = _refuse

    def __repr__(self) -> str:
        return f"<sealed, {len(self)} bytes>"


def guard_connections(engine: Engine) -> None:
    """Hand out and take back bytea through SealedBytes on every connection
    this engine opens."""

    @event.listens_for(engine, "connect")
    def _install(dbapi_connection: Any, _record: Any) -> None:
        dbapi_connection.run_async(_set_codec)


async def _set_codec(connection: Any) -> None:
    await connection.set_type_codec(
        "bytea", schema="pg_catalog", format="binary", encoder=_encode, decoder=_decode,
    )


def _decode(value: bytes) -> bytes:
    return SealedBytes(value) if value[:len(MAGIC)] == MAGIC else value


def _encode(value: Any) -> bytes:
    if isinstance(value, SealedBytes):
        raise SealedExpression("a sealed value was written back without being opened")
    return bytes(value)
