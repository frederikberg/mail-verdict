"""Tests for the security response headers: CSP hash derivation and the
header-injecting middleware itself.
"""

from __future__ import annotations

from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.types import ASGIApp

from mail_verdict.api.security_headers import (
    OriginCheckMiddleware,
    SecurityHeadersMiddleware,
    build_content_security_policy,
    compute_inline_script_hashes,
)


class TestComputeInlineScriptHashes:
    """CSP script-src sources derived from the actual built HTML."""

    def test_an_inline_script_produces_a_hash(self, tmp_path: Path) -> None:
        (tmp_path / "index.html").write_text(
            "<html><body><script>console.log('hi')</script></body></html>"
        )
        hashes = compute_inline_script_hashes(tmp_path)
        assert len(hashes) == 1
        assert next(iter(hashes)).startswith("'sha256-")

    def test_an_external_script_produces_no_hash(self, tmp_path: Path) -> None:
        """A <script src="..."> needs no hash -- script-src 'self' already covers it."""
        (tmp_path / "index.html").write_text(
            '<html><body><script src="/app.js"></script></body></html>'
        )
        assert compute_inline_script_hashes(tmp_path) == frozenset()

    def test_different_script_content_produces_a_different_hash(self, tmp_path: Path) -> None:
        """The hash has to change with the content, or it is not checking anything."""
        dir_a = tmp_path / "dir_a"
        dir_b = tmp_path / "dir_b"
        dir_a.mkdir()
        dir_b.mkdir()
        (dir_a / "a.html").write_text("<script>one()</script>")
        (dir_b / "b.html").write_text("<script>two()</script>")
        assert compute_inline_script_hashes(dir_a) != compute_inline_script_hashes(dir_b)

    def test_a_missing_build_directory_yields_no_hashes(self, tmp_path: Path) -> None:
        """The UI may not be built yet -- must not raise."""
        assert compute_inline_script_hashes(tmp_path / "does-not-exist") == frozenset()

    def test_scripts_across_multiple_pages_are_all_collected(self, tmp_path: Path) -> None:
        (tmp_path / "index.html").write_text("<script>indexPage()</script>")
        nested = tmp_path / "settings"
        nested.mkdir()
        (nested / "index.html").write_text("<script>settingsPage()</script>")
        assert len(compute_inline_script_hashes(tmp_path)) == 2


class TestBuildContentSecurityPolicy:
    """The policy string itself."""

    def test_script_hashes_are_included(self) -> None:
        csp = build_content_security_policy(frozenset({"'sha256-abc123'"}))
        assert "'sha256-abc123'" in csp

    def test_frame_ancestors_is_none(self) -> None:
        """default-src does not cover frame-ancestors -- it must be explicit."""
        csp = build_content_security_policy(frozenset())
        assert "frame-ancestors 'none'" in csp

    def test_style_src_allows_inline_for_email_rendering(self) -> None:
        csp = build_content_security_policy(frozenset())
        assert "style-src 'self' 'unsafe-inline'" in csp

    def test_script_src_has_no_unsafe_inline(self) -> None:
        """The one directive this policy exists to keep strict."""
        csp = build_content_security_policy(frozenset())
        script_src = next(part for part in csp.split("; ") if part.startswith("script-src"))
        assert "unsafe-inline" not in script_src

    def test_worker_src_allows_registering_the_service_worker(self) -> None:
        """/sw.js is fetched under worker-src, not script-src -- without
        this the fallback chain (worker-src -> child-src -> script-src)
        happens to cover it today, but only by accident of what
        script-src allows."""
        csp = build_content_security_policy(frozenset())
        assert "worker-src 'self'" in csp

    def test_img_src_allows_blob_for_the_compose_editors_pasted_images(self) -> None:
        """A pasted image renders from a blob: object URL while composing --
        without this the browser blocks it as a CSP violation and the
        image never appears at all."""
        csp = build_content_security_policy(frozenset())
        img_src = next(part for part in csp.split("; ") if part.startswith("img-src"))
        assert "blob:" in img_src.split()


class TestSecurityHeadersMiddleware:
    """The ASGI middleware wiring."""

    def _app(self) -> ASGIApp:
        async def ok(request: object) -> PlainTextResponse:  # noqa: ARG001
            return PlainTextResponse("ok")

        async def streaming(request: object) -> StreamingResponse:  # noqa: ARG001
            async def body() -> object:
                yield b"chunk-1"
                yield b"chunk-2"

            return StreamingResponse(body())

        app = Starlette(
            routes=[
                Route("/plain", ok),
                Route("/api/docs", ok),
                Route("/stream", streaming),
            ]
        )
        return SecurityHeadersMiddleware(app, content_security_policy="default-src 'self'")

    def test_ordinary_response_carries_every_header(self) -> None:
        client = TestClient(self._app())
        resp = client.get("/plain")
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"
        assert resp.headers["content-security-policy"] == "default-src 'self'"
        assert "strict-transport-security" in resp.headers
        assert resp.headers["x-dns-prefetch-control"] == "off"

    def test_docs_path_is_exempt_from_csp_but_not_other_headers(self) -> None:
        """Swagger UI needs its CDN scripts; it does not need to lose nosniff too."""
        client = TestClient(self._app())
        resp = client.get("/api/docs")
        assert "content-security-policy" not in resp.headers
        assert resp.headers["x-content-type-options"] == "nosniff"

    def test_a_streaming_response_is_not_buffered_or_altered(self) -> None:
        """/api/events is exactly this shape -- the reason for a pure ASGI
        middleware instead of BaseHTTPMiddleware in the first place."""
        client = TestClient(self._app())
        resp = client.get("/stream")
        assert resp.text == "chunk-1chunk-2"
        assert resp.headers["content-security-policy"] == "default-src 'self'"

class TestOriginCheckMiddleware:
    """A state-changing request a browser itself says is cross-site is
    refused before it ever reaches a handler."""

    def _app(self) -> ASGIApp:
        async def ok(request: object) -> PlainTextResponse:  # noqa: ARG001
            return PlainTextResponse("ok")

        app = Starlette(routes=[Route("/read", ok), Route("/write", ok, methods=["POST"])])
        return OriginCheckMiddleware(app)

    def test_a_safe_method_is_never_gated(self) -> None:
        """A cross-site GET is a read, not what this middleware exists for."""
        client = TestClient(self._app())
        resp = client.get(
            "/read", headers={"sec-fetch-site": "cross-site", "origin": "https://attacker.example"},
        )
        assert resp.status_code == 200

    def test_sec_fetch_site_cross_site_is_refused(self) -> None:
        client = TestClient(self._app())
        resp = client.post("/write", headers={"sec-fetch-site": "cross-site"})
        assert resp.status_code == 403

    def test_sec_fetch_site_same_origin_is_allowed(self) -> None:
        client = TestClient(self._app())
        resp = client.post("/write", headers={"sec-fetch-site": "same-origin"})
        assert resp.status_code == 200

    def test_a_mismatched_origin_is_refused_when_sec_fetch_site_is_absent(self) -> None:
        """The fallback for a browser that omits Sec-Fetch-Site -- POST
        /api/outbox's own multipart body is exactly the shape this
        covers, since it crosses origins with no preflight at all."""
        client = TestClient(self._app())
        resp = client.post("/write", headers={"origin": "https://attacker.example"})
        assert resp.status_code == 403

    def test_a_matching_origin_is_allowed(self) -> None:
        client = TestClient(self._app())
        resp = client.post("/write", headers={"origin": "http://testserver", "host": "testserver"})
        assert resp.status_code == 200

    def test_neither_header_present_is_allowed(self) -> None:
        """Not a browser fetch this policy has any business judging --
        this application is explicitly meant to be driven by curl, MCP,
        and an agent, none of which send either header."""
        client = TestClient(self._app())
        resp = client.post("/write")
        assert resp.status_code == 200


class TestCspExemptionMatchesWholePaths:
    """A path that merely starts with a documentation route must keep its policy.

    Prefix matching hands a future `/api/docs-export` the exemption written
    for Swagger UI, and it loses its CSP with nothing saying so.
    """

    def test_a_route_beginning_with_an_exempt_path_is_not_exempt(self) -> None:
        from mail_verdict.api.security_headers import _is_csp_exempt

        assert _is_csp_exempt("/api/docs")
        assert _is_csp_exempt("/api/redoc")
        assert not _is_csp_exempt("/api/docs-export")
        assert not _is_csp_exempt("/api/redocument")


class TestAnswersAreNotKept:
    """A borrowed computer keeps no answer of the API on its disk."""

    def test_an_answer_without_a_word_about_caching_is_not_stored(self) -> None:
        async def mail(_request: Request) -> PlainTextResponse:
            return PlainTextResponse("mail")

        async def photo(_request: Request) -> PlainTextResponse:
            return PlainTextResponse("", headers={"Cache-Control": "private, max-age=60"})

        client = TestClient(SecurityHeadersMiddleware(
            Starlette(routes=[Route("/api/mail", mail), Route("/api/photo", photo)]),
            content_security_policy="default-src 'self'",
        ))
        assert client.get("/api/mail").headers.get_list("cache-control") == ["no-store"]
        assert client.get("/api/photo").headers.get_list("cache-control") == ["private, max-age=60"]
