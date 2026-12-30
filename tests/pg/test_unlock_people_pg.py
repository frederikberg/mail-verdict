"""
Agent keys, changing all locks, custody and starting over, as docs/unlock.md
says: the shipped server as a process of its own and the keeper as its image.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text

from mail_verdict.database.connection import DatabaseConnection
from tests.helpers.devices import Agent, Browser, Device, Phone
from tests.pg.conftest import init_database_for_url
from tests.pg.test_unlock_pg import _everything_restarts, _one, _reads, _state, _until_reads
from tests.setup.auth import OWNER_SUBJECT, TestIssuer
from tests.setup.keeper import RunningKeeper
from tests.setup.postimap_schema import create_database
from tests.setup.server_process import ServerProcess

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(400)]

_DEVICES = "/api/unlock/devices"
_HISTORY = "/api/unlock/history"


@pytest.fixture(scope="module")
def database_url(postgres_url: str) -> str:
    """A database no other module's people are in."""
    return asyncio.run(create_database(postgres_url, f"people_{uuid.uuid4().hex[:8]}"))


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
        tmp_path_factory.mktemp("unlock"), database_url, keeper, auth_issuer,
    )
    process.start()
    yield process
    process.stop()


@pytest.fixture()
def somebody(auth_issuer: TestIssuer) -> str:
    """The sign-in of a person nobody has seen before."""
    return auth_issuer.mint(f"person-{uuid.uuid4()}", email="dad@example.com", name="Dad")


async def _access_key(
    db: DatabaseConnection, issuer: TestIssuer, user_id: str, *, scopes: list[str] | None = None,
) -> tuple[str, str]:
    """An access key of a person as an admin attaches it: its subject and a
    sign-in of it."""
    subject = f"machine-{uuid.uuid4()}"
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO user_identities (subject, user_id, access, scopes) "
                "VALUES (:s, :u, :access, :scopes)"
            ),
            {
                "s": subject, "u": user_id, "access": "scoped" if scopes else "full",
                "scopes": scopes or [],
            },
        )
    return subject, issuer.mint(subject)


async def _until(condition: Any) -> None:
    async with asyncio.timeout(40):
        while not await condition():
            await asyncio.sleep(0.2)


async def test_an_agent_key_is_the_agent_s_second_proof_and_unlocks_by_itself(
    server: ServerProcess, keeper: RunningKeeper, somebody: str, db: DatabaseConnection,
    auth_issuer: TestIssuer,
) -> None:
    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    assert phone.user_id is not None
    subject, sign_in = await _access_key(db, auth_issuer, phone.user_id)

    bare = await phone.call("POST", "/api/unlock/agent-keys", {"subject": subject})
    assert (bare.status_code, bare.json()) == (403, {"detail": "proof_refused"})
    made = await phone.call(
        "POST", "/api/unlock/agent-keys", {"subject": subject, **await phone.proof()},
    )
    assert made.status_code == 200, made.text
    agent = Agent(server.url, sign_in, made.json()["agent_key"])
    assert (await agent.call("GET", _HISTORY)).status_code == 200
    assert (await Agent(server.url, sign_in).call("GET", _HISTORY)).status_code == 403
    # The key goes with the sign-in it was made for and no other.
    assert (await Agent(server.url, somebody, agent.agent_key).call("GET", _HISTORY)).json() == {
        "detail": "device_required",
    }
    listed = (await phone.call("GET", "/api/unlock/agent-keys")).json()
    assert [(k["subject"], k["can_unlock"]) for k in listed] == [(subject, True)]
    # An agent lets nobody else in.
    assert (await agent.call("POST", "/api/unlock/mail-key", {})).status_code == 403

    # After a total outage at night the agent's own call brings the keys back.
    _everything_restarts(server, keeper)
    assert (await phone.call("GET", _HISTORY)).status_code == 423
    woke = await agent.call("GET", _HISTORY)
    assert woke.status_code == 200, woke.text
    assert [(e["cause"], e["kind"]) for e in woke.json()][0] == ("cold_start", "agent")
    assert await _reads(phone) == 200

    gone = await phone.call("DELETE", f"/api/unlock/agent-keys/{made.json()['id']}")
    assert gone.status_code == 204, gone.text
    assert (await agent.call("GET", _HISTORY)).status_code == 403


async def test_an_agent_key_limited_to_calendars_cannot_unlock(
    server: ServerProcess, keeper: RunningKeeper, somebody: str, db: DatabaseConnection,
    auth_issuer: TestIssuer,
) -> None:
    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    assert phone.user_id is not None
    subject, sign_in = await _access_key(
        db, auth_issuer, phone.user_id, scopes=["calendar:read"],
    )
    made = await phone.call(
        "POST", "/api/unlock/agent-keys", {"subject": subject, **await phone.proof()},
    )
    assert made.status_code == 200, made.text
    agent = Agent(server.url, sign_in, made.json()["agent_key"])
    calendars = "/api/calendars"
    assert (await Agent(server.url, sign_in).call("GET", calendars)).json() == {
        "detail": "device_required",
    }
    assert (await agent.call("GET", calendars)).status_code == 200
    # Its grant still holds it to calendars.
    assert (await agent.call("GET", _HISTORY)).json()["detail"] == "scope_required"

    _everything_restarts(server, keeper)
    paused = await agent.call("GET", calendars)
    assert (paused.status_code, paused.json()) == (423, {"detail": "locked"})
    assert (await phone.unlock()).status_code == 200

    async def answered() -> bool:
        return (await agent.call("GET", calendars)).status_code == 200

    await _until(answered)


async def test_changing_all_locks_removes_a_device_and_seals_everything_again(
    server: ServerProcess, keeper: RunningKeeper, somebody: str, db: DatabaseConnection,
) -> None:
    phone = Phone(server.url, somebody)
    mail_key = (await phone.set_up()).json()["mail_key"]
    stolen = Phone(server.url, somebody)
    assert (await stolen.set_up("/api/unlock/devices", mail_key=mail_key)).status_code == 200
    current = (
        "SELECT encode(key_id, 'hex') FROM person_keys "
        "WHERE user_id = :u AND purpose = 'seal' AND retired_at IS NULL"
    )
    before = await _one(db, current, u=phone.user_id)

    change = "/api/unlock/locks/change"
    bare = await phone.call("POST", change, {"remove": [str(stolen.opener_id)]})
    assert (bare.status_code, bare.json()) == (403, {"detail": "proof_refused"})
    done = await phone.call(
        "POST", change, {"remove": [str(stolen.opener_id)], **await phone.proof()},
    )
    assert done.status_code == 204, done.text
    assert await _reads(stolen) == 403
    assert (await stolen.unlock()).status_code == 403

    after = await _one(db, current, u=phone.user_id)
    assert after != before
    # What was sealed before is read while it is sealed again, and after.
    labels = [d["label"] for d in (await phone.call("GET", _DEVICES)).json()]
    assert labels == ["a phone"]

    async def sealed_again() -> bool:
        retired = await _one(
            db, "SELECT count(*) FROM person_keys WHERE user_id = :u AND retired_at IS NOT NULL",
            u=phone.user_id,
        )
        return retired == 0

    await _until(sealed_again)
    names = await _one(
        db, "SELECT encode(substring(label from 4 for 8), 'hex') FROM openers WHERE id = :o",
        o=phone.opener_id,
    )
    assert names == after
    assert [d["label"] for d in (await phone.call("GET", _DEVICES)).json()] == ["a phone"]

    # From nothing, the new keys open with the ways in that stayed.
    _everything_restarts(server, keeper)
    assert (await phone.unlock()).status_code == 200
    await _until_reads(phone)
    assert [d["label"] for d in (await phone.call("GET", _DEVICES)).json()] == ["a phone"]
    late = Browser(server.url, somebody)
    assert (await late.set_up("/api/unlock/devices", mail_key=mail_key)).status_code == 200


async def test_custody_holds_a_person_until_they_have_two_proven_ways_in(
    server: ServerProcess, keeper: RunningKeeper, somebody: str, db: DatabaseConnection,
    auth_issuer: TestIssuer,
) -> None:
    owner = Phone(server.url, auth_issuer.mint(OWNER_SUBJECT))
    first = await owner.set_up()
    assert first.status_code == 200, first.text
    person = Device(server.url, somebody)
    user_id = (await person.call("GET", "/api/me")).json()["user_id"]

    async def operator_sees() -> dict[str, Any]:
        people = (await owner.call("GET", "/api/admin/unlock")).json()
        return next(dict(p) for p in people if p["user_id"] == user_id)

    assert (await operator_sees())["person"] == "new"
    placed = await owner.call("POST", f"/api/admin/users/{user_id}/custody")
    assert placed.status_code == 204, placed.text
    again = await owner.call("POST", f"/api/admin/users/{user_id}/custody")
    assert (again.status_code, again.json()) == (409, {"detail": "already_set_up"})
    seen = await operator_sees()
    assert (seen["person"], seen["locked"], seen["ways_in"]) == ("custody", False, 0)

    # They have no device: after an outage the server unlocks them itself.
    _everything_restarts(server, keeper)
    assert (await owner.unlock()).status_code == 200
    await _until_reads(owner)

    async def unlocked_again() -> bool:
        return (await operator_sees())["locked"] is False

    await _until(unlocked_again)

    # Their first sign-in: the same set-up as anybody's, and they read at once.
    assert (await _state(person))["person"] == "custody"
    browser = Browser(server.url, somebody)
    made = await browser.set_up()
    assert made.status_code == 200, made.text
    assert await _reads(browser) == 200
    state = await _state(browser)
    assert (state["person"], state["ways_in"]["custody"], state["ways_in"]["proven"]) == (
        "custody", True, 1,
    )

    # They stop there, for however long. Nothing is taken away, and they are
    # still nobody's to unlock.
    generation = "SELECT generation FROM key_holders WHERE id = :u"
    held = await _one(db, generation, u=user_id)
    _everything_restarts(server, keeper)
    assert (await owner.unlock()).status_code == 200
    await _until_reads(owner)
    await _until(unlocked_again)
    assert (await browser.unlock()).status_code == 200
    await _until_reads(browser)
    assert (await _state(browser))["person"] == "custody"

    # The second proven way in ends it, and all locks change.
    proven = await browser.call(
        "POST", "/api/unlock/mail-key/prove", {"mail_key": made.json()["mail_key"]},
    )
    assert proven.status_code == 200, proven.text
    state = await _state(browser)
    assert (state["person"], state["ways_in"]["custody"]) == ("set_up", False)
    assert await _one(
        db, "SELECT count(*) FROM openers WHERE user_id = :u AND kind = 'custody'", u=user_id,
    ) == 0
    assert await _one(db, generation, u=user_id) > held
    assert await _reads(browser) == 200

    # From now on the server cannot open their mail by itself.
    _everything_restarts(server, keeper)
    assert (await owner.unlock()).status_code == 200
    await _until_reads(owner)
    await asyncio.sleep(8)
    seen = await operator_sees()
    assert (seen["person"], seen["locked"], seen["waiting_for_device"]) == ("set_up", True, True)
    # Read without anybody's key: the browser and the proven Mail Key.
    assert seen["ways_in"] == 2
    assert (await browser.unlock()).status_code == 200
    await _until_reads(browser)


@asynccontextmanager
async def _told_that_devices_changed(device: Device) -> AsyncIterator[None]:
    """Hold the device's event stream open and see `devices.changed` come."""
    async with (
        httpx.AsyncClient(base_url=device.url, timeout=30) as client,
        client.stream("GET", "/api/events", headers={
            "Authorization": f"Bearer {device.token}", **device.headers,
        }) as stream,
    ):
        assert stream.status_code == 200
        lines = stream.aiter_lines()
        await anext(lines)
        yield
        async with asyncio.timeout(15):
            async for line in lines:
                if line == "event: devices.changed":
                    return
    raise AssertionError("the stream ended without devices.changed")


async def test_starting_over_parks_the_mailbox_and_an_old_way_in_brings_it_back(
    server: ServerProcess, somebody: str,
) -> None:
    old = Phone(server.url, somebody)
    mail_key = (await old.set_up()).json()["mail_key"]
    first_id = old.user_id

    # Every device is gone and the Mail Key was never saved.
    new = Phone(server.url, somebody)
    numbers = await new.call("GET", "/api/unlock/start-over")
    assert numbers.status_code == 200 and numbers.json()["accounts"] == 0
    assert (await new.call("POST", "/api/unlock/start-over", {})).status_code == 422
    async with _told_that_devices_changed(old):
        over = await new.call("POST", "/api/unlock/start-over", {"confirm": True})
        assert over.status_code == 200, over.text
    state = await _state(new)
    assert state["person"] == "new" and [p["id"] for p in state["parked"]] == [first_id]
    assert (await new.set_up()).status_code == 200
    assert await _reads(new) == 200
    assert new.user_id != first_id
    assert await _reads(old) == 403

    # The old phone turns up in a drawer. Its secret opens the parked mailbox.
    parked = f"/api/unlock/parked/{first_id}/open"
    wrong = await new.call("POST", parked, {"mail_key": "ABCDE-FGHJK-MNPQR-STVWX-YZ234"})
    assert (wrong.status_code, wrong.json()) == (403, {"detail": "refused"})
    with_secret = await old.sealed()
    async with _told_that_devices_changed(new):
        opened = await old.call("POST", parked, with_secret)
        assert opened.status_code == 204, opened.text
    assert (await old.unlock()).status_code == 200
    assert await _reads(old) == 200
    assert (await old.call("GET", "/api/me")).json()["user_id"] == first_id
    # The Mail Key of that mailbox works again as well, and the one used in
    # between is parked in its place.
    late = Browser(server.url, somebody)
    assert (await late.set_up("/api/unlock/devices", mail_key=mail_key)).status_code == 200
    assert [p["id"] for p in (await _state(old))["parked"]] == [new.user_id]
