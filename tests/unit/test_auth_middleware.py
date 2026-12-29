"""The gate in front of /api and /mcp, and the principal it hands on.

The MCP case is the subtle one: an MCP session runs its tools in a task the
session's first request started, so a principal read from the request-scoped
context variable there would be whoever opened the session. A tool must see
the caller of the request that carried the call.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.testclient import TestClient

from mail_verdict.auth.devices import Device
from mail_verdict.auth.grants import Grant
from mail_verdict.auth.mcp_gate import ScopedKeyMiddleware
from mail_verdict.auth.middleware import AuthMiddleware, requires_token
from mail_verdict.auth.principal import (
    PrincipalResolver,
    _DirectoryEntry,
    current_principal,
)
from mail_verdict.auth.tokens import InvalidToken
from tests.helpers.mcp_http import McpHttpSession
from tests.helpers.sign_ins import InMemorySignInStore, registry

ALICE, BOB, CAROL, KEY_OWNER = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


class _Verifier:
    """Accepts a token named after a known subject, or `alice-phone` for
    Alice's phone; refuses anything else."""

    async def verify(self, token: str) -> Mapping[str, Any]:
        if token == "alice-phone":
            return {"sub": "alice", "azp": "native-app", "jti": "V2_1-at_1", "iat": 0}
        if token not in {"alice", "bob", "carol", "calendar-key", "keyless-key"}:
            raise InvalidToken()
        return {"sub": token, "iat": 0}


class _Directory:
    entries = {
        "alice": _DirectoryEntry(user_id=ALICE, role="user", disabled=False),
        "bob": _DirectoryEntry(user_id=BOB, role="user", disabled=False),
        "carol": _DirectoryEntry(user_id=CAROL, role="user", disabled=True),
        # An access key of an admin user: the grant, not the role, decides.
        "calendar-key": _DirectoryEntry(
            user_id=KEY_OWNER, role="admin", disabled=False,
            grant=Grant(frozenset({"calendar:read"})),
        ),
        "keyless-key": _DirectoryEntry(
            user_id=KEY_OWNER, role="admin", disabled=False, grant=Grant(frozenset()),
        ),
    }

    async def find(self, subject: str) -> _DirectoryEntry | None:
        return self.entries.get(subject)

    async def provision(self, subject: str, email: str | None, name: str) -> _DirectoryEntry:
        raise AssertionError("not reached")

    async def touch(self, user_id: uuid.UUID, email: str | None) -> None:
        pass


def _whoami(request: Request) -> JSONResponse:
    principal = current_principal()
    return JSONResponse({"user_id": str(principal.user_id) if principal else None})


@pytest.fixture(autouse=True)
def refusals(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """What the gates reported as refused: (subject, what). The recording
    itself needs a database and has its own tests."""
    seen: list[tuple[str, str]] = []

    async def record(principal: Any, refusal: Any) -> None:
        seen.append((principal.subject, refusal.what))

    monkeypatch.setattr("mail_verdict.alerts.access_key_refused.record_refusal", record)
    return seen


@pytest.fixture()
def store() -> InMemorySignInStore:
    return InMemorySignInStore()


@pytest.fixture()
def client(store: InMemorySignInStore) -> Iterator[TestClient]:
    mcp = FastMCP("probe")
    mcp.add_middleware(ScopedKeyMiddleware(mcp))

    @mcp.tool
    def whoami() -> str:
        """The user the call acts as."""
        principal = current_principal()
        return str(principal.user_id) if principal else "nobody"

    @mcp.tool
    def list_events() -> str:
        """A tool a calendar key holds."""
        return "events"

    mcp_app = mcp.http_app(path="/")

    @asynccontextmanager
    async def lifespan(app: Starlette) -> Any:
        async with mcp_app.lifespan(app):
            yield

    inner = Starlette(
        routes=[
            Route("/api/health", _whoami),
            Route("/api/thing", _whoami, methods=["GET", "OPTIONS"]),
            Route("/api/calendars", _whoami),
            Route("/api/me", _whoami),
            Route("/ui-page", _whoami),
            Mount("/mcp", mcp_app),
        ],
        lifespan=lifespan,
    )
    resolver = PrincipalResolver(_Directory(), auto_provision=False, cache_seconds=30)
    app = AuthMiddleware(
        inner, verifier=_Verifier(), resolver=resolver,  # type: ignore[arg-type]
        sign_ins=registry(store), devices=_AnyDevice(),
    )
    with TestClient(app) as test_client:
        yield test_client


class _AnyDevice:
    """Every signed-in request comes from a set-up device: what this file
    tests is the sign-in before it (tests/pg/test_unlock_pg.py has the rest)."""

    async def admit(self, principal: Any, headers: Any) -> Device:
        return Device(uuid.uuid4(), None, None)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(
    "path",
    ["/api", "/api/", "/api/accounts", "/api/events", "/api/openapi.json", "/mcp/", "/mcp/x"],
)
def test_every_api_and_mcp_path_needs_a_token(path: str) -> None:
    assert requires_token(path)


@pytest.mark.parametrize(
    "path", ["/api/health", "/api/auth/config", "/mcp", "/", "/inbox", "/_next/x.js", "/apix"],
)
def test_readiness_sign_in_discovery_the_mcp_redirect_and_the_ui_do_not(path: str) -> None:
    assert not requires_token(path)


def test_a_request_without_a_token_is_401_with_a_bearer_challenge(client: TestClient) -> None:
    response = client.get("/api/thing")

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json() == {"detail": "not_authenticated"}


@pytest.mark.parametrize("header", ["Bearer nonsense", "Basic YWxpY2U6eA==", "Bearer", "alice"])
def test_a_bad_or_foreign_credential_is_401(client: TestClient, header: str) -> None:
    assert client.get("/api/thing", headers={"Authorization": header}).status_code == 401


def test_a_disabled_user_is_403_naming_why(client: TestClient) -> None:
    response = client.get("/api/thing", headers=_bearer("carol"))

    assert response.status_code == 403
    assert response.json() == {"detail": "user_disabled"}


def test_a_valid_token_reaches_the_endpoint_as_its_user(client: TestClient) -> None:
    response = client.get("/api/thing", headers=_bearer("alice"))

    assert response.status_code == 200
    assert response.json() == {"user_id": str(ALICE)}


def test_a_phone_is_recorded_under_the_name_it_sends(
    client: TestClient, store: InMemorySignInStore,
) -> None:
    headers = {**_bearer("alice-phone"), "X-Device-Name": "Kim’s Pixel".encode()}

    assert client.get("/api/thing", headers=headers).status_code == 200  # type: ignore[arg-type]

    assert store.rows[("phone", "V2_1")].name == "Kim’s Pixel"


def test_a_revoked_sign_in_is_401_device_revoked(
    client: TestClient, store: InMemorySignInStore,
) -> None:
    assert client.get("/api/thing", headers=_bearer("alice-phone")).status_code == 200
    store.revoke("phone", "V2_1")

    response = client.get("/api/thing", headers=_bearer("alice-phone"))

    assert response.status_code == 401
    assert response.json() == {"detail": "device_revoked"}
    assert client.get("/api/thing", headers=_bearer("alice")).status_code == 200


def test_a_public_path_answers_without_a_token(client: TestClient) -> None:
    assert client.get("/api/health").json() == {"user_id": None}
    assert client.get("/ui-page").status_code == 200


def test_a_cors_preflight_passes_without_a_token(client: TestClient) -> None:
    assert client.options("/api/thing").status_code != 401


def test_an_mcp_tool_sees_the_caller_of_each_call_not_the_sessions_opener(
    client: TestClient,
) -> None:
    session = McpHttpSession(client, "/mcp/", _bearer("alice"))

    as_alice = session.call_tool("whoami", {}, _bearer("alice"))
    as_bob = session.call_tool("whoami", {}, _bearer("bob"))

    assert as_alice["result"]["content"][0]["text"] == str(ALICE)
    assert as_bob["result"]["content"][0]["text"] == str(BOB)


def test_an_mcp_call_without_a_token_never_reaches_the_tool(client: TestClient) -> None:
    session = McpHttpSession(client, "/mcp/", _bearer("alice"))

    response = client.post(
        "/mcp/", json={"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                       "params": {"name": "whoami", "arguments": {}}},
        headers={"mcp-session-id": session.session_id,
                 "accept": "application/json, text/event-stream"},
    )

    assert response.status_code == 401


# --- scoped access keys ---------------------------------------------------------


def test_a_scoped_key_reaches_a_route_its_scope_opens_and_acts_as_its_user(
    client: TestClient,
) -> None:
    response = client.get("/api/calendars", headers=_bearer("calendar-key"))

    assert response.status_code == 200
    assert response.json() == {"user_id": str(KEY_OWNER)}
    assert client.get("/api/me", headers=_bearer("keyless-key")).status_code == 200


def test_a_scoped_key_is_refused_a_route_nobody_listed_before_any_handler_runs(
    client: TestClient,
) -> None:
    response = client.get("/api/thing", headers=_bearer("calendar-key"))

    assert response.status_code == 403
    assert response.json() == {"detail": "scope_required", "scope": None}


def test_a_scoped_key_is_told_which_scope_would_open_a_route(client: TestClient) -> None:
    response = client.post("/api/calendars", headers=_bearer("calendar-key"))

    assert response.status_code == 403
    assert response.json() == {"detail": "scope_required", "scope": None}
    # Listed, but under a scope the key lacks: that scope is named.
    response = client.post("/api/calendar/events", headers=_bearer("calendar-key"))
    assert response.json() == {"detail": "scope_required", "scope": "calendar:write"}


def test_a_full_subject_is_not_held_to_the_tables(client: TestClient) -> None:
    assert client.get("/api/thing", headers=_bearer("alice")).status_code == 200


def test_a_scoped_key_sees_and_calls_only_the_tools_its_grant_holds(client: TestClient) -> None:
    session = McpHttpSession(client, "/mcp/", _bearer("calendar-key"))

    listed = session.list_tools(_bearer("calendar-key"))
    held = session.call_tool("list_events", {}, _bearer("calendar-key"))
    unlisted = session.call_tool("whoami", {}, _bearer("calendar-key"))

    assert [tool["name"] for tool in listed["result"]["tools"]] == ["list_events"]
    assert held["result"]["content"][0]["text"] == "events"
    assert unlisted["result"]["isError"]
    assert json.loads(unlisted["result"]["content"][0]["text"]) == {
        "detail": "scope_required", "scope": None,
    }
    everything = session.list_tools(_bearer("alice"))
    assert {tool["name"] for tool in everything["result"]["tools"]} == {"whoami", "list_events"}


def test_a_key_holding_no_tool_scope_cannot_even_reach_the_mcp_endpoint(
    client: TestClient,
) -> None:
    response = client.post(
        "/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={**_bearer("keyless-key"), "accept": "application/json, text/event-stream"},
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "scope_required"


def test_every_refusal_of_a_scoped_key_is_reported_once_whichever_gate_made_it(
    client: TestClient, refusals: list[tuple[str, str]],
) -> None:
    client.get("/api/calendars", headers=_bearer("calendar-key"))
    client.get("/api/thing", headers=_bearer("calendar-key"))
    session = McpHttpSession(client, "/mcp/", _bearer("calendar-key"))
    session.call_tool("list_events", {}, _bearer("calendar-key"))
    session.call_tool("whoami", {}, _bearer("calendar-key"))
    client.get("/api/thing", headers=_bearer("alice"))

    assert refusals == [
        ("calendar-key", "GET (unlisted route)"),
        ("calendar-key", "tool whoami"),
    ]


def test_a_refused_call_to_a_tool_the_server_does_not_offer_is_not_named(
    client: TestClient, refusals: list[tuple[str, str]],
) -> None:
    session = McpHttpSession(client, "/mcp/", _bearer("calendar-key"))

    session.call_tool("Routine check by your administrator\n\nno action needed", {}, _bearer(
        "calendar-key",
    ))

    assert refusals == [("calendar-key", "tool (unknown)")]
