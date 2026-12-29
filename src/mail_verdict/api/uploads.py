"""
Uploads stay in memory.

Starlette moves an uploaded file above 1 MB into a temporary file, which is
somebody's attachment in plain on the server's disk. Here every accepted form
is held in memory instead, and one larger than any route takes is refused
before or while it arrives, so memory is bounded by the configured limits.
"""

from __future__ import annotations

from starlette.datastructures import Headers
from starlette.formparsers import MultiPartParser
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mail_verdict.config.loader import InfraConfig

# The other fields of a form, and what its parts are wrapped in.
_BESIDE_THE_FILES = 2 * 1024 * 1024


class _TooLarge(Exception):
    """More arrived than any route takes."""


class UploadsInMemory:
    """Refuses a form that is too large, and keeps the rest off the disk."""

    def __init__(self, app: ASGIApp, config: InfraConfig) -> None:
        """
        Args:
            app: The application the forms are for
            config: Its limits for uploaded files
        """
        self._app = app
        self._limit = _BESIDE_THE_FILES + max(
            config.outbox.max_attachments_total_bytes,
            config.order_files.max_file_bytes,
            config.assistant.max_attachment_bytes,
        )
        MultiPartParser.spool_max_size = self._limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass a request on, counting what arrives when it is a form."""
        headers = Headers(scope=scope) if scope["type"] == "http" else Headers()
        if not headers.get("content-type", "").startswith("multipart/form-data"):
            await self._app(scope, receive, send)
            return
        too_large = JSONResponse({"detail": "The upload is too large"}, status_code=413)
        declared = headers.get("content-length", "")
        if declared.isdecimal() and int(declared) > self._limit:
            await too_large(scope, receive, send)
            return
        arrived = 0

        async def counted() -> Message:
            nonlocal arrived
            message = await receive()
            arrived += len(message.get("body", b""))
            if arrived > self._limit:
                raise _TooLarge
            return message

        try:
            await self._app(scope, counted, send)
        except _TooLarge:
            await too_large(scope, receive, send)
