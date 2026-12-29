"""
MailVerdict ASGI Server.

Single app serving:
- /api/* — REST API (FastAPI routers)
- /api/events — SSE real-time updates
- /api/health — readiness check
- /mcp — MCP streamable-http endpoint (FastMCP)

Everything under /api and /mcp but readiness and sign-in discovery requires a
valid bearer token (auth/middleware.py).

Liveness is not one of these routes. It is answered by a plain socket server
on its own port and its own thread (see `start_liveness_server` below),
because an async endpoint here shares the event loop with every other
handler -- a handler that blocks that loop blocks liveness along with it,
which is exactly the failure a liveness probe exists to catch.

PostIMAP handles all IMAP sync. MailVerdict is a pure PostgreSQL application.
The FastAPI root is built first, MCP is mounted underneath it (inverted from
a design where routes get inserted into the MCP app), and one lifespan runs
everything beside the requests (processes/).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.routing import iter_route_contexts
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, RedirectResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp

from mail_verdict import __version__
from mail_verdict.api.event_ring import EventRing
from mail_verdict.api.events import init_event_ring
from mail_verdict.api.locked import answer_locked
from mail_verdict.api.security_headers import (
    OriginCheckMiddleware,
    SecurityHeadersMiddleware,
    build_content_security_policy,
    compute_inline_script_hashes,
)
from mail_verdict.api.unlock import answer_ways_in
from mail_verdict.api.uploads import UploadsInMemory
from mail_verdict.config import MCP_TRANSPORT, get_config
from mail_verdict.core.anthropic_provider import reset_anthropic_provider
from mail_verdict.core.logging import know_routes, setup_logging
from mail_verdict.core.openai_provider import reset_openai_provider
from mail_verdict.database.connection import get_db_connection
from mail_verdict.postimap.contract import (
    ContractMismatchError,
    assert_contract_version,
    read_postimap_info,
)
from mail_verdict.processes.children import Children
from mail_verdict.processes.runtime import Runtime
from mail_verdict.processes.tripwire import watch_for_strangers

logger = logging.getLogger(__name__)

_contract_ok: bool = False
_liveness_server: ThreadingHTTPServer | None = None
_liveness_thread: Thread | None = None


class _LivenessRequestHandler(BaseHTTPRequestHandler):
    """Answers every request 200, from a thread with its own listening
    socket -- there is nothing here for a blocked event loop to hold up."""

    def do_GET(self) -> None:
        body = b'{"status": "alive"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, log_format: str, *args: Any) -> None:
        """Silence the default per-request stderr log -- a probe hits this
        every few seconds for the life of the pod."""


def start_liveness_server(host: str, port: int) -> tuple[ThreadingHTTPServer, Thread]:
    """
    Start the liveness listener: its own socket, its own thread, no asyncio.

    A `ThreadingHTTPServer` so one slow or stuck client can never make the
    next probe queue behind it. Called from `lifespan` below, deliberately
    as its very first action, so liveness is already answering before
    anything that could be slow -- the database connection among it -- has
    even been attempted.

    Args:
        host: Bind address, `config.server.host`.
        port: TCP port to listen on, `config.server.liveness_port`.

    Returns:
        The server and the daemon thread running its `serve_forever()`.
    """
    server = ThreadingHTTPServer((host, port), _LivenessRequestHandler)
    thread = Thread(target=server.serve_forever, daemon=True, name="liveness-server")
    thread.start()
    return server, thread


def stop_liveness_server(server: ThreadingHTTPServer, thread: Thread) -> None:
    """Stop the liveness listener started by `start_liveness_server`."""
    server.shutdown()
    server.server_close()
    thread.join(timeout=1.0)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Everything the web process runs beside the requests it answers: what
    the processes share (processes/runtime.py), the other processes, and what
    each area registered in its `background.py`."""
    global _contract_ok, _liveness_server, _liveness_thread

    config = get_config()
    setup_logging(config.server.log_level)
    logger.info("MailVerdict server starting")

    # Started first and stopped last, deliberately outside everything else
    # in this function -- liveness must answer for as long as the process
    # is up, including while the rest of startup (the database connection
    # among it) is still in progress or has failed outright.
    _liveness_server, _liveness_thread = start_liveness_server(
        config.server.host, config.server.liveness_port
    )
    logger.info("Liveness listener started on port %d", config.server.liveness_port)

    event_ring = EventRing()
    init_event_ring(event_ring)
    runtime = await Runtime.start(config, "web", event_ring=event_ring)
    children = Children()
    await children.start()
    tripwire = asyncio.create_task(watch_for_strangers())
    _contract_ok = await _check_contract(runtime.services.db)
    try:
        yield
    finally:
        logger.info("MailVerdict server shutting down")
        tripwire.cancel()
        await children.stop()
        await runtime.stop()
        _contract_ok = False
        reset_anthropic_provider()
        reset_openai_provider()
        # Stopped last -- liveness should keep answering through every step
        # above, including one that hangs or raises.
        stop_liveness_server(_liveness_server, _liveness_thread)
        _liveness_server = _liveness_thread = None


async def _check_contract(db: Any) -> bool:
    """
    Assert PostIMAP's contract_version at startup.

    A version mismatch is fatal (raises); a missing postimap_info row
    (PostIMAP hasn't finished its own migrations yet) is not fatal here --
    readiness just stays false until it appears, retried by the probe.

    Args:
        db: The initialized DatabaseConnection

    Returns:
        True if the contract version matches
    """
    try:
        async with db.session() as session:
            info = await read_postimap_info(session)
    except Exception:
        logger.warning("Could not read postimap_info yet", exc_info=True)
        return False

    if info is None:
        logger.warning("postimap_info has no row yet -- PostIMAP has not migrated")
        return False

    try:
        assert_contract_version(info)
    except ContractMismatchError:
        logger.exception("PostIMAP contract version mismatch")
        raise

    logger.info(
        "PostIMAP contract version confirmed",
        extra={"contract_version": info.contract_version, "service_version": info.service_version},
    )
    return True


def _resolve_ui_build_dir() -> Path:
    """Where the built UI lives, in a checkout or in the container image."""
    ui_build_dir = Path(__file__).parent.parent.parent / "ui" / "build"
    if not ui_build_dir.exists():
        ui_build_dir = Path("/app/ui/build")
    return ui_build_dir


# Python's mimetypes module does not reliably map every extension to the
# type a browser needs -- whether it does for .mjs depends on the image's
# own /etc/mime.types and Python build, which is exactly the kind of thing
# that differs between a checkout and a container. pdf.js's own worker
# (ui/public/pdf.worker.min.mjs, see scripts/copy-pdf-worker.mjs) is
# served through spa_fallback's static-file branch below, and a wrong
# type there makes the browser refuse to load it as a module worker;
# pdf.js falls back to a blob worker, which this app's CSP (worker-src
# 'self') then blocks too -- silently, previewing PDFs where this map
# is honoured and not where it isn't.
_STATIC_MEDIA_TYPE_OVERRIDES = {".mjs": "text/javascript"}


def _build_fastapi(ui_build_dir: Path) -> FastAPI:
    """Build the FastAPI root app: MCP mount, API routers, SSE route, health."""
    from mail_verdict.api.mcp_tools import mcp as mcp_server

    # FastMCP's session manager runs its own lifespan; mounting it under a
    # parent app does not invoke that lifespan automatically, so the
    # combined lifespan below wraps our own init/teardown inside it.
    mcp_app = mcp_server.http_app(path="/", transport=MCP_TRANSPORT)  # type: ignore[arg-type]

    @asynccontextmanager
    async def combined_lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with mcp_app.lifespan(app):
            async with lifespan(app):
                yield

    # No documents of its own: the root app's routes are the MCP redirect and
    # the web UI, and the API's documents are served behind the gate at
    # /api/openapi.json and /api/docs.
    app = FastAPI(
        title="MailVerdict", lifespan=combined_lifespan,
        openapi_url=None, docs_url=None, redoc_url=None,
    )

    config = get_config()

    # Added first, so it sits innermost of the app's own middleware: its 401
    # and 403 answers still carry the security and CORS headers, and the
    # principal it binds is set in the task that runs routing and every
    # endpoint. OriginCheckMiddleware below is a narrower thing -- not
    # identity, only whether a browser itself says a write crosses origins.
    from mail_verdict.auth.devices import DeviceGate
    from mail_verdict.auth.middleware import AuthMiddleware
    from mail_verdict.auth.principal import (
        DatabaseUserDirectory,
        PrincipalResolver,
        init_principal_resolver,
    )
    from mail_verdict.auth.sign_ins import (
        DatabaseSignInStore,
        SignInRegistry,
        init_sign_in_registry,
    )
    from mail_verdict.auth.tokens import TokenVerifier

    resolver = init_principal_resolver(
        PrincipalResolver(
            DatabaseUserDirectory(),
            auto_provision=config.auth.auto_provision,
            cache_seconds=config.auth.principal_cache_seconds,
        )
    )
    sign_ins = init_sign_in_registry(
        SignInRegistry(
            DatabaseSignInStore(),
            app_client_ids=frozenset([config.auth.native_client_id, *config.auth.app_client_ids]),
            native_handle=config.auth.native_sign_in_handle,
            cache_seconds=config.auth.principal_cache_seconds,
        )
    )
    # Inside the sign-in check, so that nobody else's form is read at all.
    app.add_middleware(UploadsInMemory, config=config)
    app.add_middleware(
        AuthMiddleware, verifier=TokenVerifier(config.auth), resolver=resolver, sign_ins=sign_ins,
        devices=DeviceGate(),
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.server.cors_origins,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["*"],
    )
    app.add_middleware(OriginCheckMiddleware)

    script_hashes = compute_inline_script_hashes(ui_build_dir)
    app.add_middleware(
        SecurityHeadersMiddleware,
        content_security_policy=build_content_security_policy(script_hashes),
    )

    # Outermost of the app's own middleware (added last, so it wraps every
    # other one -- see Starlette's own add_middleware/build_middleware_stack:
    # each call prepends, and the stack is built by wrapping in reverse).
    # Starlette's own default exclude list already carries text/event-stream,
    # so /api/events -- and any streaming response FastMCP's own transport
    # sets that media type on -- passes through unbuffered and uncompressed;
    # nothing here needs to name that route itself. A message body in the
    # 30-40 KB range is the ordinary case for a thread's JSON, not the
    # exception, so the default 500-byte floor is kept rather than raised.
    app.add_middleware(GZipMiddleware, minimum_size=500)

    # Registered before the mount, because a Mount claims every path at and
    # below its prefix and a route added afterwards is simply unreachable.
    # The mount answers /mcp/ but not /mcp, which is the address the README
    # and every client config give -- and the failure is a 405, which reads
    # as a wrong method rather than a missing slash. 307 preserves the POST
    # and its body.
    @app.api_route("/mcp", methods=["GET", "POST", "DELETE"], include_in_schema=False)
    async def _mcp_slash_redirect(request: Request) -> RedirectResponse:
        return RedirectResponse(url="/mcp/", status_code=307)

    app.mount("/mcp", mcp_app)

    from mail_verdict.api.events import sse_endpoint

    # Registered before the /api mount, because Starlette matches routes in
    # order and a Mount claims every path beneath it: appended afterwards,
    # this route is unreachable and the endpoint answers 404.
    app.router.routes.append(Route("/api/events", sse_endpoint))

    api = build_api_app()
    app.mount("/api", api)
    know_routes(["/api", "/mcp", "/_next", *(
        str(route.path) for route in iter_route_contexts(api.routes)
    )])

    return app


def build_api_app() -> FastAPI:
    """
    Build the app mounted at /api: every router plus the readiness route.

    Needs no loaded config and no database, so the OpenAPI document can be
    exported without a running server (scripts/export_api_contract.py).
    """
    from mail_verdict.api.routes import all_routers

    # Read from the installed distribution rather than restated here, so the
    # served document cannot drift from the package it describes.
    api_router = FastAPI(title="MailVerdict API", version=__version__)
    answer_locked(api_router)
    answer_ways_in(api_router)
    for router in all_routers:
        api_router.include_router(router)

    @api_router.get("/health")
    async def health() -> JSONResponse:
        """
        Readiness: the PostIMAP contract is confirmed and the database answers.

        Both checks are bounded by `config.server.readiness_timeout_seconds`,
        and a timeout is treated as busy rather than broken -- a loaded pod
        stays in the Service, which matters at one replica. Only an explicit
        failure takes it out: a database that answers with an error, or that
        was never initialised, is a pod that can serve nothing but 500s.

        Liveness is a separate socket on its own thread, so a slow answer here
        can never get the process restarted.
        """
        global _contract_ok

        timeout = get_config().server.readiness_timeout_seconds
        db_state = "ok"

        try:
            db = get_db_connection()
            if not _contract_ok:
                _contract_ok = await asyncio.wait_for(_check_contract(db), timeout=timeout)
            elif not await asyncio.wait_for(db.health_check(), timeout=timeout):
                db_state = "unreachable"
        except asyncio.TimeoutError:
            # Busy, not broken. Whatever was last established still stands.
            db_state = "slow"
            logger.debug("Readiness probe timed out after %ss", timeout)
        except RuntimeError as e:
            db_state = "unreachable"
            logger.warning("Readiness probe: database not initialised: %s", e)
        except Exception as e:
            db_state = "unreachable"
            logger.warning("Readiness probe error: %s", e, exc_info=False)

        ready = _contract_ok and db_state != "unreachable"
        return JSONResponse(
            status_code=200 if ready else 503,
            content={
                "status": "ready" if ready else "not_ready",
                "postimap_contract": "ok" if _contract_ok else "not confirmed",
                "database": db_state,
                "version": __version__,
            },
        )

    return api_router


def create_app() -> ASGIApp:
    """Create the MailVerdict ASGI application."""
    ui_build_dir = _resolve_ui_build_dir()
    app = _build_fastapi(ui_build_dir)

    if ui_build_dir.exists():
        next_dir = ui_build_dir / "_next"
        if next_dir.exists():
            app.router.routes.append(
                Mount("/_next", app=StaticFiles(directory=str(next_dir)), name="next-assets")
            )

        async def spa_fallback(request: Any) -> FileResponse | JSONResponse:
            """Serve pre-rendered pages and SPA fallback."""
            path = request.path_params.get("path", "")
            if path.startswith("api/") or path.startswith("mcp"):
                return JSONResponse(status_code=404, content={"detail": "Not found"})
            if path:
                # Both candidates get the same containment check. A request
                # path is attacker-controlled, and appending a suffix to it
                # does not make it safe -- ".." still climbs, it just lands
                # on a different file.
                root = ui_build_dir.resolve()

                def _within(candidate: Path) -> bool:
                    """Whether a candidate resolves inside the build directory."""
                    try:
                        return candidate.resolve().is_relative_to(root)
                    except OSError:
                        return False

                exact_file = ui_build_dir / path
                if exact_file.is_file() and _within(exact_file):
                    return FileResponse(
                        str(exact_file),
                        media_type=_STATIC_MEDIA_TYPE_OVERRIDES.get(exact_file.suffix),
                    )
                page_html = ui_build_dir / f"{path}.html"
                if page_html.is_file() and _within(page_html):
                    return FileResponse(str(page_html))
            index = ui_build_dir / "index.html"
            if index.exists():
                return FileResponse(str(index))
            return JSONResponse(status_code=404, content={"detail": "Not found"})

        app.router.routes.append(Route("/{path:path}", spa_fallback))
        logger.info("Static UI served", extra={"ui_directory": str(ui_build_dir)})

    logger.info("MCP enabled at /mcp", extra={"transport": MCP_TRANSPORT})
    return app
