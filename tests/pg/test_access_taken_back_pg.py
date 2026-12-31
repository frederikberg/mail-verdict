"""
What stops when access is taken back: an agent key whose access key an
administrator widens, a mailbox set aside, a removed phone, an agent key whose
access key is gone. The shipped server as a process of its own and the keeper
as its image. Every phone of a person shares one sign-in here
(`auth.native_sign_in_handle: subject`).
"""

from __future__ import annotations

import asyncio
import base64
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text

from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import DavAccount
from tests.helpers.devices import Agent, Phone
from tests.helpers.enrolment import key_service, mailbox
from tests.helpers.mail_rows import insert_row
from tests.pg.conftest import init_database_for_url
from tests.pg.test_unlock_pg import _everything_restarts, _one, _reads, _state, _until_reads
from tests.setup.auth import NATIVE_CLIENT_ID, OWNER_SUBJECT, TestIssuer
from tests.setup.keeper import RunningKeeper
from tests.setup.postimap_schema import create_database
from tests.setup.server_process import ServerProcess

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(240)]

_DEVICES = "/api/unlock/devices"
_AGENT_KEYS = "/api/unlock/agent-keys"
_REQUIRED = (403, {"detail": "device_required"})


@pytest.fixture(scope="module")
def database_url(postgres_url: str) -> str:
    """A database no other module's people are in."""
    return asyncio.run(create_database(postgres_url, f"taken_{uuid.uuid4().hex[:8]}"))


@pytest_asyncio.fixture()
async def db(database_url: str) -> AsyncIterator[DatabaseConnection]:
    """A connection of the test's own, to look at and change rows."""
    connection = await init_database_for_url(database_url)
    try:
        yield connection
    finally:
        await connection.close()


@pytest.fixture(scope="module")
def server(
    database_url: str, keeper: RunningKeeper, auth_issuer: TestIssuer,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[ServerProcess]:
    """The server, running."""
    process = ServerProcess(
        tmp_path_factory.mktemp("taken"), database_url, keeper, auth_issuer,
        environment={
            "MAIL_VERDICT_AUTH_NATIVE_SIGN_IN_HANDLE": "subject",
            "MAIL_VERDICT_AUTH_PRINCIPAL_CACHE_SECONDS": "0",
        },
    )
    process.start()
    yield process
    process.stop()


_owner: list[Phone] = []


@pytest_asyncio.fixture()
async def owner(server: ServerProcess, auth_issuer: TestIssuer) -> Phone:
    """The administrator, on one phone for the whole module."""
    if not _owner:
        phone = Phone(server.url, auth_issuer.mint(OWNER_SUBJECT))
        assert (await phone.set_up()).status_code == 200
        _owner.append(phone)
    if await _reads(_owner[0]) == 423:
        assert (await _owner[0].unlock()).status_code == 200
        await _until_reads(_owner[0])
    return _owner[0]


@pytest.fixture()
def somebody(auth_issuer: TestIssuer) -> str:
    """The phone app's sign-in of a person nobody has seen before."""
    return auth_issuer.mint(f"person-{uuid.uuid4()}", extra={"azp": NATIVE_CLIENT_ID})


@pytest_asyncio.fixture()
async def phone(server: ServerProcess, somebody: str) -> Phone:
    """That person, set up on a first phone."""
    first = Phone(server.url, somebody)
    assert (await first.set_up()).status_code == 200
    return first


class _Key:
    """An access key of a person, which an administrator attached."""

    def __init__(self, admin: Phone, person: Phone, issuer: TestIssuer) -> None:
        self.admin, self.person = admin, person
        self.subject = f"machine-{uuid.uuid4()}"
        self.sign_in = issuer.mint(self.subject)
        self.path = f"/api/admin/users/{person.user_id}/subjects"
        self.key_id = ""

    async def attach(self, **grant: Any) -> None:
        reply = await self.admin.call("POST", self.path, {"subject": self.subject, **grant})
        assert reply.status_code == 201, reply.text

    async def change(self, **grant: Any) -> None:
        reply = await self.admin.call("PATCH", f"{self.path}/{self.subject}", grant)
        assert reply.status_code == 200, reply.text

    async def remove(self) -> None:
        reply = await self.admin.call("DELETE", f"{self.path}/{self.subject}")
        assert reply.status_code == 200, reply.text

    async def agent(self) -> Agent:
        """An agent with the agent key its person makes for it."""
        made = await self.person.call(
            "POST", _AGENT_KEYS, {"subject": self.subject, **await self.person.proof()},
        )
        assert made.status_code == 200, made.text
        self.key_id = made.json()["id"]
        return Agent(self.person.url, self.sign_in, made.json()["agent_key"])


async def _answer(agent: Agent, path: str) -> tuple[int, Any]:
    reply = await agent.call("GET", path)
    return reply.status_code, reply.json() if reply.status_code == 403 else None


_EVERY_CALENDAR = {"access": "scoped", "scopes": ["calendar:read"]}
_NO_CALENDAR = {
    "access": "scoped", "scopes": ["calendar:read", "calendar:write"], "calendar_write_ids": [],
}


@pytest.mark.parametrize(("made_for", "widened", "reach"), [
    (_EVERY_CALENDAR, {"access": "full"}, "/api/accounts"),
    (_EVERY_CALENDAR, {"scopes": ["calendar:read", "contacts:read"]}, "/api/addressbooks"),
    (_NO_CALENDAR, {"calendar_write_ids": None}, "/api/calendars"),
])
async def test_an_agent_key_ends_when_an_administrator_widens_its_access_key(
    owner: Phone, phone: Phone, auth_issuer: TestIssuer, made_for: dict[str, Any],
    widened: dict[str, Any], reach: str,
) -> None:
    key = _Key(owner, phone, auth_issuer)
    await key.attach(**made_for)
    agent = await key.agent()
    assert await _answer(agent, "/api/calendars") == (200, None)

    await key.change(**widened)
    assert await _answer(agent, reach) == _REQUIRED
    # Its person sees that there is none, and makes the next one on a device.
    assert (await phone.call("GET", _AGENT_KEYS)).json() == []
    assert await _answer(await key.agent(), reach) == (200, None)


async def test_widening_an_access_key_in_the_database_opens_no_mail(
    owner: Phone, phone: Phone, auth_issuer: TestIssuer, db: DatabaseConnection,
) -> None:
    key = _Key(owner, phone, auth_issuer)
    await key.attach(**_EVERY_CALENDAR)
    agent = await key.agent()
    assert await _answer(agent, "/api/calendars") == (200, None)
    await _one(
        db, "UPDATE user_identities SET access = 'full', scopes = '{}' WHERE subject = :s",
        s=key.subject,
    )
    assert await _answer(agent, "/api/accounts") == _REQUIRED


async def test_an_agent_key_does_not_come_back_with_an_access_key_attached_anew(
    owner: Phone, phone: Phone, auth_issuer: TestIssuer,
) -> None:
    key = _Key(owner, phone, auth_issuer)
    await key.attach(**_EVERY_CALENDAR)
    agent = await key.agent()
    await key.remove()
    await key.attach(access="scoped", scopes=["calendar:read", "contacts:read"])
    assert await _answer(agent, "/api/calendars") == _REQUIRED


async def test_an_agent_key_stays_when_its_access_key_is_narrowed_or_its_person_widens_it(
    owner: Phone, phone: Phone, auth_issuer: TestIssuer,
) -> None:
    key = _Key(owner, phone, auth_issuer)
    await key.attach(access="scoped", scopes=["calendar:read", "contacts:read"])
    agent = await key.agent()
    await key.change(scopes=["calendar:read"])
    assert await _answer(agent, "/api/calendars") == (200, None)

    own = _Key(owner, owner, auth_issuer)
    await own.attach(**_EVERY_CALENDAR)
    agent = await own.agent()
    await own.change(scopes=["calendar:read", "contacts:read"])
    assert await _answer(agent, "/api/addressbooks") == (200, None)


async def _register(phone: Phone) -> str:
    """Have a phone take notifications, as its helper app does."""
    reply = await phone.call("POST", "/api/alerts/subscriptions", {
        "endpoint": f"https://push.invalid/{uuid.uuid4()}", "label": "a phone", "read_sync": True,
        "keys": {
            "p256dh": base64.urlsafe_b64encode(b"\x04" + b"1" * 64).decode(),
            "auth": base64.urlsafe_b64encode(b"2" * 16).decode(),
        },
    })
    assert reply.status_code == 201, reply.text
    return str(reply.json()["id"])


_PUSH = "SELECT count(*) FROM push_subscriptions WHERE user_id = :u"


async def test_a_removed_phone_takes_no_notifications_where_phones_share_a_sign_in(
    server: ServerProcess, somebody: str, phone: Phone, db: DatabaseConnection,
) -> None:
    stolen = Phone(server.url, somebody)
    asked = (await stolen.set_up("/api/unlock/approvals")).json()
    approved = await phone.call(
        "POST", f"/api/unlock/approvals/{asked['id']}/approve",
        {"digits": asked["digits"], **await phone.proof(asked["copy"])},
    )
    assert approved.status_code == 204, approved.text
    assert (await stolen.unlock()).status_code == 200
    kept, gone = await _register(phone), await _register(stolen)
    shared = "SELECT count(DISTINCT sign_in_id) FROM push_subscriptions WHERE user_id = :u"
    assert await _one(db, shared, u=phone.user_id) == 1

    removed = await phone.call("DELETE", f"{_DEVICES}/{stolen.opener_id}")
    assert removed.status_code == 204, removed.text
    listed = (await phone.call("GET", "/api/alerts/subscriptions")).json()
    # The phone that stays goes on taking them, without doing anything.
    assert [s["id"] for s in listed] == [kept] and gone != kept
    assert await _one(db, _PUSH, u=phone.user_id) == 1


async def _running(db: DatabaseConnection, user_id: str | None) -> list[str]:
    """Which of a person's mail and calendar accounts are in use, by id."""
    async with db.session() as session:
        rows = await session.scalars(text(
            "SELECT a.id::text FROM accounts a JOIN account_owners o ON o.account_id = a.id "
            "WHERE o.user_id = :u AND a.is_active UNION ALL "
            "SELECT a.id::text FROM dav_accounts a "
            "JOIN dav_account_owners o ON o.dav_account_id = a.id "
            "WHERE o.user_id = :u AND a.is_active"
        ), {"u": user_id})
        return sorted(rows)


async def test_a_mailbox_set_aside_stops_and_goes_on_when_it_is_brought_back(
    server: ServerProcess, somebody: str, phone: Phone, owner: Phone, db: DatabaseConnection,
    database_url: str, keeper: RunningKeeper,
) -> None:
    old_id = phone.user_id
    assert old_id is not None
    person = uuid.UUID(old_id)
    async with key_service(db, database_url, keeper) as (keys, held):
        mail, _ = await mailbox(db, keys, held, person, active=True)
        paused, _ = await mailbox(db, keys, held, person, name="paused")
        calendar = uuid.uuid4()
        async with db.session() as session:
            new = await keys.new_account(session, person, calendar, dav=True)
            await insert_row(
                session, DavAccount, id=calendar, name="calendar", key_holder_id=person,
                url="https://dav.invalid/", is_active=True,
            )
            session.add_all(new.rows)
    in_use = sorted([str(mail), str(calendar)])
    assert await _running(db, old_id) == in_use
    await _register(phone)

    async def server_holds(user_id: str) -> bool:
        people = (await owner.call("GET", "/api/admin/accounts")).json()
        return next(not p["locked"] for p in people if p["user_id"] == user_id)

    assert await server_holds(old_id)
    late = Phone(server.url, somebody)
    over = await late.call("POST", "/api/unlock/start-over", {"confirm": True})
    assert over.status_code == 200, over.text
    assert await _running(db, old_id) == []
    assert not await server_holds(old_id)
    assert await _one(db, _PUSH, u=old_id) == 0
    # The keeper still has them, and the server does not fetch them again.
    await asyncio.sleep(7)
    assert not await server_holds(old_id)

    assert (await late.set_up()).status_code == 200
    await _register(late)
    parked = f"/api/unlock/parked/{old_id}/open"
    opened = await phone.call("POST", parked, await phone.sealed())
    assert opened.status_code == 204, opened.text
    assert (await phone.unlock()).status_code == 200
    accounts = await phone.call("GET", "/api/accounts")
    assert accounts.status_code == 200, accounts.text
    # What its person had paused before stays paused.
    assert {a["id"]: a["is_active"] for a in accounts.json()} == {
        str(mail): True, str(paused): False,
    }
    assert await _running(db, old_id) == in_use
    # The one used in between is at rest now, in its place.
    assert [p["id"] for p in (await _state(phone))["parked"]] == [late.user_id]
    assert await _one(db, _PUSH, u=late.user_id) == 0


@pytest.mark.parametrize("ends", ["removed", "signed out"])
async def test_an_agent_key_without_an_access_key_is_shown_and_opens_nothing(
    server: ServerProcess, keeper: RunningKeeper, owner: Phone, phone: Phone,
    auth_issuer: TestIssuer, db: DatabaseConnection, ends: str,
) -> None:
    key = _Key(owner, phone, auth_issuer)
    await key.attach(access="full")
    agent = await key.agent()
    assert await _answer(agent, "/api/accounts") == (200, None)
    way_id = await _one(db, "SELECT opener_id FROM device_sessions WHERE id = :i", i=key.key_id)
    assert agent.agent_key is not None
    agent_way = Phone(server.url, phone.token)
    agent_way.opener_id = way_id
    agent_way.secret = base64.urlsafe_b64decode(agent.agent_key.split(".")[2] + "=")
    assert (await agent_way.unlock()).status_code == 200

    if ends == "removed":
        await key.remove()
    else:
        [own] = (await phone.call("GET", "/api/me/access-keys")).json()
        out = await phone.call("POST", f"/api/me/sign-ins/{own['sign_in_id']}/revoke")
        assert out.is_success, out.text
    [left] = (await phone.call("GET", _AGENT_KEYS)).json()
    assert (left["id"], left["subject"], left["can_unlock"]) == (key.key_id, key.subject, False)
    assert (await _state(phone))["ways_in"]["agent_keys"] == 0
    assert (await agent_way.unlock()).status_code == 403

    # It is no way back in: the only device beside it stays.
    await _one(db, "DELETE FROM openers WHERE kind = 'mail_key' AND user_id = :u", u=phone.user_id)
    last = await phone.call("DELETE", f"{_DEVICES}/{phone.opener_id}")
    assert (last.status_code, last.json()) == (409, {"detail": "last_way_in"})

    # Nor does it unlock the server after an outage.
    _everything_restarts(server, keeper)
    assert (await agent_way.unlock()).status_code == 403
    assert (await phone.unlock()).status_code == 200
    await _until_reads(phone)
    gone = await phone.call("DELETE", f"{_AGENT_KEYS}/{key.key_id}")
    assert gone.status_code == 204, gone.text
    assert (await phone.call("GET", _AGENT_KEYS)).json() == []


async def test_a_full_agent_key_that_was_limited_waits_for_a_device(
    owner: Phone, phone: Phone, auth_issuer: TestIssuer, db: DatabaseConnection,
) -> None:
    key = _Key(owner, phone, auth_issuer)
    await key.attach(access="full")
    agent = await key.agent()
    await key.change(**_EVERY_CALENDAR)
    assert await _answer(agent, "/api/calendars") == (200, None)
    [listed] = (await phone.call("GET", _AGENT_KEYS)).json()
    assert listed["can_unlock"] is False
    # Widened again by the administrator, it has to be made anew, and what is
    # left of the old one goes.
    await key.change(access="full")
    assert await _answer(agent, "/api/accounts") == _REQUIRED
    assert await _answer(await key.agent(), "/api/accounts") == (200, None)
    ways = "SELECT count(*) FROM openers WHERE user_id = :u AND kind = 'agent'"
    assert await _one(db, ways, u=phone.user_id) == 1


async def test_a_named_access_key_is_limited_while_its_person_is_locked(
    server: ServerProcess, keeper: RunningKeeper, phone: Phone, owner: Phone,
    auth_issuer: TestIssuer,
) -> None:
    key = _Key(owner, phone, auth_issuer)
    await key.attach(access="full", label="Kitchen tablet")
    _everything_restarts(server, keeper)
    assert (await owner.unlock()).status_code == 200
    await _until_reads(owner)

    await key.change(**_EVERY_CALENDAR)
    named = await owner.call("PATCH", f"{key.path}/{key.subject}", {"label": "Another"})
    assert (named.status_code, named.json()) == (423, {"detail": "locked"})

    assert (await phone.unlock()).status_code == 200
    await _until_reads(phone)
    [own] = (await phone.call("GET", "/api/me/access-keys")).json()
    assert (own["label"], own["access"]) == ("Kitchen tablet", "scoped")
