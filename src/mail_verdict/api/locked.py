"""
What a person who is locked gets to hear, whichever way they ask.

Their data is there and only their keys are not, so it is neither an error nor
an empty mailbox: every route answers 423 `{"detail": "locked"}`, and every MCP
tool fails with the same detail, since when, and a sentence for the model.
Clients unlock or wait, and hear `keys.changed` on their event stream when it
is over.

No route or tool does anything for it. `current_scope()` (api/deps.py) refuses
before a route runs, the middleware here before a tool does, and content that
is opened later still, by somebody whose keys went meanwhile, ends here too.

Afterwards the same middleware adds to every tool's answer since when mail and
calendars are still being caught up with (postimap/catching_up.py), so that a
model does not take "nothing found" for the truth.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

from mail_verdict.auth.devices import current_device
from mail_verdict.auth.principal import Principal, current_principal
from mail_verdict.auth.scope import Scope
from mail_verdict.auth.ways_in import get_ways_in
from mail_verdict.database.connection import get_db_connection
from mail_verdict.postimap.catching_up import catching_up_since
from mail_verdict.seal.errors import PersonLocked
from mail_verdict.seal.keys import unlocked

logger = logging.getLogger(__name__)

LOCKED = {"detail": "locked"}
_PAUSED = (
    "Paused: this person's mail, calendar and contacts are locked until one of their devices "
    "or their key unlocks them. Nothing is lost and nothing was done. Try again later."
)
_CUT_SHORT = (
    "Paused: this person was locked while this call was at work. Whether the change was made "
    "is not known. Look before making it again, once they are unlocked."
)
_CATCHING_UP = (
    "Mail, calendars and contacts are complete only up to catching_up_since and are being "
    "caught up with. What seems to be missing may still arrive: say so rather than concluding "
    "that it does not exist."
)


def answer_locked(app: FastAPI) -> None:
    """Have an app answer 423 wherever a route meets a locked person."""

    @app.exception_handler(PersonLocked)
    async def _locked(_request: Request, _error: PersonLocked) -> JSONResponse:
        return JSONResponse(LOCKED, status_code=423)


class LockedMiddleware(Middleware):
    """Has every MCP tool of a locked person fail the same way, and every
    answer say when it may be incomplete. `server` is asked whether a tool
    changes anything."""

    def __init__(self, server: Any) -> None:
        self._server = server

    async def on_call_tool(
        self, context: MiddlewareContext[Any], call_next: Any,
    ) -> ToolResult:
        """Refuse before the tool runs, and translate a lock met inside it."""
        principal = current_principal()
        device = current_device()
        if principal is not None and (
            unlocked().vault_of(principal.user_id) is None
            or (device is not None and not device.confirmed)
        ):
            raise _paused(principal, _PAUSED)
        try:
            result: ToolResult = await call_next(context)
        except (PersonLocked, ToolError) as error:
            if isinstance(error, PersonLocked) or isinstance(error.__cause__, PersonLocked):
                reads = await self._only_reads(context.message.name)
                raise _paused(principal, _PAUSED if reads else _CUT_SHORT) from None
            raise
        return result if principal is None else await _with_gap(principal, result)

    async def _only_reads(self, name: str) -> bool:
        tool = await self._server.get_tool(name)
        return bool(tool and tool.annotations and tool.annotations.read_only_hint)


def _paused(principal: Principal | None, message: str) -> ToolError:
    since = None if principal is None else _locked_since(principal)
    return ToolError(json.dumps(LOCKED | {
        "message": message, **({"locked_since": since} if since else {}),
    }))


def _locked_since(principal: Principal) -> str | None:
    try:
        since = get_ways_in().locked_since(principal.user_id)
    except RuntimeError:  # a process without a keeper, as in most tests
        return None
    return since.isoformat() if since else None


async def _with_gap(principal: Principal, result: ToolResult) -> ToolResult:
    """The answer, saying since when it may be incomplete if it may. A tool
    that has done its work is answered whatever becomes of this."""
    try:
        db = get_db_connection()
        since = await catching_up_since(db, await Scope.for_principal(db, principal))
    except Exception:
        logger.exception("Could not tell whether an answer is complete")
        return result
    if since is None:
        return result
    note = {"catching_up_since": since.isoformat()}
    said = TextContent(type="text", text=json.dumps(note | {"message": _CATCHING_UP}))
    structured = result.structured_content
    return ToolResult(
        content=[*result.content, said],
        structured_content=None if structured is None else {**structured, **note},
        meta=result.meta, is_error=result.is_error,
    )
