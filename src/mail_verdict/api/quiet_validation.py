"""
A route whose 422 names what was wrong without repeating what was sent.

FastAPI's validation error carries each failing value as `input` (and
sometimes `ctx`). For a request that can hold a secret's value that is a
leak: `{"secrets": "hunter2"}` comes back as a list-type error whose
`input` is the password. A route built with QuietValidationRoute answers
the same 422 with `type`, `loc` and `msg` only.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

_KEPT = ("type", "loc", "msg")


class QuietValidationRoute(APIRoute):
    """An APIRoute whose request validation errors omit the values sent."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """The route's handler, answering a validation failure itself."""
        handler = super().get_route_handler()

        async def quiet(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                detail = [
                    {key: error[key] for key in _KEPT if key in error} for error in exc.errors()
                ]
                return JSONResponse(status_code=422, content={"detail": detail})

        return quiet
