"""
Security response headers, applied to every response.

A pure ASGI middleware rather than Starlette's BaseHTTPMiddleware:
BaseHTTPMiddleware buffers the response body through `call_next`, which has
a documented history of breaking a long-lived streaming response -- and
`/api/events` is exactly that. Headers only touch the `http.response.start`
message here, so the body that follows, streamed or not, passes through
untouched.
"""

from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path

from starlette.types import ASGIApp, Message, Receive, Scope, Send

_INLINE_SCRIPT_RE = re.compile(
    r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL
)

# Swagger UI and ReDoc load their own assets from a CDN and are FastAPI's
# own developer-facing pages, not part of the application surface the rest
# of this policy is written for.
_CSP_EXEMPT_PATHS = frozenset({"/api/docs", "/api/redoc", "/api/docs/oauth2-redirect"})


def _is_csp_exempt(path: str) -> bool:
    """Whether this exact path is one of the CDN-backed documentation pages.

    Matched whole rather than as a prefix: a future route whose name merely
    starts with one of these would otherwise lose its policy silently.
    """
    return path.rstrip("/") in _CSP_EXEMPT_PATHS or path in _CSP_EXEMPT_PATHS

_STATIC_HEADERS: list[tuple[bytes, bytes]] = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"strict-origin-when-cross-origin"),
    (b"cross-origin-opener-policy", b"same-origin"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=(), payment=()"),
    # A browser may resolve the host of every link on a page ahead of any
    # click. For a message's own links that lookup reaches the sender's DNS,
    # whoever the sender is and whether or not they are trusted.
    (b"x-dns-prefetch-control", b"off"),
    # Ignored by a browser that received it over plain HTTP, so this is a
    # no-op in development and only takes effect once actually served over
    # TLS.
    (b"strict-transport-security", b"max-age=31536000; includeSubDomains"),
]


def compute_inline_script_hashes(build_dir: Path) -> frozenset[str]:
    """CSP script-src hashes for every inline <script> the built UI ships.

    Next.js's static export embeds its React hydration payload as inline
    scripts generated fresh on every build, so a fixed list pasted into
    source would need hand-editing on every UI change and silently drift
    the moment someone forgot. Reading it from the actual build output
    instead means the policy can never allow a script this build did not
    produce, and never disallow one that it did.

    Args:
        build_dir: The built UI's output directory (may not exist yet).

    Returns:
        One 'sha256-...' CSP source per distinct inline script found.
    """
    hashes: set[str] = set()
    if not build_dir.exists():
        return frozenset(hashes)
    for html_file in build_dir.rglob("*.html"):
        text = html_file.read_text(encoding="utf-8")
        for match in _INLINE_SCRIPT_RE.finditer(text):
            digest = hashlib.sha256(match.group(1).encode("utf-8")).digest()
            hashes.add(f"'sha256-{base64.b64encode(digest).decode('ascii')}'")
    return frozenset(hashes)


def build_content_security_policy(script_hashes: frozenset[str]) -> str:
    """The Content-Security-Policy value every non-exempt response carries.

    style-src allows inline styles because the application's whole purpose
    is rendering sender-authored `style="..."` attributes on email content
    inside a shadow root -- CSS injection there is a much lower-severity
    concern than script execution, and it is the sanitizer plus the shadow
    host's own layout containment that actually keep a message's CSS
    inside its own box (see sanitizer.py and email-renderer.tsx), not this
    policy.

    img-src allows any http(s) origin because a message's own image-consent
    system, not this policy, is what decides whether a remote image loads
    at all -- once a sender is allowed, their image host is whatever they
    chose. blob: is for the compose editor's own pasted images -- each one
    is an object URL the browser mints locally for the pasted File, never
    a network origin, so it carries none of the image-consent question.

    Args:
        script_hashes: CSP sources for the UI's own inline scripts, from
            compute_inline_script_hashes.

    Returns:
        A single semicolon-joined policy string.
    """
    script_src = " ".join(["'self'", *sorted(script_hashes)])
    return "; ".join(
        [
            "default-src 'self'",
            f"script-src {script_src}",
            # A browser classifies fetching a service worker's own script
            # (/sw.js) under worker-src, not script-src -- without this,
            # registration would fall back through child-src to
            # script-src anyway ('self' covers it either way), but naming
            # it explicitly is what the design this follows asked to
            # check first, rather than assuming the fallback chain.
            "worker-src 'self'",
            "style-src 'self' 'unsafe-inline'",
            "img-src 'self' data: http: https: blob:",
            "object-src 'none'",
            "frame-src 'none'",
            "frame-ancestors 'none'",
            "base-uri 'none'",
            "form-action 'self'",
        ]
    )


_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})


def _same_origin(origin: bytes, host: bytes) -> bool:
    """Whether an Origin header's authority matches this request's own Host.

    Scheme is deliberately not part of the comparison: this application
    is routinely reached through a TLS-terminating proxy, so the Host it
    sees is the plain-http one the proxy forwards while a browser's own
    Origin is https -- comparing schemes would refuse a browser's own
    same-origin request the moment TLS termination is in the picture.
    """
    try:
        origin_text = origin.decode("latin-1")
        host_text = host.decode("latin-1")
    except UnicodeDecodeError:
        return False
    authority = origin_text.split("://", 1)[-1]
    return authority == host_text


async def _refuse_cross_site(send: Send) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": 403,
            "headers": [(b"content-type", b"application/json")],
        }
    )
    await send(
        {
            "type": "http.response.body",
            "body": b'{"detail":"Cross-site request refused"}',
        }
    )


class OriginCheckMiddleware:
    """Refuses a state-changing request a browser itself says is cross-site.

    Nothing in this application checks who a request is from (see the
    README's own Access section) -- an authenticating proxy in front is
    the whole of it, and that only ever covers a browser arriving at the
    front door. Every write is otherwise reachable by anything with
    network access to the pod regardless of origin, which this
    middleware does not change; what it closes is narrower: a hostile
    page loaded in the same browser as an authenticated session making a
    write on that session's behalf. Most endpoints already refuse this
    by accident -- a JSON body sent as a form-encodable content type is
    a 422 before any handler runs -- but /api/outbox parses multipart by
    hand, and multipart is exactly the shape that crosses origins with
    no preflight.

    Sec-Fetch-Site, sent by every browser this application needs to
    support, settles the question outright when present. Origin is the
    fallback for a request that omits it, and is only ever compared when
    the browser chose to send it -- a request carrying neither header is
    not a browser fetch this policy has any business judging, and this
    application is explicitly meant to be driven by non-browser clients
    (curl, MCP, an agent) that send neither.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in _SAFE_METHODS:
            await self.app(scope, receive, send)
            return

        headers = dict(scope["headers"])
        sec_fetch_site = headers.get(b"sec-fetch-site")
        if sec_fetch_site is not None:
            if sec_fetch_site == b"cross-site":
                await _refuse_cross_site(send)
                return
        else:
            origin = headers.get(b"origin")
            if origin is not None and not _same_origin(origin, headers.get(b"host", b"")):
                await _refuse_cross_site(send)
                return

        await self.app(scope, receive, send)


class SecurityHeadersMiddleware:
    """Adds a fixed set of response headers, CSP included, to every response."""

    def __init__(self, app: ASGIApp, content_security_policy: str) -> None:
        """
        Args:
            app: The wrapped ASGI application.
            content_security_policy: The value from build_content_security_policy.
        """
        self.app = app
        self._csp = content_security_policy.encode("latin-1")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Inject headers into `http.response.start`; pass everything else through."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        exempt_csp = _is_csp_exempt(scope["path"])

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.extend(_STATIC_HEADERS)
                if not exempt_csp:
                    headers.append((b"content-security-policy", self._csp))
                # A browser keeps no answer that does not say for how long, so
                # that a borrowed computer holds nobody's mail afterwards.
                if scope["path"].startswith("/api/") and not any(
                    name.lower() == b"cache-control" for name, _ in headers
                ):
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)
