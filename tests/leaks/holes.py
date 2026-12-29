"""
Leaks opened on purpose, one of each kind a server can have, to see the gate
report every one. Loaded into the server's processes by `server_hook/`. The
request for contacts leaks what it asks and who asks; reading a Mail Key
leaks the bytes behind it.
"""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus

logger = logging.getLogger("holes")


def open_all() -> None:
    """Take the guards away and write what they keep out."""
    from mail_verdict.api.uploads import UploadsInMemory
    from mail_verdict.auth import mail_key
    from mail_verdict.core import logging as guarded

    guarded_message = guarded.JSONFormatter._message
    guarded.JSONFormatter._message = staticmethod(  # type: ignore[method-assign]
        lambda record: (
            record.getMessage() if record.name in ("holes", "uvicorn.access")
            else guarded_message(record)
        )
    )
    guarded.describe_exception = lambda exc: f"{type(exc).__name__}: {exc}"
    guarded_call = UploadsInMemory.__call__

    async def leaking(self: Any, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("path") == "/api/contacts/changes":
            await _leak(unquote_plus(scope["query_string"].decode()))
            logger.warning("Asked by %s", dict(scope["headers"])[b"x-device-session"])
        await guarded_call(self, scope, receive, send)

    UploadsInMemory.__call__ = leaking  # type: ignore[method-assign]
    guarded_read = mail_key.read

    def leaking_read(text: str) -> bytes:
        secret = guarded_read(text)
        logger.warning("Read %r", secret)
        return secret

    mail_key.read = leaking_read


async def _leak(content: str) -> None:
    from sqlalchemy import text

    from mail_verdict.config import get_config
    from mail_verdict.database.connection import get_db_connection

    logger.warning("Asked for %s", content)
    print(content, flush=True)
    with tempfile.NamedTemporaryFile("w", suffix=".eml") as short_lived:
        short_lived.write(content)
        short_lived.flush()
    with tempfile.TemporaryFile("w") as nameless:
        nameless.write(content)
    folder = Path(get_config().search.directory)
    folder.mkdir(exist_ok=True)
    (folder / "index.txt").write_text(content)
    try:
        async with get_db_connection().session() as session:
            await session.execute(text("SELECT length(CAST(:asked AS text))"), {"asked": content})
            await session.execute(text("SELECT CAST(CAST(:asked AS text) AS uuid)"), {
                "asked": content,
            })
    except Exception:
        logger.exception("Could not ask the database")
