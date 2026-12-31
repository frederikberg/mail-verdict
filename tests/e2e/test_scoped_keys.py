"""
Scoped access keys on the running app, with real tokens.

An admin attaches a machine subject to a user with a grant; the key then
reaches only what its scopes name -- over REST and over MCP -- whatever its
user may do, and what an admin changes takes effect on the next request.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from mail_verdict.auth.grants import grant_from_columns
from mail_verdict.auth.principal import OWNER_USER_ID, Principal
from mail_verdict.auth.scope import Scope
from mail_verdict.config.loader import DatabaseConfig
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import AccessKeyEvent, UserIdentity
from tests.e2e.helpers import (
    unique_email,
    wait_for_account_active,
    wait_for_dav_account_active,
    wait_for_dav_collection,
)
from tests.helpers.mcp_http import McpHttpSession
from tests.setup.auth import OWNER_SUBJECT, TestIssuer, bearer
from tests.setup.containers import (
    DOVECOT_ALIAS,
    DOVECOT_IMAP_PORT,
    DOVECOT_PASSWORD,
    RADICALE_ALIAS,
    RADICALE_PORT,
)
from tests.setup.dav_helpers import create_calendar, discover
from tests.setup.stack import Stack

OWNER = str(OWNER_USER_ID)


@pytest.fixture(scope="module")
def calendar(app_client: httpx.Client, radicale_endpoint: tuple[str, int]) -> dict[str, Any]:
    """A calendar of the owner's, discovered from a real server."""
    host, port = radicale_endpoint
    username = f"key-{uuid.uuid4().hex[:8]}"
    with httpx.Client(auth=(username, "unused"), timeout=10.0) as client:
        principal = discover(client, f"http://{host}:{port}/")
        create_calendar(client, principal, "work", "Work")
    response = app_client.post(
        "/api/dav-accounts",
        json={
            "name": f"Radicale-{uuid.uuid4().hex[:8]}",
            "discovery_url": f"http://{RADICALE_ALIAS}:{RADICALE_PORT}/",
            "username": username, "password": "unused",
        },
    )
    assert response.status_code == 201, response.text
    wait_for_dav_account_active(app_client, response.json()["id"])
    return wait_for_dav_collection(app_client, response.json()["id"], "Work")


@pytest.fixture(scope="module")
def mail_account(app_client: httpx.Client) -> str:
    """A mail account of the owner's, so an empty answer for a key means the
    scope held nothing back rather than that there was nothing to hold."""
    email = unique_email("keys")
    response = app_client.post(
        "/api/accounts",
        json={
            "name": email, "imap_host": DOVECOT_ALIAS, "imap_port": DOVECOT_IMAP_PORT,
            "imap_user": email, "imap_password": DOVECOT_PASSWORD,
        },
    )
    assert response.status_code == 201, response.text
    wait_for_account_active(app_client, response.json()["id"])
    account_id: str = response.json()["id"]
    return account_id


class Keys:
    """Attaches keys to the owner and calls the app as them."""

    def __init__(self, stack: Stack, issuer: TestIssuer) -> None:
        self.owner = stack.owner
        self.client = self.owner.client
        self.issuer = issuer

    def attach(self, **grant: Any) -> str:
        """Attach a new machine subject to the owner with `grant`; returns its subject."""
        subject = f"key-{uuid.uuid4().hex[:8]}"
        response = self.client.post(
            f"/api/admin/users/{OWNER}/subjects", json={"subject": subject, **grant},
        )
        assert response.status_code == 201, response.text
        self.owner.agent_key(subject)
        return subject

    def headers(self, subject: str) -> dict[str, str]:
        return bearer(self.issuer.mint(subject))

    def get(self, subject: str, path: str) -> Any:
        return self.client.get(path, headers=self.headers(subject))

    def post(self, subject: str, path: str) -> Any:
        return self.client.post(path, headers=self.headers(subject))

    def change(self, subject: str, **fields: Any) -> Any:
        return self.client.patch(f"/api/admin/users/{OWNER}/subjects/{subject}", json=fields)


@pytest.fixture()
def keys(stack: Stack, auth_issuer: TestIssuer) -> Keys:
    return Keys(stack, auth_issuer)


def _refusal(response: Any, scope: str | None) -> bool:
    return response.status_code == 403 and response.json() == {
        "detail": "scope_required", "scope": scope,
    }


@pytest.mark.usefixtures("mail_account")
def test_a_calendar_key_reads_calendars_and_nothing_else_though_its_user_is_admin(
    keys: Keys, calendar: dict[str, Any],
) -> None:
    key = keys.attach(label="Calendar reader", access="scoped", scopes=["calendar:read"])

    calendars = keys.get(key, "/api/calendars")
    me = keys.get(key, "/api/me").json()

    assert calendars.status_code == 200
    assert calendar["id"] in calendars.text
    assert me["role"] == "user" and me["access"]["mode"] == "scoped"
    assert me["access"]["scopes"] == ["calendar:read"]
    for path in ("/api/accounts", "/api/admin/users", "/api/secrets", "/api/me/ai-providers",
                 "/api/settings", "/api/pipeline", "/api/events", "/api/contacts/recent"):
        response = keys.get(key, path)
        assert _refusal(response, "contacts:read" if path == "/api/contacts/recent" else None), path
    write = keys.client.post(
        "/api/calendar/events", headers=keys.headers(key), json={},
    )
    assert _refusal(write, "calendar:write")


def test_the_owners_own_login_stays_full(keys: Keys, mail_account: str) -> None:
    me = keys.client.get("/api/me").json()

    assert me["role"] == "admin" and me["access"]["mode"] == "full"
    assert keys.client.get("/api/accounts").status_code == 200


async def _scope_behind_the_gate(postgres_url: str, subject: str) -> Scope:
    """What the server would let `subject` see if the route table let it by."""
    db = DatabaseConnection(
        DatabaseConfig(url=postgres_url, pool_size=1, max_overflow=0, reserved_for_requests=0)
    )
    await db.init()
    try:
        async with db.session() as session:
            identity = await session.scalar(
                select(UserIdentity).where(UserIdentity.subject == subject)
            )
        assert identity is not None
        return await Scope.for_principal(db, Principal(
            user_id=identity.user_id, subject=subject, is_admin=True,
            grant=grant_from_columns(
                identity.access, identity.scopes, identity.calendar_write_ids,
                identity.addressbook_write_ids,
            ),
        ))
    finally:
        await db.close()


def test_with_the_gate_open_a_calendar_key_still_finds_no_mail(
    keys: Keys, mail_account: str, calendar: dict[str, Any], postgres_url: str,
) -> None:
    key = keys.attach(access="scoped", scopes=["calendar:read"])
    as_owner = keys.client.get("/api/accounts").json()
    assert any(account["id"] == mail_account for account in as_owner)

    scope = asyncio.run(_scope_behind_the_gate(postgres_url, key))

    assert scope.account_ids == frozenset() and not scope.is_admin
    assert scope.dav_account_ids


def test_what_an_admin_changes_takes_effect_on_the_next_request(keys: Keys) -> None:
    key = keys.attach(access="scoped", scopes=["calendar:read"])
    assert keys.get(key, "/api/calendars").status_code == 200

    narrowed = keys.change(key, scopes=[])
    assert narrowed.status_code == 200, narrowed.text
    assert _refusal(keys.get(key, "/api/calendars"), "calendar:read")

    widened = keys.change(key, scopes=["contacts:write"], addressbook_write_ids=None)
    assert widened.status_code == 200
    assert keys.post(key, "/api/contacts/list").status_code == 200
    assert _refusal(keys.get(key, "/api/calendars"), "calendar:read")

    full = keys.change(key, access="full")
    assert full.status_code == 200 and full.json()["scopes"] == []
    # Its agent key was made for less, and its person makes the one for this.
    refused = keys.get(key, "/api/accounts")
    assert (refused.status_code, refused.json()) == (403, {"detail": "device_required"})
    keys.owner.agent_key(key)
    assert keys.get(key, "/api/accounts").status_code == 200


def test_a_key_over_mcp_sees_and_calls_only_the_tools_its_scopes_hold(keys: Keys) -> None:
    key = keys.attach(
        access="scoped", scopes=["calendar:read", "contacts:write"], addressbook_write_ids=None,
    )
    session = McpHttpSession(keys.client, "/mcp/", keys.headers(key))

    listed = session.list_tools(keys.headers(key))["result"]["tools"]
    mail = session.call_tool("list_accounts", {}, keys.headers(key))["result"]
    held = session.call_tool("list_calendars", {}, keys.headers(key))["result"]

    assert {tool["name"] for tool in listed} == {
        "list_calendars", "list_events", "search_events", "get_event", "list_addressbooks",
        "list_contacts", "search_contacts", "get_contact", "create_contact", "update_contact",
        "delete_contact",
    }
    assert mail["isError"]
    assert json.loads(mail["content"][0]["text"]) == {"detail": "scope_required", "scope": None}
    assert not held.get("isError")


def test_a_key_reads_its_own_grant_and_an_admin_lists_every_key(keys: Keys) -> None:
    key = keys.attach(label="Lister", access="scoped", scopes=["contacts:read"])

    own = keys.client.get("/api/me/access-keys").json()
    listed = keys.client.get("/api/admin/access-keys", params={"user_id": OWNER}).json()
    as_key = keys.get(key, "/api/me/access-keys")

    row = next(k for k in listed if k["subject"] == key)
    assert row["label"] == "Lister" and row["access"] == "scoped"
    assert row["scopes"] == ["contacts:read"] and row["sign_in_id"] is None
    assert any(k["subject"] == key for k in own)
    assert _refusal(as_key, None)
    # Once used, the key's sign-in is attached to its row.
    keys.get(key, "/api/me")
    used = next(
        k for k in keys.client.get("/api/admin/access-keys").json() if k["subject"] == key
    )
    assert used["sign_in_id"] is not None and used["first_seen_at"] is not None


@pytest.mark.parametrize(
    ("grant", "detail"),
    [
        ({"access": "full", "scopes": ["calendar:read"]}, "full_access_carries_no_scopes"),
        (
            {"access": "scoped", "scopes": ["calendar:read"],
             "calendar_write_ids": [str(uuid.uuid4())]},
            "calendar_limit_needs_calendar_write",
        ),
        (
            {"access": "scoped", "scopes": ["calendar:write"],
             "calendar_write_ids": [str(uuid.uuid4())]},
            "unknown_collection",
        ),
    ],
)
def test_a_grant_that_cannot_be_stored_is_refused_with_its_reason(
    keys: Keys, grant: dict[str, Any], detail: str,
) -> None:
    response = keys.client.post(
        f"/api/admin/users/{OWNER}/subjects", json={"subject": f"x-{uuid.uuid4()}", **grant},
    )

    assert response.status_code == 422 and response.json() == {"detail": detail}


def test_an_unknown_scope_is_refused(keys: Keys) -> None:
    response = keys.client.post(
        f"/api/admin/users/{OWNER}/subjects",
        json={"subject": f"x-{uuid.uuid4()}", "access": "scoped", "scopes": ["mail:read"]},
    )

    assert response.status_code == 422


def test_a_write_limit_names_one_of_the_users_own_calendars(
    keys: Keys, calendar: dict[str, Any],
) -> None:
    key = keys.attach(
        access="scoped", scopes=["calendar:write"], calendar_write_ids=[calendar["id"]],
    )

    me = keys.get(key, "/api/me").json()["access"]
    assert me["calendar_write_ids"] == [calendar["id"]]
    cleared = keys.change(key, scopes=["calendar:read"])
    assert cleared.status_code == 200 and cleared.json()["calendar_write_ids"] is None


def test_an_admin_cannot_change_the_grant_they_are_signed_in_with(
    keys: Keys, app_client: httpx.Client,
) -> None:
    response = app_client.patch(
        f"/api/admin/users/{OWNER}/subjects/{OWNER_SUBJECT}", json={"access": "scoped"},
    )

    assert response.status_code == 400


async def _trail(postgres_url: str, subject: str, kind: str = "") -> list[AccessKeyEvent]:
    """What is recorded about a key, oldest first; of one kind if named."""
    engine = create_async_engine(postgres_url)
    try:
        async with AsyncSession(engine) as session:
            asked = select(AccessKeyEvent).where(AccessKeyEvent.subject == subject)
            if kind:
                asked = asked.where(AccessKeyEvent.kind == kind)
            return list(await session.scalars(asked.order_by(AccessKeyEvent.at)))
    finally:
        await engine.dispose()


@pytest.mark.usefixtures("owner_keys")
def test_creating_changing_and_removing_a_key_leave_a_trail_that_outlives_it(
    keys: Keys, app_client: httpx.Client, postgres_url: str,
) -> None:
    key = keys.attach(label="Trail", access="scoped", scopes=["calendar:read"])
    keys.change(key, scopes=["calendar:write"], calendar_write_ids=None)
    removed = app_client.delete(f"/api/admin/users/{OWNER}/subjects/{key}")
    assert removed.status_code == 200

    events = [(e.kind, e.detail) for e in asyncio.run(_trail(postgres_url, key))]

    assert [kind for kind, _ in events] == ["created", "changed", "revoked"]
    assert events[0][1]["scopes"] == ["calendar:read"]
    assert events[1][1]["before"]["scopes"] == ["calendar:read"]
    assert events[1][1]["after"]["scopes"] == ["calendar:write"]


@pytest.mark.usefixtures("owner_keys")
def test_a_refused_key_is_audited_and_its_user_is_alerted(
    keys: Keys, app_client: httpx.Client, postgres_url: str,
) -> None:
    key = keys.attach(label="Probe", access="scoped", scopes=["calendar:read"])

    for _ in range(2):
        assert _refusal(keys.get(key, "/api/accounts"), None)

    refused = asyncio.run(_trail(postgres_url, key, "refused"))
    assert [(row.detail["what"], row.detail["count"]) for row in refused] == [
        ("GET (unlisted route)", 2),
    ]
    alerts = [
        a for a in app_client.get("/api/alerts").json() if a["kind"] == "access_key_refused"
    ]
    assert len([a for a in alerts if "Probe" in (a["body"] or "")]) == 1
    listed = next(
        k for k in app_client.get("/api/admin/access-keys").json() if k["subject"] == key
    )
    assert listed["last_refusal_at"] is not None


@pytest.mark.usefixtures("owner_keys")
def test_signing_a_key_out_is_audited_and_refuses_it_from_then_on(
    keys: Keys, app_client: httpx.Client, postgres_url: str,
) -> None:
    key = keys.attach(access="scoped", scopes=["calendar:read"])
    keys.get(key, "/api/me")
    sign_in = next(
        k for k in app_client.get("/api/admin/access-keys").json() if k["subject"] == key
    )["sign_in_id"]

    revoked = app_client.post(f"/api/admin/sign-ins/{sign_in}/revoke")

    assert revoked.status_code == 200
    assert keys.get(key, "/api/me").status_code == 401
    rows = asyncio.run(_trail(postgres_url, key, "revoked"))
    assert [(r.detail["reason"], str(r.actor_user_id)) for r in rows] == [("signed_out", OWNER)]


def test_a_key_over_mcp_creates_an_event_once_per_uid_and_never_one_with_attendees(
    keys: Keys, calendar: dict[str, Any],
) -> None:
    key = keys.attach(
        access="scoped", scopes=["calendar:write"], calendar_write_ids=[calendar["id"]],
    )
    session = McpHttpSession(keys.client, "/mcp/", keys.headers(key))
    arguments = {
        "calendar_id": calendar["id"], "summary": "Projected", "uid": f"todo-{uuid.uuid4()}",
        "dtstart": "2026-09-10T10:00:00Z", "dtend": "2026-09-10T11:00:00Z",
    }

    first = session.call_tool("create_event", arguments, keys.headers(key))["result"]
    again = session.call_tool("create_event", arguments, keys.headers(key))["result"]
    invited = session.call_tool(
        "create_event", {**arguments, "uid": "other", "attendee_emails": ["a@example.com"]},
        keys.headers(key),
    )["result"]

    assert not first.get("isError") and not again.get("isError")
    created, replayed = (json.loads(r["content"][0]["text"]) for r in (first, again))
    assert created["object_id"] == replayed["object_id"] and created["uid"] == arguments["uid"]
    assert json.loads(invited["content"][0]["text"]) == {"error": "scope_forbids_scheduling"}


def test_a_write_scope_must_say_where_it_may_write(keys: Keys) -> None:
    for scope, detail in (
        ("calendar:write", "calendar_limit_required"),
        ("contacts:write", "addressbook_limit_required"),
    ):
        refused = keys.client.post(
            f"/api/admin/users/{OWNER}/subjects",
            json={"subject": f"x-{uuid.uuid4()}", "access": "scoped", "scopes": [scope]},
        )
        assert refused.status_code == 422 and refused.json() == {"detail": detail}

    everywhere = keys.attach(
        access="scoped", scopes=["calendar:write"], calendar_write_ids=None,
    )
    assert keys.get(everywhere, "/api/me").json()["access"]["calendar_write_ids"] is None


def test_giving_a_write_scope_back_does_not_quietly_unconfine_the_key(
    keys: Keys, calendar: dict[str, Any],
) -> None:
    key = keys.attach(
        access="scoped", scopes=["calendar:write"], calendar_write_ids=[calendar["id"]],
    )
    assert keys.change(key, scopes=["calendar:read"]).status_code == 200

    back = keys.change(key, scopes=["calendar:write"])
    renamed = keys.change(key, label="Renamed")
    limited = keys.change(key, scopes=["calendar:write"], calendar_write_ids=[calendar["id"]])

    assert back.status_code == 422 and back.json() == {"detail": "calendar_limit_required"}
    assert renamed.status_code == 200
    assert limited.status_code == 200
    assert limited.json()["calendar_write_ids"] == [calendar["id"]]
    # Keeping a write scope it already holds needs no limit to be named again.
    assert keys.change(key, label="Again").status_code == 200
