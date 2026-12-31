"""
Accidents on the way to one's mail: answers that never arrive, an only device
that is removed, a database set back behind the keeper. None of them may cost
somebody their mailbox or a device its secret. The shipped server as a process
of its own and the keeper as its image.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from mail_verdict_keeper.client import Version
from sqlalchemy import text

from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Message
from tests.helpers.devices import Browser, Device, Phone
from tests.helpers.enrolment import key_service, mailbox
from tests.helpers.mail_rows import insert_row
from tests.pg.conftest import init_database_for_url
from tests.pg.test_unlock_pg import _one, _reads, _state, _until_reads
from tests.setup.auth import OWNER_SUBJECT, TestIssuer
from tests.setup.keeper import RunningKeeper
from tests.setup.postimap_schema import create_database
from tests.setup.server_process import ServerProcess

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(240)]

_SUBJECT = "Zwiebelkuchen"
_LEFT_OUT = "A person is left out of unlocking"


def _lines(server: ServerProcess, message: str, user_id: str | None) -> int:
    """How many lines of the server's log say this about this person."""
    assert user_id is not None
    return sum(
        message in line and user_id in line for line in server.log.read_text().splitlines()
    )


async def _execute(db: DatabaseConnection, statement: str, **values: str | None) -> None:
    async with db.session() as session:
        await session.execute(text(statement), values)


@pytest.fixture(scope="module")
def database_url(postgres_url: str) -> str:
    """A database no other module's people are in."""
    return asyncio.run(create_database(postgres_url, f"accidents_{uuid.uuid4().hex[:8]}"))


@pytest_asyncio.fixture()
async def db(database_url: str) -> AsyncIterator[DatabaseConnection]:
    """A connection of the test's own, to look at and add rows."""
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
        tmp_path_factory.mktemp("accidents"), database_url, keeper, auth_issuer,
    )
    process.start()
    yield process
    process.stop()


@pytest.fixture()
def somebody(auth_issuer: TestIssuer) -> str:
    """The sign-in of a person nobody has seen before."""
    return auth_issuer.mint(f"person-{uuid.uuid4()}", email="mum@example.com", name="Mum")


async def _give_mail(
    db: DatabaseConnection, database_url: str, keeper: RunningKeeper, user_id: str,
) -> uuid.UUID:
    """A mailbox with one mail for somebody who has keys."""
    person = uuid.UUID(user_id)
    async with key_service(db, database_url, keeper) as (keys, held):
        account_id, folder_id = await mailbox(db, keys, held, person)
        async with db.session() as session:
            await insert_row(
                session, Message, id=uuid.uuid4(), account_id=account_id, folder_id=folder_id,
                imap_uid=1, thread_id=uuid.uuid4(), subject=_SUBJECT, from_addr="a@example.com",
                received_at=datetime.now(timezone.utc),
            )
    return account_id


async def _subjects(device: Device, account_id: uuid.UUID) -> list[str]:
    """What the device reads in the mailbox."""
    async with asyncio.timeout(20):
        while True:
            reply = await device.call("GET", f"/api/accounts/{account_id}/messages")
            # Its keys are on their way to this process for a moment.
            if reply.status_code == 200:
                return [m["subject"] for m in reply.json()["messages"]]
            assert reply.status_code in (404, 423), reply.text
            await asyncio.sleep(0.2)


@pytest_asyncio.fixture()
async def custody(
    server: ServerProcess, db: DatabaseConnection, database_url: str, keeper: RunningKeeper,
    auth_issuer: TestIssuer, somebody: str,
) -> tuple[str, uuid.UUID]:
    """Somebody the operator set up, with mail: (user id, account id)."""
    owner = Phone(server.url, auth_issuer.mint(OWNER_SUBJECT))
    # Another test's owner may be there: whoever is not let in puts nobody in custody.
    made = await owner.set_up()
    if made.status_code == 200:
        _owner.append(owner)
    user_id = (await Device(server.url, somebody).call("GET", "/api/me")).json()["user_id"]
    placed = await _owner[0].call("POST", f"/api/admin/users/{user_id}/custody")
    assert placed.status_code == 204, placed.text
    return user_id, await _give_mail(db, database_url, keeper, user_id)


_owner: list[Phone] = []
_CUSTODY = "SELECT count(*) FROM openers WHERE user_id = :u AND kind = 'custody'"


async def test_in_custody_a_set_up_is_repeated_until_its_answer_arrives(
    server: ServerProcess, db: DatabaseConnection, somebody: str,
    custody: tuple[str, uuid.UUID],
) -> None:
    user_id, account_id = custody
    for _ in range(2):
        lost = await Browser(server.url, somebody).set_up()
        assert lost.status_code == 200, lost.text
    browser = Browser(server.url, somebody)
    made = await browser.set_up()
    assert made.status_code == 200, made.text
    assert await _subjects(browser, account_id) == [_SUBJECT]
    assert await _one(db, _CUSTODY, u=user_id) == 1

    # The Mail Key of the answer that arrived is the one that counts, and with
    # it the server's way in goes. The mail stays.
    proven = await browser.call(
        "POST", "/api/unlock/mail-key/prove", {"mail_key": made.json()["mail_key"]},
    )
    assert proven.status_code == 200, proven.text
    assert (await _state(browser))["person"] == "set_up"
    assert await _one(db, _CUSTODY, u=user_id) == 0
    assert await _subjects(browser, account_id) == [_SUBJECT]


async def test_in_custody_a_phone_that_lost_the_answer_gets_its_session_again(
    server: ServerProcess, db: DatabaseConnection, somebody: str,
    custody: tuple[str, uuid.UUID],
) -> None:
    user_id, account_id = custody
    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    phone.session = None
    for _ in range(2):
        again = await phone.set_up()
        assert again.status_code == 200, again.text
        assert (phone.session is not None, again.json()["mail_key"]) == (True, None)
    assert await _subjects(phone, account_id) == [_SUBJECT]
    assert await _one(db, _CUSTODY, u=user_id) == 1

    # Two devices of their own that came back: the server's way in goes.
    laptop = Browser(server.url, somebody)
    assert (await laptop.set_up()).status_code == 200
    assert await _one(db, _CUSTODY, u=user_id) == 1
    assert (await laptop.unlock()).status_code == 200
    assert await _one(db, _CUSTODY, u=user_id) == 0
    assert await _subjects(laptop, account_id) == [_SUBJECT]
    assert await _subjects(phone, account_id) == [_SUBJECT]


@pytest.mark.parametrize("with_mail", [True, False])
async def test_whoever_removed_their_only_device_comes_back_with_the_mail_key(
    server: ServerProcess, db: DatabaseConnection, database_url: str, keeper: RunningKeeper,
    somebody: str, with_mail: bool,
) -> None:
    phone = Phone(server.url, somebody)
    mail_key = (await phone.set_up()).json()["mail_key"]
    assert await _reads(phone) == 200
    assert phone.user_id is not None
    account_id = (
        await _give_mail(db, database_url, keeper, phone.user_id) if with_mail else None
    )
    removed = await phone.call("DELETE", f"/api/unlock/devices/{phone.opener_id}")
    assert removed.status_code == 204, removed.text

    new = Phone(server.url, somebody)
    state = await _state(new)
    assert (state["person"], state["unfinished"]) == ("set_up", False)
    refused = await new.set_up()
    assert (refused.status_code, refused.json()) == (409, {"detail": "already_set_up"})
    let_in = await new.set_up("/api/unlock/devices", mail_key=mail_key)
    assert let_in.status_code == 200, let_in.text
    if account_id is not None:
        assert await _subjects(new, account_id) == [_SUBJECT]


async def test_a_database_behind_the_keeper_costs_no_device_its_secret(
    server: ServerProcess, db: DatabaseConnection, database_url: str, keeper: RunningKeeper,
    somebody: str,
) -> None:
    browser = Browser(server.url, somebody)
    mail_key = (await browser.set_up()).json()["mail_key"]
    kept = dict(browser.cookies)
    assert kept
    user_id = (await _state(browser))["user_id"]
    generation = await _one(db, "SELECT generation FROM key_holders WHERE id = :u", u=user_id)
    # The keeper heard of a key change that the database lost.
    async with key_service(db, database_url, keeper) as (keys, _):
        await keys.client.tell({user_id: Version(generation + 1, "0" * 16)})

    behind = await browser.unlock()
    assert (behind.status_code, behind.json()) == (503, {"detail": "unreachable"})
    assert browser.cookies == kept
    late = await Browser(server.url, somebody).set_up("/api/unlock/devices", mail_key=mail_key)
    assert (late.status_code, late.json()) == (503, {"detail": "unreachable"})

    # Once the keeper starts anew, the secret it kept opens.
    keeper.forget()
    assert (await browser.unlock()).status_code == 200
    await _until_reads(browser)


async def test_one_person_whose_key_was_set_back_keeps_nobody_else_out(
    server: ServerProcess, db: DatabaseConnection, auth_issuer: TestIssuer, somebody: str,
) -> None:
    other = Browser(server.url, auth_issuer.mint(f"person-{uuid.uuid4()}"))
    assert (await other.set_up()).status_code == 200
    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    replaced = await phone.call("POST", "/api/unlock/mail-key", await phone.proof())
    assert replaced.status_code == 200, replaced.text
    async with db.session() as session:
        # A failover that lost the change the server itself made. The trigger
        # that lets a generation only grow is no part of one.
        await session.execute(text("SET LOCAL session_replication_role = replica"))
        await session.execute(
            text("UPDATE key_holders SET generation = generation - 1 WHERE id = :u"),
            {"u": phone.user_id},
        )

    assert (await phone.unlock()).status_code == 503
    assert _lines(server, "behind the keeper", phone.user_id)
    async with asyncio.timeout(20):
        while not _lines(server, _LEFT_OUT, phone.user_id):
            await asyncio.sleep(0.2)
    unlocked = await other.unlock()
    assert unlocked.status_code == 200, unlocked.text
    assert await _reads(other) == 200
    new = Phone(server.url, auth_issuer.mint(f"person-{uuid.uuid4()}"))
    made = await new.set_up()
    assert made.status_code == 200, made.text
    assert await _reads(new) == 200
    # Several rounds later, still the one line.
    await asyncio.sleep(7)
    assert _lines(server, _LEFT_OUT, phone.user_id) == 1

    # A server that starts anew hears it from the keeper.
    server.restart()
    async with asyncio.timeout(20):
        while _lines(server, _LEFT_OUT, phone.user_id) < 2:
            await asyncio.sleep(0.2)

    # The way out in docs/operating.md, with nothing restarted.
    await _execute(
        db, "UPDATE key_holders SET generation = generation + 100 WHERE id = :u", u=phone.user_id,
    )
    let_back = await phone.unlock()
    assert let_back.status_code == 200, let_back.text
    assert await _reads(phone) == 200


async def test_an_account_whose_key_does_not_open_leaves_the_others_readable(
    server: ServerProcess, db: DatabaseConnection, database_url: str, keeper: RunningKeeper,
    somebody: str,
) -> None:
    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    assert phone.user_id is not None
    good = await _give_mail(db, database_url, keeper, phone.user_id)
    broken = await _give_mail(db, database_url, keeper, phone.user_id)
    await _one(
        db, "UPDATE account_keys SET wrapped = decode(repeat('00', 60), 'hex') "
            "WHERE account_id = :a", a=broken,
    )
    server.restart()
    listed = await phone.call("GET", "/api/accounts")
    assert listed.status_code == 200, listed.text
    assert [a["id"] for a in listed.json()] == [str(good)]
    assert await _subjects(phone, good) == [_SUBJECT]
