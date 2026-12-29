"""
The authentication gate in front of /api and /mcp.

A pure ASGI middleware, outermost on the application, so the principal it
resolves is bound before any router, mount or endpoint runs, and in the same
task that runs them. Every path under /api and /mcp needs a valid bearer
token except PUBLIC_PATHS; every other path is the static web UI, which is
public code and carries no data. A request without a valid token gets 401
with `WWW-Authenticate: Bearer`; a disabled or (with auto-provisioning off)
unknown user gets 403 naming which. A token of a revoked sign-in
(auth/sign_ins.py) gets 401 `device_revoked`.

A sign-in alone opens nothing: past it, the request has to present a device
session or an agent key (auth/devices.py), or it is answered 403
`device_required`; 423 `locked` while the person is locked and the session
cannot be checked, which an MCP client is told by each tool instead. The few
routes a sign-in reaches without are listed there.

Before that, a scoped subject (auth/grants.py) is held to its grant: the
request passes only if the route table lists it under a scope the grant holds,
and is otherwise answered 403 `{"detail": "scope_required", "scope": <scope or
null>}` and recorded, before any handler or body read. A stolen access key
without its agent key, or of a locked person, thereby leaves its trace too.
Full subjects skip the check.

CORS preflights (OPTIONS) pass unauthenticated: a browser sends them without
credentials by design, and they reach no endpoint.
"""

from __future__ import annotations

import json
import logging
from typing import Protocol

from starlette.types import ASGIApp, Receive, Scope, Send

from mail_verdict.auth.devices import (
    UNCONFIRMED,
    Device,
    DeviceRequired,
    Locked,
    bind_device,
    sign_in_suffices,
)
from mail_verdict.auth.grants import Refusal, refusal_for_route, report_refusal
from mail_verdict.auth.principal import (
    AuthError,
    Principal,
    PrincipalResolver,
    bind_principal,
)
from mail_verdict.auth.sign_ins import DEVICE_NAME_HEADER, SignInRegistry, device_name
from mail_verdict.auth.tokens import InvalidToken, TokenVerifier

logger = logging.getLogger(__name__)

# Answered without a token. Exact paths, never prefixes: readiness (the
# kubelet has no token), the sign-in discovery a native app reads before it
# has one, the bare /mcp redirect to the mounted /mcp/, and unlocking, where
# the device's secret is the proof (docs/unlock.md).
PUBLIC_PATHS = frozenset({
    "/api/health", "/api/auth/config", "/mcp", "/api/unlock", "/api/unlock/transport",
})

_PROTECTED_PREFIXES = ("/api", "/mcp")


def requires_token(path: str) -> bool:
    """Whether a request path needs a valid bearer token."""
    if path in PUBLIC_PATHS:
        return False
    return any(path == prefix or path.startswith(prefix + "/") for prefix in _PROTECTED_PREFIXES)


class Devices(Protocol):
    """What the gate asks about the second proof (auth/devices.py's DeviceGate)."""

    async def admit(
        self, principal: Principal, headers: list[tuple[bytes, bytes]],
    ) -> Device | None:
        """The device session a request presents, or None."""


class AuthMiddleware:
    """Validates the bearer token, matches it to its sign-in, holds the
    request to a device session and binds the principal for the request."""

    def __init__(
        self,
        app: ASGIApp,
        verifier: TokenVerifier,
        resolver: PrincipalResolver,
        sign_ins: SignInRegistry,
        devices: Devices,
    ) -> None:
        self.app = app
        self.verifier = verifier
        self.resolver = resolver
        self.sign_ins = sign_ins
        self.devices = devices

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] == "OPTIONS":
            await self.app(scope, receive, send)
            return
        if not requires_token(scope["path"]):
            await self.app(scope, receive, send)
            return

        try:
            token = _bearer_token(scope)
            if token is None:
                raise InvalidToken()
            claims = await self.verifier.verify(token)
            principal = await self.resolver.resolve(claims)
            principal = await self.sign_ins.admit(
                principal, claims, device_name(_header(scope, DEVICE_NAME_HEADER)),
            )
        except AuthError as exc:
            await _refuse(send, exc)
            return

        if principal.grant is not None:
            path = scope["path"]
            refusal = refusal_for_route(principal.grant, scope["method"], path)
            if refusal is not None:
                await report_refusal(principal, refusal)
                await _refuse_scope(send, refusal)
                return

        try:
            device = await self._device(principal, scope)
        except AuthError as exc:
            await _refuse(send, exc)
            return
        with bind_principal(principal), bind_device(device):
            await self.app(scope, receive, send)

    async def _device(self, principal: Principal, scope: Scope) -> Device | None:
        """The request's device session. One is required unless the route
        works for a sign-in alone, where it is taken along if it counts.

        Raises:
            DeviceRequired: The route needs one and the request has none
            AuthError: The person is locked and the route needs one
        """
        if not sign_in_suffices(scope["method"], scope["path"]):
            try:
                device = await self.devices.admit(principal, scope["headers"])
            except Locked:
                if not scope["path"].startswith("/mcp"):
                    raise
                # An MCP client takes an HTTP error for a broken server. Here
                # it connects, lists the tools, and each call says why it waits.
                device = UNCONFIRMED
            if device is None:
                raise DeviceRequired
            return device
        try:
            return await self.devices.admit(principal, scope["headers"])
        except AuthError:
            return None


def _header(scope: Scope, name: bytes) -> bytes | None:
    """The first value of a request header, if it was sent."""
    for key, value in scope["headers"]:
        if key == name:
            return bytes(value)
    return None


def _bearer_token(scope: Scope) -> str | None:
    """The token of an `Authorization: Bearer ...` header, if there is one."""
    for name, value in scope["headers"]:
        if name == b"authorization":
            header: str = bytes(value).decode("latin-1")
            scheme, _, token = header.partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                return token.strip()
            return None
    return None


async def _refuse_scope(send: Send, refusal: Refusal) -> None:
    """Answer 403 `scope_required`, naming the scope that would open the route."""
    body = json.dumps({"detail": "scope_required", "scope": refusal.scope}).encode()
    await send({
        "type": "http.response.start", "status": 403,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ],
    })
    await send({"type": "http.response.body", "body": body})


async def _refuse(send: Send, error: AuthError) -> None:
    """Answer 401 or 403 with the error's detail."""
    body = json.dumps({"detail": error.detail}).encode()
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
    ]
    if error.status == 401:
        headers.append((b"www-authenticate", b"Bearer"))
    await send({"type": "http.response.start", "status": error.status, "headers": headers})
    await send({"type": "http.response.body", "body": body})
