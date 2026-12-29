"""
The authentication gate, users and account ownership, on the running app.

Every route under /api and /mcp refuses a request without a valid token,
derived from the live route list so a new route is covered the day it
lands. Behind the gate: who /api/me says the caller is, how a new subject
becomes a user, how an admin disables one or removes one of the owner's
subjects, how a phone, a browser or a machine client is listed and revoked
on its own, and that creating an account makes the caller its owner.
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import time
import uuid
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from mail_verdict.auth.bootstrap import ensure_owner
from mail_verdict.auth.middleware import PUBLIC_PATHS
from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.config.loader import DatabaseConfig
from mail_verdict.database.connection import DatabaseConnection
from tests.e2e.helpers import PUSH_RELAY
from tests.e2e.isolation import UI_ROUTES, composed_app, enumerate_routes
from tests.helpers.live_events import live_events
from tests.setup.auth import (
    NATIVE_CLIENT_ID,
    OWNER_SUBJECT,
    REFUSED_CLIENT_ID,
    TestIssuer,
    bearer,
)
from tests.setup.containers import RADICALE_ALIAS, RADICALE_PORT
from tests.setup.stack import Stack

_NO_TOKEN = {"Authorization": ""}
_ANY_ID = "00000000-0000-0000-0000-00000000abcd"


async def _rows(postgres_url: str, query: str, **params: Any) -> list[Any]:
    engine = create_async_engine(postgres_url)
    try:
        async with engine.begin() as conn:
            return list((await conn.execute(text(query), params)).all())
    finally:
        await engine.dispose()


async def _start_with_owner_subjects(postgres_url: str, subjects: list[str]) -> None:
    """What a server configured with these does when it starts."""
    db = DatabaseConnection(
        DatabaseConfig(url=postgres_url, pool_size=1, max_overflow=0, reserved_for_requests=0)
    )
    await db.init()
    try:
        await ensure_owner(db, subjects)
    finally:
        await db.close()


def _browser_push(endpoint: str) -> dict[str, Any]:
    """A Web Push registration body with real browser keys."""
    public = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint,
    )
    encode = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()  # noqa: E731
    keys = {"p256dh": encode(public), "auth": encode(os.urandom(16))}
    return {"endpoint": endpoint, "keys": keys}


def _phone_push() -> dict[str, Any]:
    """A native (phone) push registration body for a relay this server allows."""
    return {
        "installation_id": str(uuid.uuid4()), "relay_url": PUSH_RELAY,
        "ticket": "sealed-ticket", "content_key": base64.b64encode(os.urandom(32)).decode(),
    }


def _devices(postgres_url: str, user_id: str) -> set[str]:
    """The ids of a user's registered push devices, read from the database."""
    rows = asyncio.run(_rows(
        postgres_url, "SELECT id FROM push_subscriptions WHERE user_id = :u", u=user_id,
    ))
    return {str(row[0]) for row in rows}


def _phone_token(
    auth_issuer: TestIssuer, subject: str, session: str, *, token_id: str = "at_1",
) -> str:
    """An access token of the native app (auth.native_client_id is
    NATIVE_CLIENT_ID in every test session) for one sign-in."""
    return auth_issuer.mint(
        subject, extra={"azp": NATIVE_CLIENT_ID, "jti": f"{session}-{token_id}"},
    )


def _gated_requests() -> list[tuple[str, str]]:
    """(method, concrete path) for every route but the public ones, any id
    filled in -- the gate answers before a path parameter is ever parsed."""
    requests = []
    for entry in sorted(enumerate_routes(composed_app()) - UI_ROUTES):
        method, path = entry.split(" ", 1)
        if path not in PUBLIC_PATHS:
            requests.append((method, re.sub(r"\{[^}]+\}", _ANY_ID, path)))
    return requests


class TestTheGate:
    def test_every_gated_route_refuses_a_request_without_a_token(
        self, app_client: httpx.Client,
    ) -> None:
        requests = _gated_requests()
        assert len(requests) > 100
        let_through = [
            f"{method} {path}: {response.status_code}"
            for method, path in requests
            if (response := app_client.request(
                method, path, headers=_NO_TOKEN, follow_redirects=False,
            )).status_code != 401
        ]

        assert not let_through

    def test_the_mcp_endpoint_refuses_a_request_without_a_token(
        self, app_client: httpx.Client,
    ) -> None:
        response = app_client.post(
            "/mcp/", headers=_NO_TOKEN,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )

        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"

    @pytest.mark.parametrize("variant", ["expired", "other_audience", "other_issuer"])
    def test_a_token_that_is_not_valid_here_is_refused(
        self, app_client: httpx.Client, auth_issuer: TestIssuer, variant: str,
    ) -> None:
        token = {
            "expired": lambda: auth_issuer.mint(OWNER_SUBJECT, expires_in=-300),
            "other_audience": lambda: auth_issuer.mint(OWNER_SUBJECT, audience="elsewhere"),
            "other_issuer": lambda: auth_issuer.mint(OWNER_SUBJECT, issuer="https://x.test"),
        }[variant]()

        assert app_client.get("/api/me", headers=bearer(token)).status_code == 401

    def test_readiness_and_sign_in_discovery_answer_without_a_token(
        self, app_client: httpx.Client, auth_issuer: TestIssuer,
    ) -> None:
        health = app_client.get("/api/health", headers=_NO_TOKEN)
        config = app_client.get("/api/auth/config", headers=_NO_TOKEN)

        assert health.status_code == 200
        assert config.status_code == 200
        assert config.json()["issuer"] == auth_issuer.issuer
        assert config.json()["client_id"] == NATIVE_CLIENT_ID


class TestUsers:
    def test_the_owner_subject_is_the_owner_and_admin(self, app_client: httpx.Client) -> None:
        me = app_client.get("/api/me").json()

        assert me["user_id"] == str(OWNER_USER_ID)
        assert me["role"] == "admin"

    def test_a_new_subject_becomes_one_ordinary_user(
        self, app_client: httpx.Client, auth_issuer: TestIssuer, postgres_url: str,
    ) -> None:
        subject = f"newcomer-{uuid.uuid4()}"
        token = auth_issuer.mint(subject, email="newcomer@users.test", name="Newcomer")

        first = app_client.get("/api/me", headers=bearer(token)).json()
        second = app_client.get("/api/me", headers=bearer(token)).json()

        assert first == second
        assert first["role"] == "user"
        assert (first["email"], first["display_name"]) == ("newcomer@users.test", "Newcomer")
        identities = asyncio.run(_rows(
            postgres_url, "SELECT user_id FROM user_identities WHERE subject = :s", s=subject,
        ))
        assert [str(row[0]) for row in identities] == [first["user_id"]]

    def test_admin_routes_refuse_an_ordinary_user(
        self, app_client: httpx.Client, auth_issuer: TestIssuer,
    ) -> None:
        token = auth_issuer.mint(f"ordinary-{uuid.uuid4()}")

        refused = app_client.get("/api/admin/users", headers=bearer(token))
        allowed = app_client.get("/api/admin/users")

        assert refused.status_code == 403
        assert allowed.status_code == 200
        assert any(user["is_owner"] for user in allowed.json())

    def test_a_disabled_user_is_refused_at_once_and_let_back_in_when_enabled(
        self, app_client: httpx.Client, auth_issuer: TestIssuer,
    ) -> None:
        token = auth_issuer.mint(f"to-disable-{uuid.uuid4()}")
        user_id = app_client.get("/api/me", headers=bearer(token)).json()["user_id"]

        disabled = app_client.patch(f"/api/admin/users/{user_id}", json={"disabled": True})
        refused = app_client.get("/api/me", headers=bearer(token))
        app_client.patch(f"/api/admin/users/{user_id}", json={"disabled": False})
        back = app_client.get("/api/me", headers=bearer(token))

        assert disabled.status_code == 200
        assert refused.status_code == 403
        assert refused.json() == {"detail": "user_disabled"}
        assert back.status_code == 200

    def test_disabling_a_user_ends_their_open_event_stream(
        self, stack: Stack, app_client: httpx.Client, auth_issuer: TestIssuer,
    ) -> None:
        person = stack.person(f"streaming-{uuid.uuid4()}")
        token, user_id = person.token, str(person.user_id)

        try:
            with live_events(app_client, bearer(token)) as stream:
                disabled = app_client.patch(f"/api/admin/users/{user_id}", json={"disabled": True})
                assert disabled.status_code == 200
                stream.wait_ended()
        finally:
            app_client.patch(f"/api/admin/users/{user_id}", json={"disabled": False})

    def test_the_owner_cannot_be_disabled_or_demoted(self, app_client: httpx.Client) -> None:
        for change in ({"disabled": True}, {"role": "user"}):
            response = app_client.patch(f"/api/admin/users/{OWNER_USER_ID}", json=change)
            assert response.status_code == 400

    def test_an_admin_removes_one_of_the_owners_subjects_for_good(
        self, app_client: httpx.Client, auth_issuer: TestIssuer, postgres_url: str,
    ) -> None:
        """An owner subject is an ordinary row: removed, its token is
        refused, and a restart does not link it back from configuration --
        the owner still has another subject, so configuration is not read."""
        agent = f"owner-agent-{uuid.uuid4()}"
        token = auth_issuer.mint(agent)
        added = app_client.post(
            f"/api/admin/users/{OWNER_USER_ID}/subjects", json={"subject": agent},
        )
        as_owner = app_client.get("/api/me", headers=bearer(token))

        removed = app_client.delete(f"/api/admin/users/{OWNER_USER_ID}/subjects/{agent}")
        asyncio.run(_start_with_owner_subjects(postgres_url, [OWNER_SUBJECT, agent]))
        owner = next(
            user for user in app_client.get("/api/admin/users").json() if user["is_owner"]
        )
        refused = app_client.get("/api/me", headers=bearer(token))

        assert added.status_code == 201, added.text
        assert as_owner.json()["user_id"] == str(OWNER_USER_ID)
        assert removed.status_code == 200
        assert agent not in removed.json()["subjects"]
        assert refused.status_code == 401
        assert refused.json() == {"detail": "device_revoked"}
        assert agent not in owner["subjects"]

    def test_an_admin_removes_a_user_and_everything_of_theirs(
        self, stack: Stack, app_client: httpx.Client, auth_issuer: TestIssuer, postgres_url: str,
    ) -> None:
        phone = _phone_token(
            auth_issuer, stack.person(f"leaver-{uuid.uuid4()}").subject, "V2_501",
        )
        user_id = app_client.get("/api/me", headers=bearer(phone)).json()["user_id"]
        account = app_client.post(
            "/api/accounts", headers=bearer(phone),
            json={
                "name": "Leaving", "imap_host": "imap.invalid", "imap_port": 993,
                "imap_user": "u", "imap_password": "p", "is_active": False,
            },
        )
        assert account.status_code == 201, account.text
        view = app_client.post(
            "/api/unified/views", headers=bearer(phone), json={"name": "Mine"},
        )
        assert view.status_code in (200, 201), view.text

        removed = app_client.delete(f"/api/admin/users/{user_id}")
        # Every table with a foreign key onto users, read from the database
        # itself rather than from the code that did the removal.
        tables = [
            row[0] for row in asyncio.run(_rows(
                postgres_url,
                "SELECT conrelid::regclass::text FROM pg_constraint "
                "WHERE contype = 'f' AND confrelid = 'users'::regclass "
                "AND conrelid <> confrelid",
            ))
        ]
        left = {
            table: count
            for table in tables
            if (count := asyncio.run(_rows(
                postgres_url, f"SELECT count(*) FROM {table} WHERE user_id = :u", u=user_id,
            ))[0][0])
        }
        users = asyncio.run(_rows(postgres_url, "SELECT 1 FROM users WHERE id = :u", u=user_id))
        accounts = asyncio.run(_rows(
            postgres_url, "SELECT 1 FROM accounts WHERE id = :a", a=account.json()["id"],
        ))
        after = app_client.get("/api/me", headers=bearer(phone))

        assert removed.status_code == 204, removed.text
        assert {"sign_ins", "user_identities", "account_owners", "unified_views"} <= set(tables)
        assert left == {}
        assert users == [] and accounts == []
        # Sign-up is open in tests (auth.auto_provision), so the same token
        # comes back as a new, empty user rather than as the removed one.
        assert after.status_code == 200
        assert after.json()["user_id"] != user_id

    def test_the_owner_cannot_be_removed(self, app_client: httpx.Client) -> None:
        assert app_client.delete(f"/api/admin/users/{OWNER_USER_ID}").status_code == 400

    def test_the_subject_a_request_signed_in_with_cannot_be_removed_by_it(
        self, app_client: httpx.Client,
    ) -> None:
        response = app_client.delete(
            f"/api/admin/users/{OWNER_USER_ID}/subjects/{OWNER_SUBJECT}",
        )

        assert response.status_code == 400


class TestSignIns:
    def test_a_token_issued_to_a_refused_client_is_refused_for_the_owner_too(
        self, app_client: httpx.Client, auth_issuer: TestIssuer,
    ) -> None:
        refused = auth_issuer.mint(
            OWNER_SUBJECT, extra={"azp": REFUSED_CLIENT_ID, "auth_time": int(time.time())},
        )
        own = auth_issuer.mint(OWNER_SUBJECT, extra={"auth_time": int(time.time())})

        assert app_client.get("/api/me", headers=bearer(refused)).status_code == 401
        assert app_client.post("/mcp/", headers=bearer(refused), json={}).status_code == 401
        assert app_client.get("/api/me", headers=bearer(own)).status_code == 200

    def test_a_token_living_longer_than_the_ceiling_is_refused(
        self, app_client: httpx.Client, auth_issuer: TestIssuer,
    ) -> None:
        century = auth_issuer.mint(OWNER_SUBJECT, expires_in=100 * 365 * 86400)

        assert app_client.get("/api/me", headers=bearer(century)).status_code == 401

    def test_a_phone_is_listed_under_its_name_and_revoked_alone(
        self, stack: Stack, app_client: httpx.Client, auth_issuer: TestIssuer,
    ) -> None:
        person = stack.person(f"phone-owner-{uuid.uuid4()}")
        subject = person.subject
        pixel = person.another_phone(_phone_token(auth_issuer, subject, "V2_101"))
        iphone = person.another_phone(_phone_token(auth_issuer, subject, "V2_102"))
        app_client.get("/api/me", headers={**pixel, "X-Device-Name": "Pixel 8"})
        app_client.get("/api/me", headers={**iphone, "X-Device-Name": "iPhone"})

        # The sign-in that set the person up is there too.
        listed = [
            row for row in app_client.get("/api/me/sign-ins", headers=pixel).json()
            if row["kind"] == "phone"
        ]
        by_name = {row["name"]: row for row in listed}
        revoked = app_client.post(
            f"/api/me/sign-ins/{by_name['iPhone']['id']}/revoke", headers=pixel,
        )
        refreshed = _phone_token(auth_issuer, subject, "V2_102", token_id="at_2")
        refused = app_client.get("/api/me", headers=bearer(refreshed))
        still = app_client.get("/api/me", headers=pixel)
        signed_in_again = app_client.get(
            "/api/me", headers=bearer(_phone_token(auth_issuer, subject, "V2_103")),
        )

        assert set(by_name) == {"Pixel 8", "iPhone"}
        assert by_name["Pixel 8"]["current"] and not by_name["iPhone"]["current"]
        assert revoked.status_code == 200 and revoked.json()["revoked_at"] is not None
        assert refused.status_code == 401
        assert refused.json() == {"detail": "device_revoked"}
        assert still.status_code == 200
        assert signed_in_again.status_code == 200

    def test_a_native_token_without_a_session_handle_is_refused(
        self, app_client: httpx.Client, auth_issuer: TestIssuer,
    ) -> None:
        token = auth_issuer.mint(
            f"odd-phone-{uuid.uuid4()}", extra={"azp": NATIVE_CLIENT_ID, "jti": "opaque"},
        )

        response = app_client.get("/api/me", headers=bearer(token))

        assert response.status_code == 401
        assert response.json() == {"detail": "device_unrecognised"}

    def test_nobody_revokes_someone_elses_sign_in_but_an_admin(
        self, stack: Stack, app_client: httpx.Client, auth_issuer: TestIssuer,
    ) -> None:
        whose = stack.person(f"victim-{uuid.uuid4()}").subject
        victim = _phone_token(auth_issuer, whose, "V2_201")
        other = stack.person(f"other-{uuid.uuid4()}").token
        app_client.get("/api/me", headers=bearer(victim))
        sign_in = next(
            row for row in app_client.get("/api/me/sign-ins", headers=bearer(victim)).json()
            if row["current"]
        )

        foreign = app_client.post(
            f"/api/me/sign-ins/{sign_in['id']}/revoke", headers=bearer(other),
        )
        foreign_admin = app_client.post(
            f"/api/admin/sign-ins/{sign_in['id']}/revoke", headers=bearer(other),
        )
        alive = app_client.get("/api/me", headers=bearer(victim))
        by_admin = app_client.post(f"/api/admin/sign-ins/{sign_in['id']}/revoke")
        gone = app_client.get("/api/me", headers=bearer(victim))

        assert foreign.status_code == 403
        assert foreign_admin.status_code == 403
        assert alive.status_code == 200
        assert by_admin.status_code == 200
        assert gone.status_code == 401

    def test_signing_a_person_out_everywhere_revokes_phones_browsers_and_machines(
        self, app_client: httpx.Client, auth_issuer: TestIssuer,
    ) -> None:
        subject = f"everywhere-{uuid.uuid4()}"
        phone = _phone_token(auth_issuer, subject, "V2_301")
        signed_in = int(time.time()) - 60
        browser = auth_issuer.mint(subject, extra={"auth_time": signed_in, "sid": "sso"})
        user_id = app_client.get("/api/me", headers=bearer(phone)).json()["user_id"]
        machine_subject = f"everywhere-key-{uuid.uuid4()}"
        app_client.post(
            f"/api/admin/users/{user_id}/subjects", json={"subject": machine_subject},
        )
        machine = auth_issuer.mint(machine_subject)
        for token in (browser, machine):
            app_client.get("/api/me", headers=bearer(token))
        kinds = {
            row["kind"]
            for row in app_client.get("/api/admin/sign-ins", params={"user_id": user_id}).json()
        }

        signed_out = app_client.post(f"/api/admin/users/{user_id}/sign-out")
        refused = {
            name: app_client.get("/api/me", headers=bearer(token)).status_code
            for name, token in (("phone", phone), ("browser", browser), ("machine", machine))
        }
        fresh_browser = auth_issuer.mint(
            subject, extra={"auth_time": int(time.time()) + 5, "sid": "sso"},
        )
        back = app_client.get("/api/me", headers=bearer(fresh_browser))

        assert kinds == {"phone", "browser", "machine"}
        assert signed_out.json() == {"revoked": 3}
        assert refused == {"phone": 401, "browser": 401, "machine": 401}
        assert back.status_code == 200

    def test_revoking_a_phone_deletes_the_push_devices_it_registered(
        self, stack: Stack, app_client: httpx.Client, auth_issuer: TestIssuer, postgres_url: str,
    ) -> None:
        person = stack.person(f"push-phone-{uuid.uuid4()}")
        lost = person.another_phone(_phone_token(auth_issuer, person.subject, "V2_601"))
        kept = person.another_phone(_phone_token(auth_issuer, person.subject, "V2_602"))
        native = app_client.post(
            "/api/alerts/subscriptions/native", headers=lost, json=_phone_push(),
        )
        browser = app_client.post(
            "/api/alerts/subscriptions", headers=lost,
            json=_browser_push(f"https://push.example/{uuid.uuid4()}"),
        )
        other = app_client.post(
            "/api/alerts/subscriptions/native", headers=kept, json=_phone_push(),
        )
        assert (native.status_code, browser.status_code, other.status_code) == (201, 201, 201), (
            native.text, browser.text, other.text,
        )
        user_id = app_client.get("/api/me", headers=kept).json()["user_id"]
        lost_sign_in = next(
            row["id"] for row in app_client.get("/api/me/sign-ins", headers=kept).json()
            if not row["current"]
        )

        revoked = app_client.post(f"/api/admin/sign-ins/{lost_sign_in}/revoke")

        assert revoked.status_code == 200
        assert _devices(postgres_url, user_id) == {other.json()["id"]}

    def test_a_phone_signs_itself_out_with_its_push_device(
        self, stack: Stack, app_client: httpx.Client, auth_issuer: TestIssuer, postgres_url: str,
    ) -> None:
        phone = _phone_token(
            auth_issuer, stack.person(f"leaving-phone-{uuid.uuid4()}").subject, "V2_701",
        )
        user_id = app_client.get("/api/me", headers=bearer(phone)).json()["user_id"]
        device = app_client.post(
            "/api/alerts/subscriptions/native", headers=bearer(phone), json=_phone_push(),
        )
        assert device.status_code == 201, device.text

        signed_out = app_client.post("/api/me/sign-ins/current/revoke", headers=bearer(phone))
        after = app_client.get("/api/me", headers=bearer(phone))

        assert signed_out.status_code == 200
        assert signed_out.json()["revoked_at"] is not None
        assert _devices(postgres_url, user_id) == set()
        assert after.status_code == 401

    def test_a_machine_client_cannot_sign_itself_out(
        self, app_client: httpx.Client, auth_issuer: TestIssuer,
    ) -> None:
        key = auth_issuer.mint(f"self-revoking-key-{uuid.uuid4()}")
        app_client.get("/api/me", headers=bearer(key))

        refused = app_client.post("/api/me/sign-ins/current/revoke", headers=bearer(key))

        assert refused.status_code == 400
        assert app_client.get("/api/me", headers=bearer(key)).status_code == 200

    def test_revoking_a_sign_in_ends_its_open_event_stream(
        self, stack: Stack, app_client: httpx.Client, auth_issuer: TestIssuer,
    ) -> None:
        whose = stack.person(f"streaming-phone-{uuid.uuid4()}").subject
        token = _phone_token(auth_issuer, whose, "V2_401")
        sign_in_id = next(
            row["id"]
            for row in app_client.get("/api/me/sign-ins", headers=bearer(token)).json()
            if row["current"]
        )

        with live_events(app_client, bearer(token)) as stream:
            revoked = app_client.post(f"/api/admin/sign-ins/{sign_in_id}/revoke")
            assert revoked.status_code == 200
            stream.wait_ended()


class TestOwnership:
    def test_a_new_mail_account_belongs_to_its_creator_under_the_name_they_chose(
        self, stack: Stack, app_client: httpx.Client, auth_issuer: TestIssuer, postgres_url: str,
    ) -> None:
        person = stack.person(f"creator-{uuid.uuid4()}")
        token, user_id = person.token, str(person.user_id)

        created = app_client.post(
            "/api/accounts", headers=bearer(token),
            json={
                "name": "Work", "imap_host": "imap.invalid", "imap_port": 993,
                "imap_user": "u", "imap_password": "p", "is_active": False,
            },
        )
        assert created.status_code == 201, created.text
        account_id = created.json()["id"]
        stored = asyncio.run(_rows(
            postgres_url,
            "SELECT account_owners.user_id, key_holder_id FROM accounts "
            "JOIN account_owners ON account_owners.account_id = accounts.id "
            "WHERE accounts.id = :id",
            id=account_id,
        ))
        deleted = app_client.delete(f"/api/accounts/{account_id}", headers=bearer(token))
        left = asyncio.run(_rows(
            postgres_url, "SELECT 1 FROM account_owners WHERE account_id = :id", id=account_id,
        ))

        assert created.json()["name"] == "Work"
        assert [(str(owner), str(holder)) for owner, holder in stored] == [(user_id, user_id)]
        assert deleted.status_code == 204
        assert left == []

    def test_two_users_may_give_an_account_the_same_name(
        self, stack: Stack, app_client: httpx.Client, auth_issuer: TestIssuer,
    ) -> None:
        created = []
        for _ in range(2):
            token = stack.person(f"namesake-{uuid.uuid4()}").token
            response = app_client.post(
                "/api/accounts", headers=bearer(token),
                json={
                    "name": "Personal", "imap_host": "imap.invalid", "imap_port": 993,
                    "imap_user": "u", "imap_password": "p", "is_active": False,
                },
            )
            created.append((token, response))

        assert [response.status_code for _, response in created] == [201, 201]
        for token, response in created:
            app_client.delete(f"/api/accounts/{response.json()['id']}", headers=bearer(token))

    def test_a_new_dav_account_belongs_to_its_creator(
        self, stack: Stack, app_client: httpx.Client, auth_issuer: TestIssuer, postgres_url: str,
    ) -> None:
        person = stack.person(f"dav-creator-{uuid.uuid4()}")
        token, user_id = person.token, str(person.user_id)

        created = app_client.post(
            "/api/dav-accounts", headers=bearer(token),
            json={
                "name": "Calendars", "discovery_url": f"http://{RADICALE_ALIAS}:{RADICALE_PORT}/",
                "username": f"gate-{uuid.uuid4().hex[:8]}", "password": "unused",
            },
        )
        assert created.status_code == 201, created.text
        dav_account_id = created.json()["id"]
        owners = asyncio.run(_rows(
            postgres_url,
            "SELECT user_id FROM dav_account_owners WHERE dav_account_id = :id",
            id=dav_account_id,
        ))
        deleted = app_client.delete(f"/api/dav-accounts/{dav_account_id}", headers=bearer(token))
        left = asyncio.run(_rows(
            postgres_url,
            "SELECT 1 FROM dav_account_owners WHERE dav_account_id = :id", id=dav_account_id,
        ))

        assert created.json()["name"] == "Calendars"
        assert [str(row[0]) for row in owners] == [user_id]
        assert deleted.status_code == 204
        assert left == []

    def test_the_operator_sees_how_accounts_are_doing_and_never_what_they_are_called(
        self, stack: Stack, app_client: httpx.Client,
    ) -> None:
        """With accounts of several people there, whose names the operator's
        keys do not open."""
        names = {"first": f"Private {uuid.uuid4()}", "second": f"Private {uuid.uuid4()}"}
        made: dict[str, str] = {}
        for who, name in names.items():
            token = stack.person(f"{who}-{uuid.uuid4()}").token
            created = app_client.post(
                "/api/accounts", headers=bearer(token),
                json={
                    "name": name, "imap_host": "imap.invalid", "imap_port": 993,
                    "imap_user": f"{who}@example.com", "imap_password": "p", "is_active": False,
                },
            )
            assert created.status_code == 201, created.text
            user_id = app_client.get("/api/me", headers=bearer(token)).json()["user_id"]
            made[user_id] = created.json()["id"]

        answer = app_client.get("/api/admin/accounts")
        taken = app_client.put(
            f"/api/admin/accounts/{next(iter(made.values()))}/owner",
            json={"user_id": next(iter(made))},
        )

        assert answer.status_code == 200, answer.text
        people = {person["user_id"]: person for person in answer.json()}
        for user_id, account_id in made.items():
            assert people[user_id]["locked"] is False
            assert [a["id"] for a in people[user_id]["accounts"]] == [account_id]
        assert not any(name in answer.text for name in names.values())
        assert "imap.invalid" not in answer.text
        assert taken.status_code in (404, 405), "no route gives an account to somebody else"
