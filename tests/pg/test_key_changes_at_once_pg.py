"""
Two things happening to a person's keys at the same moment: what one of them
stores is never left wrapped or tagged with a key the other one has replaced.
The keeper is its image; every step a request takes is held where the other one
comes in between.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import pytest_asyncio
from mail_verdict_keeper.client import OutdatedError, RejectedError, Version
from sqlalchemy import select, text, update

from mail_verdict.api import admin
from mail_verdict.auth import devices
from mail_verdict.auth import ways_in as ways_in_module
from mail_verdict.auth.devices import DeviceGate
from mail_verdict.auth.principal import Principal
from mail_verdict.auth.scope import Scope
from mail_verdict.auth.ways_in import AlreadySetUp, Refused, Unreachable, WaysIn
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import DeviceSession, Opener, PersonKey, User
from mail_verdict.seal.keeper import KeyService
from mail_verdict.seal.keys import KeyRing, Unlocked, unsealed
from mail_verdict.seal.reseal import reseal
from tests.helpers.enrolment import WayIn, enrol, key_service, mailbox
from tests.helpers.pipeline_pg import insert_user
from tests.pg.conftest import init_database_for_url
from tests.setup.keeper import RunningKeeper
from tests.setup.postimap_schema import create_database

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(120)]



@pytest.fixture(scope="module")
def database_url(postgres_url: str) -> str:
    """A database no other module's people are in."""
    return asyncio.run(create_database(postgres_url, f"at_once_{uuid.uuid4().hex[:8]}"))


@pytest_asyncio.fixture()
async def db(database_url: str) -> AsyncIterator[DatabaseConnection]:
    """A connection of the test's own."""
    connection = await init_database_for_url(database_url)
    try:
        yield connection
    finally:
        await connection.close()


@pytest_asyncio.fixture()
async def service(
    db: DatabaseConnection, database_url: str, keeper: RunningKeeper,
) -> AsyncIterator[tuple[KeyService, Unlocked]]:
    """The server's key service and the keys it holds."""
    async with key_service(db, database_url, keeper) as running:
        yield running


class _Held:
    """A request to the keeper whose answer waits for `go`."""

    def __init__(self) -> None:
        self.answered, self.go = asyncio.Event(), asyncio.Event()


@contextmanager
def _held(keys: KeyService, path: str) -> Iterator[_Held]:
    """Hold back the first answer to `path`: whoever asked has read the
    database and not written to it yet."""
    ask, held = keys.client.request, _Held()

    async def request(asked: str, person: str, version: Version, **fields: Any) -> Any:
        reply = await ask(asked, person, version, **fields)
        if asked == path and not held.answered.is_set():
            held.answered.set()
            await held.go.wait()
        return reply

    keys.client.request = request  # type: ignore[method-assign]
    try:
        yield held
    finally:
        held.go.set()
        keys.client.request = ask  # type: ignore[method-assign]


async def _after_a_restart(
    db: DatabaseConnection, database_url: str, keeper: RunningKeeper, person: uuid.UUID,
) -> set[uuid.UUID]:
    """The accounts whose keys a server that starts now gets. Fails when it
    gets none of the person's keys."""
    async with key_service(db, database_url, keeper) as (_, held):
        vault = held.vault_of(person)
        assert vault is not None, "the person is locked after a restart"
        return set(vault.accounts)


async def test_a_way_in_and_a_session_made_while_the_locks_change_still_open(
    db: DatabaseConnection, service: tuple[KeyService, Unlocked],
) -> None:
    keys, _ = service
    ways = WaysIn(db, keys, "0" * 64, None)
    person = await insert_user(db)
    device: WayIn = await enrol(keys, person)

    with _held(keys, "/openers/add") as adding:
        made = asyncio.create_task(ways.new_mail_key(person, device.opener_id, device.secret))
        await adding.answered.wait()
        await ways.change(person)
        adding.go.set()
        mail_key = await made
    way_id, secret = await ways.by_mail_key(person, mail_key)
    assert (await ways.unlock(way_id, secret))[0] == person

    with _held(keys, "/unlock") as unlocking:
        opened = asyncio.create_task(
            ways.unlock(device.opener_id, device.secret, want_session=True)
        )
        await unlocking.answered.wait()
        await ways.change(person)
        unlocking.go.set()
        await opened
    # A change checks every row it is shown, and removes one that is not the person's.
    await ways.change(person)
    rows = await ways.rows(person)
    assert rows is not None
    assert {o.id for o in rows.openers} == {way_id, device.opener_id}
    assert [s.opener_id for s in rows.sessions] == [device.opener_id]


async def test_a_way_in_stored_after_a_change_read_the_rows_is_changed_too(
    db: DatabaseConnection, service: tuple[KeyService, Unlocked],
) -> None:
    keys, _ = service
    ways = WaysIn(db, keys, "0" * 64, None)
    person = await insert_user(db)
    device = await enrol(keys, person)

    with _held(keys, "/change") as changing:
        changed = asyncio.create_task(ways.change(person))
        await changing.answered.wait()
        mail_key = await ways.new_mail_key(person, device.opener_id, device.secret)
        changing.go.set()
        await changed
    way_id, secret = await ways.by_mail_key(person, mail_key)
    assert (await ways.unlock(way_id, secret))[0] == person


async def test_an_account_added_after_a_change_read_the_rows_keeps_its_key(
    db: DatabaseConnection, database_url: str, keeper: RunningKeeper,
    service: tuple[KeyService, Unlocked],
) -> None:
    keys, held = service
    ways = WaysIn(db, keys, "0" * 64, None)
    person = await insert_user(db)
    await enrol(keys, person)

    with _held(keys, "/change") as changing:
        changed = asyncio.create_task(ways.change(person, renew=True))
        await changing.answered.wait()
        account_id, _ = await mailbox(db, keys, held, person)
        changing.go.set()
        await changed
    assert await _after_a_restart(db, database_url, keeper, person) == {account_id}


async def test_an_account_whose_keys_were_made_before_a_change_keeps_them(
    db: DatabaseConnection, database_url: str, keeper: RunningKeeper,
    service: tuple[KeyService, Unlocked],
) -> None:
    keys, held = service
    ways = WaysIn(db, keys, "0" * 64, None)
    person = await insert_user(db)
    await enrol(keys, person)

    with _held(keys, "/keys") as making:
        added = asyncio.create_task(mailbox(db, keys, held, person))
        await making.answered.wait()
        changed = asyncio.create_task(ways.change(person))
        # The change is through, or it waits for the account.
        await asyncio.wait({changed}, timeout=2)
        making.go.set()
        account_id, _ = await added
        await changed
    assert await _after_a_restart(db, database_url, keeper, person) == {account_id}


async def test_a_key_that_does_not_open_costs_its_account_and_nothing_else(
    db: DatabaseConnection, database_url: str, keeper: RunningKeeper,
    service: tuple[KeyService, Unlocked],
) -> None:
    keys, held = service
    ways = WaysIn(db, keys, "0" * 64, None)
    person = await insert_user(db)
    device = await enrol(keys, person)
    good, _ = await mailbox(db, keys, held, person, "good")
    bad, _ = await mailbox(db, keys, held, person, "bad")
    async with db.session() as session:
        await session.execute(
            text("UPDATE account_keys SET wrapped = decode(repeat('00', 60), 'hex') "
                 "WHERE account_id = :a AND purpose = 'seal'"), {"a": bad},
        )
    assert await _after_a_restart(db, database_url, keeper, person) == {good}
    # And a lost phone can still be removed.
    lost = await ways.add_device(
        person, device.opener_id, device.secret, "browser", None, uuid.uuid4(), None,
    )
    await ways.change(person, remove={lost.opener_id}, renew=True)
    assert await _after_a_restart(db, database_url, keeper, person) == {good}


async def test_a_change_between_two_reads_is_not_half_seen(
    db: DatabaseConnection, service: tuple[KeyService, Unlocked],
) -> None:
    keys, _ = service
    ways = WaysIn(db, keys, "0" * 64, None)
    person = await insert_user(db)
    await enrol(keys, person)
    async with db.session() as session:
        # Readers of ways in wait here, after they read the version.
        await session.execute(text("LOCK TABLE openers IN ACCESS EXCLUSIVE MODE"))
        reading = asyncio.create_task(ways.rows(person))
        async with asyncio.timeout(10), db.session() as looking:
            while not await looking.scalar(text(
                "SELECT count(*) FROM pg_locks WHERE NOT granted "
                "AND relation = 'openers'::regclass"
            )):
                await asyncio.sleep(0.05)
        await session.execute(
            text("UPDATE key_holders SET generation = generation + 1 WHERE id = :p"),
            {"p": person},
        )
        await session.execute(
            update(Opener).where(Opener.user_id == person).values(tag=b"of the next version")
        )
    rows = await reading
    assert rows is not None
    assert (rows.version.generation, rows.openers[0].tag == b"of the next version") in {
        (1, False), (2, True),
    }


async def test_a_request_noted_while_the_locks_change_waits_for_the_change(
    db: DatabaseConnection, service: tuple[KeyService, Unlocked], monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys, _ = service
    ways = WaysIn(db, keys, "0" * 64, None)
    person = await insert_user(db)
    device = await enrol(keys, person)
    await ways.unlock(device.opener_id, device.secret, want_session=True)
    rows = await ways.rows(person)
    assert rows is not None
    [used] = rows.sessions
    monkeypatch.setattr(devices, "get_db_connection", lambda: db)
    async with db.session() as session:
        # The order in which a change writes: ways in, then sessions.
        await session.execute(
            update(Opener).where(Opener.id == device.opener_id).values(tag=b"changed")
        )
        noting = asyncio.create_task(DeviceGate()._touch(used))
        async with asyncio.timeout(10), db.session() as looking:
            while not await looking.scalar(text("SELECT count(*) FROM pg_locks WHERE NOT granted")):
                await asyncio.sleep(0.05)
        await session.execute(
            update(DeviceSession).where(DeviceSession.id == used.id).values(tag=b"changed")
        )
    await noting
    async with db.session() as session:
        assert await session.scalar(
            select(DeviceSession.last_seen_at).where(DeviceSession.id == used.id)
        )


async def test_removing_a_person_waits_for_their_request_being_noted(
    db: DatabaseConnection, service: tuple[KeyService, Unlocked], monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys, _ = service
    ways = WaysIn(db, keys, "0" * 64, None)
    person = await insert_user(db)
    device = await enrol(keys, person)
    await ways.unlock(device.opener_id, device.secret, want_session=True)
    monkeypatch.setattr(admin, "get_db_connection", lambda: db)
    monkeypatch.setattr(admin, "get_key_service", lambda: keys)
    by = Principal(user_id=uuid.uuid4(), subject="admin", is_admin=True)
    async with db.session() as session:
        # What noting a request writes, in its order: the way in, then the session.
        await session.execute(
            update(Opener).where(Opener.id == device.opener_id).values(tag=b"changed")
        )
        removing = asyncio.create_task(admin.remove_user(person, False, by))
        async with asyncio.timeout(10), db.session() as looking:
            while not await looking.scalar(text("SELECT count(*) FROM pg_locks WHERE NOT granted")):
                await asyncio.sleep(0.05)
        await session.execute(
            update(DeviceSession).where(DeviceSession.user_id == person).values(tag=b"changed")
        )
    await removing
    async with db.session() as session:
        assert await session.get(User, person) is None


@pytest.mark.parametrize("answer", [OutdatedError(), RejectedError(500, "sealing broken")])
async def test_only_a_secret_that_does_not_open_is_refused(
    db: DatabaseConnection, service: tuple[KeyService, Unlocked],
    monkeypatch: pytest.MonkeyPatch, answer: Exception,
) -> None:
    keys, _ = service
    ways = WaysIn(db, keys, "0" * 64, None)
    person = await insert_user(db)
    device = await enrol(keys, person)
    mail_key = await ways.new_mail_key(person, device.opener_id, device.secret)
    with pytest.raises(Refused):
        await ways.unlock(device.opener_id, b"x" * 32)

    async def request(*_: Any, **__: Any) -> Any:
        raise answer

    way_id, secret = await ways.by_mail_key(person, mail_key)
    monkeypatch.setattr(keys.client, "request", request)
    with pytest.raises(Unreachable):
        await ways.unlock(device.opener_id, device.secret)
    with pytest.raises(Unreachable):
        await ways.add_device(person, way_id, secret, "browser", None, uuid.uuid4(), None)
    with pytest.raises(Unreachable):
        await ways.prove(person, device.opener_id, device.secret)


async def test_a_set_up_nobody_came_back_from_gives_way_until_there_is_something_to_lose(
    db: DatabaseConnection, service: tuple[KeyService, Unlocked],
) -> None:
    keys, held = service
    ways = WaysIn(db, keys, "0" * 64, None)
    person = await insert_user(db)
    device = await enrol(keys, person)
    came_back = "UPDATE openers SET last_used_at = now() WHERE id = :o"
    async with db.session() as session:
        # The first device comes back after the second one read the rows.
        await session.execute(
            text("SELECT 1 FROM key_holders WHERE id = :p FOR UPDATE"), {"p": person},
        )
        anew = asyncio.create_task(ways.set_up(person, "browser", None, uuid.uuid4(), None))
        async with asyncio.timeout(10), db.session() as looking:
            while not await looking.scalar(text("SELECT count(*) FROM pg_locks WHERE NOT granted")):
                await asyncio.sleep(0.05)
        await session.execute(text(came_back), {"o": device.opener_id})
    with pytest.raises(AlreadySetUp):
        await anew
    assert (await ways.unlock(device.opener_id, device.secret))[0] == person

    other = await insert_user(db)
    await enrol(keys, other)
    assert (await ways.set_up(other, "browser", None, uuid.uuid4(), None)).mail_key
    await mailbox(db, keys, held, other)
    with pytest.raises(AlreadySetUp):
        await ways.set_up(other, "browser", None, uuid.uuid4(), None)


async def test_a_device_that_comes_as_custody_ends_is_told_that_the_person_is_set_up(
    db: DatabaseConnection, service: tuple[KeyService, Unlocked],
) -> None:
    keys, _ = service
    ways = WaysIn(db, keys, "0" * 64, None)
    person = await insert_user(db)
    await ways.place_in_custody(person)
    await ways.set_up(person, "browser", None, uuid.uuid4(), None)
    rows = await ways.rows(person)
    custody = rows.way("custody") if rows is not None else None
    assert custody is not None
    with _held(keys, "/openers/add") as adding:
        late = asyncio.create_task(ways.set_up(person, "browser", None, uuid.uuid4(), None))
        await adding.answered.wait()
        await ways.change(person, remove={custody.id})
        adding.go.set()
        with pytest.raises(AlreadySetUp):
            await late


async def test_the_mail_key_opens_while_its_replacement_is_unfinished(
    db: DatabaseConnection, service: tuple[KeyService, Unlocked], monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys, _ = service
    ways = WaysIn(db, keys, "0" * 64, None)
    person = await insert_user(db)
    device = await enrol(keys, person)
    saved = await ways.new_mail_key(person, device.opener_id, device.secret)

    async def gone(*_: Any, **__: Any) -> None:
        raise Unreachable

    with monkeypatch.context() as broken:
        broken.setattr(ways, "change", gone)
        with pytest.raises(Unreachable):
            await ways.new_mail_key(person, device.opener_id, device.secret)
    way_id, secret = await ways.by_mail_key(person, saved)
    assert (await ways.unlock(way_id, secret))[0] == person
    with pytest.raises(Refused):
        await ways.by_mail_key(person, ways_in_module.mail_key.new()[0])


async def test_sealing_again_leaves_an_edit_of_the_same_moment_alone(
    db: DatabaseConnection, service: tuple[KeyService, Unlocked],
) -> None:
    keys, held = service
    ways = WaysIn(db, keys, "0" * 64, None)
    person = await insert_user(db)
    device = await enrol(keys, person)
    vault = held.vault_of(person)
    assert vault is not None
    ring = KeyRing(vault, frozenset())
    scope = Scope(user_id=person, is_admin=False, keys=ring)

    async def write(session: Any, label: str) -> None:
        with unsealed(ring):
            await session.execute(
                update(Opener).where(Opener.id == device.opener_id).values(label=label)
            )

    async with db.session() as session:
        await write(session, "before")
    await ways.change(person, renew=True)

    async with db.session() as session:
        await write(session, "after")
        sealing = asyncio.create_task(reseal(db, scope))
        await asyncio.wait({sealing}, timeout=2)
    await sealing
    with unsealed(ring):
        async with db.session() as session:
            label = await session.scalar(
                select(Opener.label).where(Opener.id == device.opener_id)
            )
            assert label == "after"
    async with asyncio.timeout(20):
        while not await reseal(db, scope):
            await asyncio.sleep(0.2)
    async with db.session() as session:
        assert await session.scalar(select(PersonKey.id).where(
            PersonKey.user_id == person, PersonKey.retired_at.is_not(None),
        )) is None
