"""
Setting people up, unlocking and letting devices in, as docs/unlock.md says:
the shipped server as a process of its own, the keeper as its image, and
phones, browsers and agents that hold what real ones hold.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text

from mail_verdict.database.connection import DatabaseConnection
from tests.helpers.devices import Agent, Browser, Device, Phone
from tests.pg.conftest import init_database_for_url
from tests.setup.auth import OWNER_SUBJECT, TestIssuer
from tests.setup.keeper import RunningKeeper
from tests.setup.postimap_schema import create_database
from tests.setup.server_process import ServerProcess

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(240)]

# Something that answers only with a sign-in, a device session and open keys.
_MINE = "/api/unlock/devices"


@pytest.fixture(scope="module")
def database_url(postgres_url: str) -> str:
    """A database no other module's people are in."""
    return asyncio.run(create_database(postgres_url, f"unlock_{uuid.uuid4().hex[:8]}"))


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
    return auth_issuer.mint(f"person-{uuid.uuid4()}", email="mum@example.com", name="Mum")


def _everything_restarts(server: ServerProcess, keeper: RunningKeeper) -> None:
    """A total outage: the keeper forgets every key, then the server starts
    without any."""
    keeper.forget()
    server.restart()


async def _state(device: Device) -> dict[str, Any]:
    reply = await device.call("GET", "/api/unlock/state")
    assert reply.status_code == 200, reply.text
    return dict(reply.json())


async def _reads(device: Device) -> int:
    return (await device.call("GET", _MINE)).status_code


async def _until_reads(device: Device) -> None:
    async with asyncio.timeout(20):
        while await _reads(device) != 200:
            await asyncio.sleep(0.1)


async def _one(db: DatabaseConnection, sql: str, **values: Any) -> Any:
    async with db.session() as session:
        result = await session.execute(text(sql), values)
        return result.scalar() if result.returns_rows else None


async def test_a_set_up_nobody_came_back_from_can_be_made_anew_on_another_device(
    server: ServerProcess, somebody: str,
) -> None:
    closed_too_early, other = Browser(server.url, somebody), Browser(server.url, somebody)
    assert (await _state(other))["unfinished"] is False, "nothing was begun"
    assert (await closed_too_early.set_up()).status_code == 200

    state = await _state(other)
    assert (state["person"], state["unfinished"]) == ("set_up", True)

    assert (await other.set_up()).status_code == 200
    await _until_reads(other)
    assert (await _state(other))["unfinished"] is False
    assert (await closed_too_early.set_up()).json() == {"detail": "already_set_up"}


async def test_first_set_up_gives_a_session_and_a_mail_key_that_counts_once_proven(
    server: ServerProcess, somebody: str,
) -> None:
    phone = Phone(server.url, somebody)
    assert (await _state(phone))["person"] == "new"
    assert await _reads(phone) == 403

    made = await phone.set_up()
    assert made.status_code == 200, made.text
    mail_key = made.json()["mail_key"]
    assert await _reads(phone) == 200

    state = await _state(phone)
    assert (state["person"], state["locked"]) == ("set_up", False)
    assert state["ways_in"] | {"agent_keys": 0} == {
        "devices": 1, "mail_key": "unproven", "agent_keys": 0, "proven": 1, "custody": False,
    }
    assert state["device"]["opener_id"] == str(phone.opener_id)

    wrong = await phone.call("POST", "/api/unlock/mail-key/prove", {"mail_key": "0" * 25})
    assert (wrong.status_code, wrong.json()) == (422, {"detail": "wrong_mail_key"})
    assert (await _state(phone))["ways_in"]["proven"] == 1
    # Typed in lower case and without the dashes, as a person would.
    typed = mail_key.replace("-", " ").lower()
    proven = await phone.call("POST", "/api/unlock/mail-key/prove", {"mail_key": typed})
    assert proven.status_code == 200, proven.text
    state = await _state(phone)
    assert (state["ways_in"]["mail_key"], state["ways_in"]["proven"]) == ("proven", 2)


async def test_a_set_up_whose_answer_was_lost_is_repeated(
    server: ServerProcess, somebody: str,
) -> None:
    # A phone still has its secret: the same request brings its session.
    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    phone.session = None
    again = await phone.set_up()
    assert again.status_code == 200 and again.json()["mail_key"] is None
    assert await _reads(phone) == 200
    # From then on another device is a new device, not a second first one.
    other = Phone(server.url, somebody)
    late = await other.set_up()
    assert (late.status_code, late.json()) == (409, {"detail": "already_set_up"})


async def test_a_browser_that_lost_the_answer_of_its_set_up_starts_again(
    server: ServerProcess, somebody: str,
) -> None:
    lost = Browser(server.url, somebody)
    assert (await lost.set_up()).status_code == 200
    browser = Browser(server.url, somebody)
    made = await browser.set_up()
    assert made.status_code == 200, made.text
    assert made.json()["session"] is None, "a page never sees the session"
    assert await _reads(browser) == 200
    assert await _reads(lost) == 403


async def test_two_devices_setting_up_at_once_end_with_one_person(
    server: ServerProcess, somebody: str,
) -> None:
    phones = [Phone(server.url, somebody) for _ in range(2)]
    # Both know who they are before either sets up.
    for phone in phones:
        await phone.sealed()
    replies = await asyncio.gather(*(phone.set_up() for phone in phones))
    assert sorted(reply.status_code for reply in replies) == [200, 409]
    winner = phones[[reply.status_code for reply in replies].index(200)]
    assert await _reads(winner) == 200


async def test_releases_and_crashes_lock_nobody_and_a_total_outage_is_ended_by_a_device(
    server: ServerProcess, keeper: RunningKeeper, somebody: str,
) -> None:
    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200

    server.restart()
    assert await _reads(phone) == 200

    _everything_restarts(server, keeper)
    locked = await phone.call("GET", _MINE)
    assert (locked.status_code, locked.json()) == (423, {"detail": "locked"})
    state = await _state(phone)
    assert (state["locked"], state["wanted"]) == (True, True)

    # What the notification extension does: no sign-in, no new session.
    kept = phone.session
    assert (await phone.unlock(session=False)).status_code == 200
    assert phone.session == kept
    await _until_reads(phone)
    causes = [entry["cause"] for entry in (await phone.call("GET", "/api/unlock/history")).json()]
    assert causes[0] == "cold_start"

    # The keeper alone lost the keys: nobody is locked, and a device is wanted.
    keeper.container.get_wrapped_container().restart()
    async with asyncio.timeout(20):
        while not (await _state(phone))["wanted"]:
            await asyncio.sleep(0.2)
    assert (await _state(phone))["locked"] is False
    assert (await phone.unlock(session=False, classic=True)).status_code == 200
    async with asyncio.timeout(20):
        while (await _state(phone))["wanted"]:
            await asyncio.sleep(0.2)


async def test_a_wrong_secret_and_an_unknown_way_in_get_the_same_answer(
    server: ServerProcess, somebody: str,
) -> None:
    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    stranger = Phone(server.url, somebody)
    stranger.user_id = phone.user_id
    unknown = await stranger.unlock()
    stranger.opener_id = phone.opener_id
    wrong = await stranger.unlock()
    assert (unknown.status_code, unknown.json()) == (403, {"detail": "refused"})
    assert (wrong.status_code, wrong.json()) == (unknown.status_code, unknown.json())


async def test_a_new_device_is_let_in_by_typing_its_digits_on_one_that_is_set_up(
    server: ServerProcess, somebody: str,
) -> None:
    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    browser = Browser(server.url, somebody)
    asked = await browser.set_up("/api/unlock/approvals")
    assert asked.status_code == 200, asked.text
    approval, digits = asked.json()["id"], asked.json()["digits"]
    assert (await browser.unlock()).status_code == 403, "nothing opens before it is approved"

    waiting = (await phone.call("GET", "/api/unlock/approvals")).json()
    assert [w["id"] for w in waiting] == [approval] and "digits" not in waiting[0]
    approve = f"/api/unlock/approvals/{approval}/approve"
    proof = await phone.proof(waiting[0]["copy"])

    other = f"{(int(digits) + 1) % 100:02d}"
    wrong = await phone.call("POST", approve, {"digits": other, **proof})
    assert (wrong.status_code, wrong.json()) == (422, {"detail": "wrong_digits", "left": 2})
    # A sign-in and a session are not enough: the device shows its secret again.
    bare = await phone.call("POST", approve, {"digits": digits})
    assert (bare.status_code, bare.json()) == (403, {"detail": "proof_refused"})
    assert (await browser.call("GET", f"/api/unlock/approvals/{approval}")).json() == {
        "state": "waiting",
    }

    assert (await phone.call("POST", approve, {"digits": digits, **proof})).status_code == 204
    assert (await browser.call("GET", f"/api/unlock/approvals/{approval}")).json() == {
        "state": "approved",
    }
    assert (await browser.unlock()).status_code == 200
    assert await _reads(browser) == 200
    labels = {d["label"] for d in (await browser.call("GET", _MINE)).json()}
    assert labels == {"a phone", "a browser"}


async def test_three_wrong_digit_entries_refuse_the_waiting_device(
    server: ServerProcess, somebody: str,
) -> None:
    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    other = Phone(server.url, somebody)
    asked = (await other.set_up("/api/unlock/approvals")).json()
    wrong = f"{(int(asked['digits']) + 1) % 100:02d}"
    approve = f"/api/unlock/approvals/{asked['id']}/approve"
    for left in (2, 1, 0):
        reply = await phone.call("POST", approve, {"digits": wrong, **await phone.proof()})
        assert reply.json() == {"detail": "wrong_digits", "left": left}
    late = await phone.call(
        "POST", approve, {"digits": asked["digits"], **await phone.proof(asked["copy"])},
    )
    assert late.status_code == 404
    assert (await other.call("GET", f"/api/unlock/approvals/{asked['id']}")).json() == {
        "state": "refused",
    }
    assert (await other.unlock()).status_code == 403


async def test_a_borrowed_computer_is_let_in_for_one_visit(
    server: ServerProcess, somebody: str, db: DatabaseConnection,
) -> None:
    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    borrowed = Browser(server.url, somebody)
    asked = (await borrowed.set_up("/api/unlock/approvals", visit=True)).json()
    approve = f"/api/unlock/approvals/{asked['id']}/approve"
    proof = await phone.proof(asked["copy"])
    done = await phone.call("POST", approve, {"digits": asked["digits"], **proof})
    assert done.status_code == 204, done.text
    assert (await borrowed.unlock()).status_code == 200
    assert await _reads(borrowed) == 200
    assert {age for _, _, age in borrowed.cookies.values()} == {""}, "kept for the visit only"

    # Somebody who writes to the database cannot make the visit last.
    longer = "SET expires_at = now() + interval '30 days'"
    await _one(db, f"UPDATE device_sessions {longer} WHERE opener_id = :o", o=asked["id"])
    assert await _reads(borrowed) == 403

    # Twelve hours later it is over on the server, whatever the browser kept.
    past = "SET expires_at = now() - interval '1 minute'"
    await _one(db, f"UPDATE device_sessions {past} WHERE opener_id = :o", o=asked["id"])
    await _one(db, f"UPDATE openers {past} WHERE id = :o", o=asked["id"])
    assert await _reads(borrowed) == 403
    assert (await borrowed.unlock()).status_code == 403
    assert await _reads(phone) == 200


async def test_the_mail_key_sets_up_a_device_while_everything_is_locked_and_can_be_replaced(
    server: ServerProcess, keeper: RunningKeeper, somebody: str,
) -> None:
    phone = Phone(server.url, somebody)
    mail_key = (await phone.set_up()).json()["mail_key"]
    _everything_restarts(server, keeper)

    new = Phone(server.url, somebody)
    wrong = await new.set_up("/api/unlock/devices", mail_key="ABCDE-FGHJK-MNPQR-STVWX-YZ234")
    assert (wrong.status_code, wrong.json()) == (403, {"detail": "refused"})
    let_in = await new.set_up("/api/unlock/devices", mail_key=mail_key)
    assert let_in.status_code == 200, let_in.text
    await _until_reads(new)
    assert (await _state(new))["ways_in"]["mail_key"] == "proven"

    replaced = await new.call("POST", "/api/unlock/mail-key", await new.proof())
    assert replaced.status_code == 200, replaced.text
    assert (await _state(new))["ways_in"]["mail_key"] == "unproven"
    late = Browser(server.url, somebody)
    assert (await late.set_up("/api/unlock/devices", mail_key=mail_key)).status_code == 403
    with_new = await late.set_up("/api/unlock/devices", mail_key=replaced.json()["mail_key"])
    assert with_new.status_code == 200, with_new.text
    assert await _reads(late) == 200
    # The phone that slept through all of it is still set up.
    assert (await phone.unlock()).status_code == 200
    assert await _reads(phone) == 200


async def test_a_removed_device_is_out_at_once_and_cannot_be_put_back(
    server: ServerProcess, somebody: str, db: DatabaseConnection,
) -> None:
    phone = Phone(server.url, somebody)
    mail_key = (await phone.set_up()).json()["mail_key"]
    lost = Phone(server.url, somebody)
    assert (await lost.set_up("/api/unlock/devices", mail_key=mail_key)).status_code == 200
    kept = "SELECT row_to_json(o) FROM openers o WHERE id = :o"
    opener = await _one(db, kept, o=lost.opener_id)
    session = await _one(
        db, "SELECT row_to_json(s) FROM device_sessions s WHERE opener_id = :o", o=lost.opener_id,
    )

    removed = await phone.call("DELETE", f"{_MINE}/{lost.opener_id}")
    assert removed.status_code == 204, removed.text
    assert await _reads(lost) == 403
    assert (await lost.unlock()).status_code == 403
    assert await _reads(phone) == 200

    # Whoever writes to the database puts both rows back as they were.
    for table, row in (("openers", opener), ("device_sessions", session)):
        await _one(
            db, f"INSERT INTO {table} SELECT * FROM json_populate_record(NULL::{table}, :row)",
            row=__import__("json").dumps(row),
        )
    assert await _reads(lost) == 403
    assert (await lost.unlock()).status_code == 403

    alone = await phone.call("DELETE", f"{_MINE}/{phone.opener_id}")
    assert alone.status_code == 204, "the Mail Key is still a way in"


async def test_the_last_way_in_cannot_be_removed(
    server: ServerProcess, somebody: str, db: DatabaseConnection,
) -> None:
    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    await _one(db, "DELETE FROM openers WHERE kind = 'mail_key' AND user_id = :u", u=phone.user_id)
    last = await phone.call("DELETE", f"{_MINE}/{phone.opener_id}")
    assert (last.status_code, last.json()) == (409, {"detail": "last_way_in"})
    assert await _reads(phone) == 200


async def test_a_sign_in_without_a_device_session_reaches_nothing(
    server: ServerProcess, somebody: str,
) -> None:
    from mail_verdict.auth.devices import sign_in_suffices

    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    document = (await phone.call("GET", "/api/openapi.json")).json()
    bare = Device(server.url, somebody)
    tried = 0
    for path, methods in document["paths"].items():
        concrete = "/api" + path.replace("{", "").replace("}", "")
        for parameter in [p[1:-1] for p in path.split("/") if p.startswith("{")]:
            concrete = concrete.replace(parameter, str(uuid.uuid4()))
        for method in methods:
            verb = method.upper()
            if sign_in_suffices(verb, concrete) or concrete in (
                "/api/unlock", "/api/unlock/transport", "/api/health", "/api/auth/config",
            ):
                continue
            reply = await bare.call(verb, concrete, {} if verb != "GET" else None)
            assert (reply.status_code, reply.json()) == (403, {"detail": "device_required"}), (
                verb, path,
            )
            tried += 1
    assert tried > 150, "the routes of the whole server were tried"
    for path in ("/api/events", "/mcp/"):
        reply = await bare.call("POST" if path == "/mcp/" else "GET", path, None)
        assert (reply.status_code, reply.json()) == (403, {"detail": "device_required"}), path


async def test_the_owner_s_admin_routes_need_a_device_too(
    server: ServerProcess, auth_issuer: TestIssuer,
) -> None:
    bare = Device(server.url, auth_issuer.mint(OWNER_SUBJECT))
    assert (await bare.call("GET", "/api/admin/users")).status_code == 403
    assert (await bare.call("GET", "/api/admin/unlock")).status_code == 403


def _unused() -> tuple[type[Agent], type[Path]]:
    return Agent, Path
