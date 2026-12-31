"""
Devices with their sign-ins, what a refused access key leaves behind, and what
is left of a removed person: the shipped server as a process of its own and
the keeper as its image.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from mail_verdict_keeper.client import OutdatedError, Version
from sqlalchemy import text

from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.seal.keeper import connect_keeper
from tests.helpers.devices import Agent, Browser, Device, Phone
from tests.pg.conftest import init_database_for_url
from tests.setup.auth import NATIVE_CLIENT_ID, OWNER_SUBJECT, TestIssuer
from tests.setup.keeper import RunningKeeper
from tests.setup.postimap_schema import create_database
from tests.setup.server_process import ServerProcess

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(240)]

_DEVICES = "/api/unlock/devices"


@pytest.fixture(scope="module")
def database_url(postgres_url: str) -> str:
    """A database no other module's people are in."""
    return asyncio.run(create_database(postgres_url, f"devices_{uuid.uuid4().hex[:8]}"))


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
        tmp_path_factory.mktemp("devices"), database_url, keeper, auth_issuer,
    )
    process.start()
    yield process
    process.stop()


@pytest.fixture()
def subject() -> str:
    """A person nobody has seen before."""
    return f"person-{uuid.uuid4()}"


@pytest_asyncio.fixture()
async def owner(
    server: ServerProcess, auth_issuer: TestIssuer, db: DatabaseConnection,
) -> Phone:
    """The person the server belongs to, set up for this test."""
    phone = Phone(server.url, auth_issuer.mint(OWNER_SUBJECT))
    if (await phone.set_up()).status_code == 409:
        assert (await phone.call("POST", "/api/unlock/start-over", {"confirm": True})).is_success
        phone.user_id = None
        assert (await phone.set_up()).status_code == 200
    return phone


def _phone_sign_in(issuer: TestIssuer, subject: str) -> str:
    """One sign-in of the phone app."""
    return issuer.mint(subject, extra={
        "azp": NATIVE_CLIENT_ID, "jti": f"V2_{uuid.uuid4().hex}-at_1",
    })


def _browser_sign_in(issuer: TestIssuer, subject: str, ago: int) -> str:
    """The token of a browser the person signed in on `ago` seconds ago."""
    return issuer.mint(subject, extra={"auth_time": int(time.time()) - ago, "sid": "sso"})


async def _rows(db: DatabaseConnection, sql: str, **values: Any) -> list[Any]:
    async with db.session() as session:
        result = await session.execute(text(sql), values)
        return list(result.scalars()) if result.returns_rows else []


async def _list(device: Device) -> list[dict[str, Any]]:
    reply = await device.call("GET", _DEVICES)
    assert reply.status_code == 200, reply.text
    return list(reply.json())


async def _set_up_phone(server: ServerProcess, token: str) -> tuple[Phone, str]:
    phone = Phone(server.url, token)
    reply = await phone.set_up()
    assert reply.status_code == 200, reply.text
    return phone, reply.json()["mail_key"]


async def test_removing_a_device_ends_its_sign_in_and_ending_a_sign_in_removes_its_device(
    server: ServerProcess, auth_issuer: TestIssuer, subject: str,
) -> None:
    phone, mail_key = await _set_up_phone(server, _phone_sign_in(auth_issuer, subject))
    lost = Phone(server.url, _phone_sign_in(auth_issuer, subject))
    stolen = Phone(server.url, _phone_sign_in(auth_issuer, subject))
    for other in (lost, stolen):
        assert (await other.set_up(_DEVICES, mail_key=mail_key)).status_code == 200
    # Signed in on a third phone and left there: it is in the list too.
    idle = Phone(server.url, _phone_sign_in(auth_issuer, subject))
    assert (await idle.call("GET", "/api/me")).status_code == 200

    listed = await _list(phone)
    assert [(d["set_up"], d["signed_in"], d["current"]) for d in listed] == [
        (True, True, True), (True, True, False), (True, True, False), (False, True, False),
    ]

    assert (await phone.call("DELETE", f"{_DEVICES}/{lost.opener_id}")).status_code == 204
    gone = await lost.call("GET", "/api/me")
    assert (gone.status_code, gone.json()) == (401, {"detail": "device_revoked"})
    assert (await lost.unlock()).status_code == 403

    sign_ins = (await stolen.call("GET", "/api/me/sign-ins")).json()
    own = next(s["id"] for s in sign_ins if s["current"])
    assert (await phone.call("POST", f"/api/me/sign-ins/{own}/revoke")).status_code == 200
    assert (await stolen.unlock()).status_code == 403, "its way in went with its sign-in"
    assert (await stolen.call("GET", "/api/me")).status_code == 401

    assert (await phone.call("DELETE", f"{_DEVICES}/{listed[3]['id']}")).status_code == 204
    assert (await idle.call("GET", "/api/me")).status_code == 401
    assert [d["id"] for d in await _list(phone)] == [str(phone.opener_id)]

    # Its own sign-in by id is how the phone signs out: it stays set up.
    sign_ins = (await phone.call("GET", "/api/me/sign-ins")).json()
    own = next(s["id"] for s in sign_ins if s["current"])
    assert (await phone.call("POST", f"/api/me/sign-ins/{own}/revoke")).status_code == 200
    assert (await phone.call("GET", "/api/me")).status_code == 401
    phone.token = _phone_sign_in(auth_issuer, subject)
    assert [(d["id"], d["signed_in"]) for d in await _list(phone)] == [
        (str(phone.opener_id), True),
    ]


async def test_each_browser_is_an_entry_of_its_own_and_signing_in_again_stays_the_same_one(
    server: ServerProcess, auth_issuer: TestIssuer, subject: str,
) -> None:
    laptop = Browser(server.url, _browser_sign_in(auth_issuer, subject, 500))
    mail_key = (await laptop.set_up()).json()["mail_key"]
    library = Browser(server.url, _browser_sign_in(auth_issuer, subject, 400))
    assert (await library.set_up(_DEVICES, mail_key=mail_key, visit=True)).status_code == 200

    # The provider's session ended and the person signed in on the laptop again.
    before, laptop.token = laptop.token, _browser_sign_in(auth_issuer, subject, 10)
    assert [(d["visit"], d["set_up"]) for d in await _list(laptop)] == [
        (False, True), (True, True),
    ]
    assert (await Browser(server.url, before).call("GET", "/api/me")).status_code == 401

    # Signing out ends the visit with its sign-in, and nobody else's.
    assert (await library.call("POST", "/api/unlock/sign-out")).status_code == 204
    assert (await library.call("GET", "/api/me")).status_code == 401
    assert len(await _list(laptop)) == 1


async def test_a_device_is_listed_under_the_name_it_sends(
    server: ServerProcess, auth_issuer: TestIssuer, subject: str,
) -> None:
    phone, _ = await _set_up_phone(server, _phone_sign_in(auth_issuer, subject))
    # A sign-in names itself on its very first request, before anything is set up.
    token = _phone_sign_in(auth_issuer, subject)

    class Named(Phone):
        def _headers(self, path: str) -> dict[str, str]:
            return {**self.headers, "X-Device-Name": "Pixel 8"}

    named = Named(server.url, token)
    assert (await named.call("GET", "/api/me")).status_code == 200
    assert [d["label"] for d in await _list(phone)] == ["a phone", "Pixel 8"]
    newcomer = Named(server.url, _phone_sign_in(auth_issuer, f"new-{subject}"))
    assert (await newcomer.call("GET", "/api/me")).status_code == 200, "nobody's keys exist yet"


async def test_what_an_access_key_was_refused_is_told_at_once_or_after_the_unlock(
    server: ServerProcess, keeper: RunningKeeper, auth_issuer: TestIssuer, subject: str,
    db: DatabaseConnection,
) -> None:
    phone, _ = await _set_up_phone(server, _phone_sign_in(auth_issuer, subject))
    keys = [f"key-{uuid.uuid4()}" for _ in range(2)]
    for key in keys:
        await _rows(
            db, "INSERT INTO user_identities (subject, user_id, access, scopes) "
            "VALUES (:s, :u, 'scoped', '{calendar:read}')", s=key, u=phone.user_id,
        )

    async def refused(key: str) -> None:
        reply = await Agent(server.url, auth_issuer.mint(key)).call("GET", "/api/accounts")
        assert (reply.status_code, reply.json()["detail"]) == (403, "scope_required")

    async def alerted(key: str) -> int:
        return len(await _rows(
            db, "SELECT id FROM alerts WHERE user_id = :u AND kind = 'access_key_refused' "
            "AND dedupe_key LIKE :k", u=phone.user_id, k=f"%{key}%",
        ))

    events = "SELECT detail IS NULL FROM access_key_events WHERE subject = :s"
    await refused(keys[0])
    assert await _rows(db, events, s=keys[0]) == [False] and await alerted(keys[0]) == 1

    server.stop()
    keeper.forget()
    server.start()
    await refused(keys[1])
    await refused(keys[1])
    assert await _rows(db, events, s=keys[1]) == [True], "known, and not what exactly"
    assert await alerted(keys[1]) == 0
    assert (await phone.unlock()).status_code == 200
    async with asyncio.timeout(30):
        while not await alerted(keys[1]):
            await asyncio.sleep(0.2)
    assert await _rows(db, events, s=keys[1]) == [False]


async def test_after_an_outage_a_device_learns_since_when_nothing_was_done(
    server: ServerProcess, keeper: RunningKeeper, auth_issuer: TestIssuer, subject: str,
) -> None:
    phone, _ = await _set_up_phone(server, _phone_sign_in(auth_issuer, subject))
    server.stop()
    keeper.forget()
    down = datetime.now(UTC)
    since = []
    for _ in range(2):
        # Restarted once more while still locked: the outage began when it began.
        server.start()
        state = (await phone.call("GET", "/api/unlock/state")).json()
        assert state["locked"]
        since.append(state["locked_since"])
        server.stop()
    server.start()
    assert since[0] is not None and since[0] == since[1]
    assert down - timedelta(minutes=2) < datetime.fromisoformat(since[0]) < down

    assert (await phone.unlock()).status_code == 200
    assert (await phone.call("GET", "/api/unlock/state")).json()["locked_since"] is None
    latest = (await phone.call("GET", "/api/unlock/history")).json()[0]
    assert (latest["cause"], latest["locked_since"]) == ("cold_start", since[0])


async def test_an_admin_manages_somebody_s_access_key_whose_name_only_they_can_read(
    server: ServerProcess, auth_issuer: TestIssuer, subject: str, owner: Phone,
) -> None:
    phone, _ = await _set_up_phone(server, _phone_sign_in(auth_issuer, subject))
    key = f"key-{uuid.uuid4()}"
    subjects = f"/api/admin/users/{phone.user_id}/subjects"
    made = await owner.call("POST", subjects, {
        "subject": key, "label": "Kitchen tablet", "access": "scoped",
        "scopes": ["calendar:read"],
    })
    assert made.status_code == 201, made.text
    changed = await owner.call("PATCH", f"{subjects}/{key}", {"scopes": ["contacts:read"]})
    assert changed.status_code == 200, changed.text

    async def label(device: Phone, path: str) -> str | None:
        reply = await device.call("GET", path)
        assert reply.status_code == 200, reply.text
        return next(str(k["label"]) if k["label"] else None
                    for k in reply.json() if k["subject"] == key)

    assert await label(phone, "/api/me/access-keys") == "Kitchen tablet"
    assert await label(owner, "/api/admin/access-keys") is None
    for path in ("/api/admin/users", "/api/admin/sign-ins"):
        assert (await owner.call("GET", path)).status_code == 200, path
    assert (await owner.call("DELETE", f"{subjects}/{key}")).status_code == 200


async def test_the_page_about_the_operator_says_when_the_server_itself_holds_a_key(
    server: ServerProcess, auth_issuer: TestIssuer, subject: str, owner: Phone,
) -> None:
    phone, _ = await _set_up_phone(server, _phone_sign_in(auth_issuer, subject))
    view = (await phone.call("GET", "/api/unlock/operator-view")).json()
    assert view["now"] is None and view["parts"]

    early = f"early-{subject}"
    made = (await owner.call("POST", "/api/admin/users", {
        "subject": early, "display_name": "Early",
    })).json()
    placed = await owner.call("POST", f"/api/admin/users/{made['id']}/custody")
    assert placed.status_code == 204, placed.text
    prepared, _ = await _set_up_phone(server, _phone_sign_in(auth_issuer, early))
    assert (await prepared.call("GET", "/api/unlock/operator-view")).json()["now"]


async def test_a_removed_person_leaves_nothing_that_opens(
    server: ServerProcess, keeper: RunningKeeper, auth_issuer: TestIssuer, subject: str,
    owner: Phone, db: DatabaseConnection,
) -> None:
    # One mailbox set aside, and the one in use.
    first, _ = await _set_up_phone(server, _phone_sign_in(auth_issuer, subject))
    over = await first.call("POST", "/api/unlock/start-over", {"confirm": True})
    assert over.status_code == 200, over.text
    phone, _ = await _set_up_phone(server, _phone_sign_in(auth_issuer, subject))
    people = {"a": first.user_id, "b": phone.user_id}
    listed = {u["id"]: u for u in (await owner.call("GET", "/api/admin/users")).json()}
    assert listed[first.user_id]["parked_for"] == phone.user_id
    assert listed[first.user_id]["parked_at"] and listed[phone.user_id]["parked_for"] is None

    kept = {
        table: await _rows(
            db, f"SELECT row_to_json(t)::text FROM {table} t WHERE {column} IN (:a, :b)", **people,
        )
        for table, column in (
            ("key_holders", "id"), ("users", "id"), ("openers", "user_id"),
            ("person_keys", "user_id"),
        )
    }
    assert all(len(rows) >= 2 for rows in kept.values()), "a backup of everybody's rows"

    removed = await owner.call("DELETE", f"/api/admin/users/{phone.user_id}")
    assert removed.status_code == 204, removed.text
    for table, column in (("key_holders", "id"), ("users", "id"), ("openers", "user_id"),
                          ("person_keys", "user_id")):
        left = f"SELECT 1 FROM {table} WHERE {column} IN (:a, :b)"
        assert await _rows(db, left, **people) == [], table

    # The keeper gives nothing for the versions of the backup, neither to
    # whoever asks it nor, with the rows put back, to a device of the person.
    client, _ = await connect_keeper(keeper.config, 0)
    try:
        for row in map(json.loads, kept["key_holders"]):
            wrapped = [
                {"kind": "person", "id": key["wrap_id"], "key": base64.b64encode(
                    bytes.fromhex(key["wrapped"].removeprefix("\\x"))).decode()}
                for key in map(json.loads, kept["person_keys"]) if key["user_id"] == row["id"]
            ]
            assert wrapped
            with pytest.raises(OutdatedError):
                await client.keys(row["id"], Version(row["generation"], row["key_id"]), wrapped)
    finally:
        await client.http.aclose()
    for table, column in (("key_holders", "id"), ("users", "id"), ("openers", "user_id"),
                          ("person_keys", "user_id")):
        for row in sorted(kept[table], key=lambda r: json.loads(r).get("parked_for") is not None):
            await _rows(
                db, f"INSERT INTO {table} SELECT * FROM json_populate_record(NULL::{table}, :r)",
                # The sign-ins are gone as well; a way in does not need its own.
                r=json.dumps({**json.loads(row), "sign_in_id": None}),
            )
    # To the server that is a database behind the keeper: nothing opens, and
    # nothing is said about the secret.
    assert (await phone.unlock()).status_code == 503
    for table, column in (("person_keys", "user_id"), ("openers", "user_id"), ("users", "id"),
                          ("key_holders", "id")):
        await _rows(db, f"DELETE FROM {table} WHERE {column} IN (:a, :b)", **people)
