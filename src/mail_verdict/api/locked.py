"""
What a person who is locked gets to hear, whichever way they ask.

Their data is there and only their keys are not, so it is neither an error nor
an empty mailbox: every route answers 423 `{"detail": "locked"}`, and every MCP
tool fails with the same detail and a sentence for the model. Clients unlock
or wait, and hear `keys.changed` on their event stream when it is over.

No route or tool does anything for it. `current_scope()` (api/deps.py) refuses
before a route runs, the middleware here before a tool does, and content that
is opened later still, by somebody whose keys went meanwhile, ends here too.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult

from mail_verdict.auth.principal import current_principal
from mail_verdict.seal.errors import PersonLocked
from mail_verdict.seal.keys import unlocked

LOCKED = {"detail": "locked"}
_FOR_A_MODEL = json.dumps(LOCKED | {
    "message": (
        "This person's mail, calendar and contacts are locked until one of their devices "
        "or their key unlocks them. Nothing is lost. Try again later."
    ),
})


def answer_locked(app: FastAPI) -> None:
    """Have an app answer 423 wherever a route meets a locked person."""

    @app.exception_handler(PersonLocked)
    async def _locked(_request: Request, _error: PersonLocked) -> JSONResponse:
        return JSONResponse(LOCKED, status_code=423)


class LockedMiddleware(Middleware):
    """Has every MCP tool of a locked person fail the same way."""

    async def on_call_tool(
        self, context: MiddlewareContext[Any], call_next: Any,
    ) -> ToolResult:
        """Refuse before the tool runs, and translate a lock met inside it."""
        principal = current_principal()
        if principal is not None and unlocked().vault_of(principal.user_id) is None:
            raise ToolError(_FOR_A_MODEL)
        try:
            result: ToolResult = await call_next(context)
        except (PersonLocked, ToolError) as error:
            if isinstance(error, PersonLocked) or isinstance(error.__cause__, PersonLocked):
                raise ToolError(_FOR_A_MODEL) from None
            raise
        return result
