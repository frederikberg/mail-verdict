"""
People's keys in the server: from a running keeper, across restarts, a keeper
that forgot, and a changed key. The server under test is the shipped one, a
process of its own; the keeper is its image.
"""

from __future__ import annotations

import asyncio
import signal
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from mail_verdict_keeper.sealing import b64, unb64
from sqlalchemy import select, text, update

from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import KeyHolder, Message, Opener, PersonKey
from mail_verdict.seal.keeper import KeyService
from mail_verdict.seal.keys import KeyRing, Unlocked, unsealed, writing_key
from tests.helpers.enrolment import WayIn, device_session, enrol, key_service, mailbox
from tests.helpers.mail_rows import insert_row
from tests.helpers.pipeline_pg import insert_user
from tests.pg.conftest import init_database_for_url
from tests.setup.auth import OWNER_SUBJECT, TestIssuer, bearer
from tests.setup.keeper import RunningKeeper
from tests.setup.postimap_schema import create_database
from tests.setup.server_process import ServerProcess

_SUBJECT = "Zwiebelkuchen"


@pytest.fixture(scope="module")
def database_url(postgres_url: str) -> str:
    """A database no other module's accounts are in."""
    return asyncio.run(create_database(postgres_url, f"keeper_{uuid.uuid4().hex[:8]}"))


@pytest_asyncio.fixture()
async def db(database_url: str) -> AsyncIterator[DatabaseConnection]:
    """A connection of the test's own."""
    connection = await init_database_for_url(database_url)
    try:
        yield connection
    finally:
        await connection.close()


@pytest.fixture()
def server(
    database_url: str, keeper: RunningKeeper, auth_issuer: TestIssuer, tmp_path: Path,
) -> Iterator[ServerProcess]:
    """The server, not started yet."""
    process = ServerProcess(tmp_path, database_url, keeper, auth_issuer)
    yield process
    process.stop()


# What the owner's set-up device sends beside its sign-in.
_device: dict[str, str] = {}


async def _answer(
    server: ServerProcess, issuer: TestIssuer, path: str, body: Any = None,
) -> tuple[int, Any]:
    async with httpx.AsyncClient(timeout=60) as client:
        reply = await client.request(
            "GET" if body is None else "POST", f"{server.url}{path}", json=body,
            headers=bearer(issuer.mint(OWNER_SUBJECT)) | _device,
        )
    return reply.status_code, reply.json()


async def _until_answered(
    server: ServerProcess, issuer: TestIssuer, path: str, status: int,
) -> Any:
    async with asyncio.timeout(15):
        while True:
            found, body = await _answer(server, issuer, path)
            if found == status:
                return body
            await asyncio.sleep(0.1)


@pytest.mark.timeout(600)
@pytest.mark.asyncio
async def test_a_restarted_server_serves_again_and_only_a_forgetful_keeper_needs_a_device(
    server: ServerProcess, db: DatabaseConnection, database_url: str, keeper: RunningKeeper,
    auth_issuer: TestIssuer,
) -> None:
    async with key_service(db, database_url, keeper) as (keys, held):
        way_in = await enrol(keys, OWNER_USER_ID)
        _device.update(await device_session(db, keys, way_in))
        account_id, folder_id = await mailbox(db, keys, held, OWNER_USER_ID)
        async with db.session() as session:
            await insert_row(
                session, Message, id=uuid.uuid4(), account_id=account_id, folder_id=folder_id,
                imap_uid=1, thread_id=uuid.uuid4(), subject=_SUBJECT, from_addr="a@example.com",
                received_at=datetime.now(timezone.utc),
            )
        mail = f"/api/accounts/{account_id}/messages"

        server.start()
        status, page = await _answer(server, auth_issuer, mail)
        assert (status, page["messages"][0]["subject"]) == (200, _SUBJECT)

        # A crash: the first request already is answered, nobody unlocked anything.
        server.restart(signal.SIGKILL)
        assert (await _answer(server, auth_issuer, mail))[0] == 200

        # The search processes and the writer got the keys as well.
        async with asyncio.timeout(240):
            while True:
                status, found = await _answer(
                    server, auth_issuer, "/api/search", {"q": "zwiebel"},
                )
                if status == 200 and found["results"]:
                    break
                await asyncio.sleep(0.2)

        # The keeper loses everything. The running server keeps the keys it has.
        keeper.container.get_wrapped_container().restart()
        await asyncio.sleep(2)
        assert (await _answer(server, auth_issuer, mail))[0] == 200

        # Now nobody has them: a calm "locked", and the server itself is fine.
        server.restart()
        assert await _answer(server, auth_issuer, mail) == (423, {"detail": "locked"})
        assert (await _answer(server, auth_issuer, "/api/me"))[0] == 200
        assert (await _answer(server, auth_issuer, "/api/health"))[0] == 200

        # One device is enough, and no restart.
        await keys.unlock(OWNER_USER_ID, way_in.opener_id, way_in.secret)
        page = await _until_answered(server, auth_issuer, mail, 200)
        assert page["messages"][0]["subject"] == _SUBJECT


async def _change_all_locks(db: DatabaseConnection, keys: KeyService, person: uuid.UUID) -> None:
    """A new person key and a new data key, as the keeper hands them out; the
    old data key stays until nothing is sealed with it."""
    async with db.session() as session:
        holder = await session.get_one(KeyHolder, person)
        openers = list(await session.scalars(select(Opener).where(Opener.user_id == person)))
        rows = list(await session.scalars(select(PersonKey).where(PersonKey.user_id == person)))
    from mail_verdict_keeper.client import Version

    new_id = f"seal-{uuid.uuid4()}"
    changed = await keys._client.request(
        "/change", str(person), Version(holder.generation, holder.key_id),
        openers=[
            {"id": str(o.id), "public": b64(o.public), "sealed": b64(o.sealed), "tag": b64(o.tag)}
            for o in openers
        ],
        remove=[], tagged=[], new=[{"kind": "person", "id": new_id}],
        wrapped=[{"kind": "person", "id": r.wrap_id, "key": b64(r.wrapped)} for r in rows],
    )
    wrapped = {item["id"]: unb64(item["key"]) for item in changed["wrapped"]}
    async with db.session() as session:
        for row in rows:
            await session.execute(update(PersonKey).where(PersonKey.id == row.id).values(
                wrapped=wrapped[row.wrap_id],
                retired_at=datetime.now(timezone.utc) if row.purpose == "seal" else None,
            ))
        session.add(PersonKey(
            user_id=person, purpose="seal", key_id=uuid.uuid4().bytes[:8], wrap_id=new_id,
            wrapped=wrapped[new_id],
        ))
        await session.execute(update(KeyHolder).where(
            KeyHolder.id == person, KeyHolder.generation == holder.generation,
        ).values(generation=changed["generation"], key_id=changed["key_id"]))


@pytest.mark.asyncio
async def test_a_changed_key_replaces_the_one_in_use_and_a_removed_person_is_dropped(
    db: DatabaseConnection, database_url: str, keeper: RunningKeeper,
) -> None:
    async with key_service(db, database_url, keeper) as (keys, held):
        person = await insert_user(db)
        await enrol(keys, person)
        vault = held.vault_of(person)
        assert vault is not None and vault.person is not None
        ring, before = KeyRing(vault, frozenset()), vault.person.current
        value = before.seal(b"mine", "test.column")

        await _change_all_locks(db, keys, person)
        await _until(lambda: ring.person_keys().current.key_id != before.key_id)
        after = ring.person_keys()
        assert after.current.blind_hash("x", "d") == before.blind_hash("x", "d")
        with unsealed(ring):
            assert ring.key_with_id(before.key_id, "test.column").open(
                value, "test.column",
            ) == b"mine"
        # Everything is sealed again: the old key goes with its row.
        async with db.session() as session:
            await session.execute(
                text("DELETE FROM person_keys WHERE user_id = :p AND retired_at IS NOT NULL"),
                {"p": person},
            )
        await _until(lambda: ring.person_keys().named(before.key_id) is None)

        async with db.session() as session:
            await session.execute(text("DELETE FROM key_holders WHERE id = :p"), {"p": person})
        await _until(lambda: held.vault_of(person) is None)
        assert vault.person is None


async def _until(condition: Any) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_a_person_whose_key_changed_while_the_keeper_knew_nothing_is_locked(
    db: DatabaseConnection, database_url: str, keeper: RunningKeeper,
) -> None:
    """The keys here belong to a version that was given up; only an unlock
    under the new one brings them back."""
    async with key_service(db, database_url, keeper) as (keys, held):
        person = await insert_user(db)
        way_in: WayIn = await enrol(keys, person)
        assert held.vault_of(person) is not None
        async with db.session() as session:
            await session.execute(
                text("UPDATE key_holders SET generation = generation + 1, key_id = 'other' "
                     "WHERE id = :p"), {"p": person},
            )
        await _until(lambda: held.vault_of(person) is None)
        assert isinstance(held, Unlocked) and way_in.opener_id


@pytest.mark.timeout(600)
@pytest.mark.asyncio
async def test_an_account_can_be_written_while_the_keys_are_read_again(
    db: DatabaseConnection, database_url: str, keeper: RunningKeeper,
) -> None:
    """Two accounts added one after the other: the round the first one sets off
    ends while the second one is being written."""
    async with key_service(db, database_url, keeper) as (keys, held):
        person = await insert_user(db)
        await enrol(keys, person)
        async with db.session() as session:
            second = await keys.new_account(session, person, uuid.uuid4())
        await mailbox(db, keys, held, person)
        await keys.refresh()

        with second.unsealed():
            assert writing_key("account") is not None
