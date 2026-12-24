"""
A token issuer for tests and the development stack.

The application validates every request's JWT against an issuer's published
keys and has no "auth off" mode, so anything that runs it needs an issuer.
TestIssuer is one: an RSA key generated per process, its public half served
as a JWKS document on a loopback port (a ThreadingHTTPServer on its own
thread, the shape of server.py's liveness listener), and `mint()` to sign a
token for any subject.

The `auth_issuer` fixture (registered by the root conftest) starts one per
test session and points the application's auth config at it through the
environment, with OWNER_SUBJECT as the instance owner -- so every layer's
app builds and every test can mint the token it needs. inject_bearer() wraps
an app so requests without a token act as a chosen user: what
scripts/devstack.py and the browser layer serve, since a browser cannot add a
header to every request it makes.

For a phone app signing in to a development stack, the issuer also speaks
the authorization-code flow with PKCE that a native client runs: a
discovery document, an authorize page offering each user registered with
`offer_sign_in()` as a link back to the app's redirect URI, a token
endpoint for the code and refresh grants, and a revocation endpoint. Its
access tokens name the native client in `azp` and carry a jti in the
`<session>-at_<token>` shape auth/sign_ins.py reads as one sign-in, so each
sign-in is listed and revocable on its own, as with the production
provider.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import secrets
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.types import ASGIApp, Receive, Scope, Send

# The instance owner's subject in every test session and dev stack.
OWNER_SUBJECT = "owner-subject"
# The audience every minted token carries unless told otherwise, and the one
# the application is configured to accept.
AUDIENCE = "mail-verdict-test"
# The native app's client id: a token whose `azp` names it is a phone's.
NATIVE_CLIENT_ID = "mail-verdict-test-native"
# A client whose tokens the application is configured to refuse.
REFUSED_CLIENT_ID = "mail-verdict-test-refused"
# How long an access token from the native sign-in flow lives; the app
# renews it with its refresh token.
NATIVE_ACCESS_TOKEN_SECONDS = 3600


@dataclass(frozen=True)
class _SignInUser:
    """A user the authorize page offers: the subject and the claims their
    tokens carry."""

    label: str
    subject: str
    email: str | None
    name: str | None


@dataclass(frozen=True)
class _PendingCode:
    """An authorization code not yet exchanged, bound to the request that
    asked for it."""

    user: _SignInUser
    redirect_uri: str
    code_challenge: str


class TestIssuer:
    """Signs tokens and serves the key set that verifies them, and the
    native app's sign-in flow (module docstring). `port` 0 picks a free one."""

    __test__ = False  # not a test class, despite the name

    def __init__(self, port: int = 0) -> None:
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = uuid.uuid4().hex
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self._key.public_key()))
        jwks = json.dumps(
            {"keys": [{**public, "kid": self.kid, "use": "sig", "alg": "RS256"}]}
        ).encode()
        self._users: list[_SignInUser] = []
        self._codes: dict[str, _PendingCode] = {}
        # refresh token -> (user, provider session id); a refresh rotates it.
        self._refresh_tokens: dict[str, tuple[_SignInUser, str]] = {}
        self._lock = threading.Lock()
        issuer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                url = urlsplit(self.path)
                if url.path == "/.well-known/openid-configuration":
                    self._send(200, "application/json", json.dumps(issuer.discovery()).encode())
                elif url.path == "/authorize":
                    status, page = issuer._authorize_page(parse_qs(url.query))
                    self._send(status, "text/html; charset=utf-8", page.encode())
                else:
                    self._send(200, "application/json", jwks)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                form = {
                    name: values[0]
                    for name, values in parse_qs(self.rfile.read(length).decode()).items()
                }
                path = urlsplit(self.path).path
                if path == "/token":
                    status, answer = issuer._token(form)
                elif path == "/revoke":
                    issuer._revoke(form.get("token", ""))
                    status, answer = 200, {}
                else:
                    status, answer = 404, {"error": "not_found"}
                self._send(status, "application/json", json.dumps(answer).encode())

            def _send(self, status: int, content_type: str, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, log_format: str, *args: Any) -> None:
                """Silence the default per-request stderr log."""

        self._server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True, name="test-issuer",
        )
        self._thread.start()
        bound_port = self._server.server_address[1]
        self.issuer = f"http://127.0.0.1:{bound_port}"
        self.jwks_url = f"{self.issuer}/jwks"

    def offer_sign_in(
        self, label: str, subject: str, *, email: str | None = None, name: str | None = None,
    ) -> None:
        """Offer `subject` on the authorize page, under `label`."""
        self._users.append(_SignInUser(label, subject, email, name))

    def discovery(self) -> dict[str, Any]:
        """The provider metadata a native client discovers."""
        return {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/authorize",
            "token_endpoint": f"{self.issuer}/token",
            "revocation_endpoint": f"{self.issuer}/revoke",
            "jwks_uri": self.jwks_url,
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
        }

    def _authorize_page(self, query: dict[str, list[str]]) -> tuple[int, str]:
        """The page the app's browser opens: one link per offered user, each
        carrying a fresh code back to the redirect URI."""
        params = {name: values[0] for name, values in query.items()}
        problem = None
        if params.get("response_type") != "code":
            problem = "response_type must be code"
        elif params.get("client_id") != NATIVE_CLIENT_ID:
            problem = f"client_id must be {NATIVE_CLIENT_ID}"
        elif params.get("code_challenge_method") != "S256" or not params.get("code_challenge"):
            problem = "a S256 code_challenge is required"
        elif not params.get("redirect_uri"):
            problem = "redirect_uri is required"
        elif not self._users:
            problem = "no user is offered for sign-in"
        if problem is not None:
            return 400, f"<!doctype html><title>Sign-in refused</title><p>{html.escape(problem)}"
        links = []
        for user in self._users:
            code = secrets.token_urlsafe(24)
            with self._lock:
                self._codes[code] = _PendingCode(
                    user, params["redirect_uri"], params["code_challenge"],
                )
            target = f"{params['redirect_uri']}?" + urlencode(
                {"code": code, "state": params.get("state", "")},
            )
            links.append(
                f'<p><a href="{html.escape(target)}" style="font-size:1.4em">'
                f"Sign in as {html.escape(user.label)}</a></p>"
            )
        return 200, (
            "<!doctype html><meta name=viewport content='width=device-width'>"
            "<title>Development sign-in</title><h1>Development sign-in</h1>" + "".join(links)
        )

    def _token(self, form: dict[str, str]) -> tuple[int, dict[str, Any]]:
        """The code and refresh grants; a refresh token is rotated on use."""
        if form.get("client_id") != NATIVE_CLIENT_ID:
            return 401, {"error": "invalid_client"}
        grant = form.get("grant_type")
        with self._lock:
            if grant == "authorization_code":
                pending = self._codes.pop(form.get("code", ""), None)
                verifier = form.get("code_verifier", "").encode()
                challenge = base64.urlsafe_b64encode(
                    hashlib.sha256(verifier).digest()
                ).rstrip(b"=").decode()
                if (
                    pending is None or pending.redirect_uri != form.get("redirect_uri")
                    or pending.code_challenge != challenge
                ):
                    return 400, {"error": "invalid_grant"}
                user, session = pending.user, uuid.uuid4().hex
            elif grant == "refresh_token":
                found = self._refresh_tokens.pop(form.get("refresh_token", ""), None)
                if found is None:
                    return 400, {"error": "invalid_grant"}
                user, session = found
            else:
                return 400, {"error": "unsupported_grant_type"}
            refresh_token = secrets.token_urlsafe(32)
            self._refresh_tokens[refresh_token] = (user, session)
        access_token = self.mint(
            user.subject, email=user.email, name=user.name,
            extra={"azp": NATIVE_CLIENT_ID, "jti": f"{session}-at_{uuid.uuid4().hex}"},
            expires_in=NATIVE_ACCESS_TOKEN_SECONDS,
        )
        return 200, {
            "access_token": access_token, "token_type": "Bearer",
            "expires_in": NATIVE_ACCESS_TOKEN_SECONDS, "refresh_token": refresh_token,
        }

    def _revoke(self, token: str) -> None:
        """End the sign-in a refresh token belongs to (RFC 7009: unknown
        tokens are not an error)."""
        with self._lock:
            self._refresh_tokens.pop(token, None)

    def mint(
        self,
        subject: str,
        *,
        email: str | None = None,
        name: str | None = None,
        audience: str = AUDIENCE,
        issuer: str | None = None,
        expires_in: float = 3600,
        signing_key: rsa.RSAPrivateKey | None = None,
        extra: dict[str, Any] | None = None,
        without: tuple[str, ...] = (),
    ) -> str:
        """A signed token for `subject`. `extra` adds claims (a phone's
        `azp` and `jti`, a browser's `auth_time`); `without` drops standard
        ones. The other arguments past `subject` exist to make a token the
        application must refuse."""
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": issuer or self.issuer,
            "sub": subject,
            "aud": audience,
            "iat": now,
            "exp": now + int(expires_in),
        }
        if email is not None:
            claims["email"] = email
        if name is not None:
            claims["name"] = name
        claims.update(extra or {})
        for claim in without:
            claims.pop(claim, None)
        return jwt.encode(
            claims, signing_key or self._key, algorithm="RS256", headers={"kid": self.kid},
        )

    def environment(self, owner_subjects: list[str] | None = None) -> dict[str, str]:
        """The environment variables pointing the application at this issuer."""
        return {
            "MAIL_VERDICT_AUTH_ISSUER": self.issuer,
            "MAIL_VERDICT_AUTH_JWKS_URL": self.jwks_url,
            "MAIL_VERDICT_AUTH_AUDIENCES": AUDIENCE,
            "MAIL_VERDICT_AUTH_OWNER_SUBJECTS": ",".join(owner_subjects or [OWNER_SUBJECT]),
            "MAIL_VERDICT_AUTH_NATIVE_CLIENT_ID": NATIVE_CLIENT_ID,
            "MAIL_VERDICT_AUTH_REFUSED_CLIENT_IDS": REFUSED_CLIENT_ID,
        }

    def close(self) -> None:
        """Stop serving the key set."""
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=1.0)


@pytest.fixture(scope="session", autouse=True)
def auth_issuer() -> Iterator[TestIssuer]:
    """The session's issuer, already configured as the application's."""
    issuer = TestIssuer()
    previous = {name: os.environ.get(name) for name in issuer.environment()}
    os.environ.update(issuer.environment())
    try:
        yield issuer
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        issuer.close()


def bearer(token: str) -> dict[str, str]:
    """The request headers carrying `token`."""
    return {"Authorization": f"Bearer {token}"}


def inject_bearer(app: ASGIApp, token: str) -> ASGIApp:
    """`app`, with every HTTP request that carries no Authorization header
    given `Bearer <token>`. A request that brings its own keeps it, so a
    client can still act as someone else."""

    async def _app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not any(
            name == b"authorization" for name, _ in scope["headers"]
        ):
            scope = {
                **scope,
                "headers": [*scope["headers"], (b"authorization", f"Bearer {token}".encode())],
            }
        await app(scope, receive, send)

    return _app
