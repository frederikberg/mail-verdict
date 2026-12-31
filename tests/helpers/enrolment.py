"""
People whose keys are at a running keeper, for tests of the server as a whole.

What a device and the unlock routes do together, done here with the server's
own key service: a person gets keys and a first way in, an account gets its
keys, and somebody the keeper forgot is unlocked again.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from mail_verdict.auth.ways_in import WaysIn
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, Folder
from mail_verdict.postimap.listener import parse_dsn_from_sqlalchemy_url
from mail_verdict.seal.keeper import KeyService, connect_keeper
from mail_verdict.seal.keys import Unlocked
from tests.helpers.mail_rows import insert_row
from tests.helpers.sealed_pg import TEST_KEYS
from tests.setup.keeper import RunningKeeper


@dataclass(frozen=True)
class WayIn:
    """What a set-up device holds."""

    opener_id: uuid.UUID
    secret: bytes


@asynccontextmanager
async def key_service(
    db: DatabaseConnection, database_url: str, keeper: RunningKeeper,
) -> AsyncIterator[tuple[KeyService, Unlocked]]:
    """A key service of the test's own, beside whatever server is running, and
    the keys it holds."""
    held = Unlocked()
    client, listener = await connect_keeper(keeper.config, 0)
    service = KeyService(
        db, client, held, dsn=parse_dsn_from_sqlalchemy_url(database_url),
        interval_seconds=0.5, listener=listener,
    )
    await service.start()
    try:
        yield service, held
    finally:
        await service.stop()


async def device_session(
    db: DatabaseConnection, service: KeyService, way_in: WayIn,
) -> dict[str, str]:
    """The header a set-up device sends beside its sign-in, for requests to a
    server that runs beside this key service."""
    _, token, _ = await WaysIn(db, service, "0" * 64, None).unlock(
        way_in.opener_id, way_in.secret, want_session=True,
    )
    assert token is not None
    return {"X-Device-Session": token}


async def enrol(service: KeyService, user_id: uuid.UUID) -> WayIn:
    """Give a person keys and a first way in; they are unlocked afterwards."""
    way_in = WayIn(uuid.uuid4(), os.urandom(32))
    await service.create_person(user_id, way_in.opener_id, "phone", way_in.secret)
    return way_in


async def mailbox(
    db: DatabaseConnection, service: KeyService, held: Unlocked, user_id: uuid.UUID,
    name: str = "box", active: bool = False,
) -> tuple[uuid.UUID, uuid.UUID]:
    """A mail account with its keys and an inbox: (account id, folder id).
    `insert_row` seals with the same keys from here on. No mail server
    stands behind it, so rows seeded into it stay; `active` has PostIMAP look
    for one all the same."""
    account_id, folder_id = uuid.uuid4(), uuid.uuid4()
    async with db.session() as session:
        new = await service.new_account(session, user_id, account_id)
        vault = held.vault_of(user_id)
        assert vault is not None
        TEST_KEYS.adopt(user_id, vault)
        await insert_row(
            session, Account, id=account_id, name=name, key_holder_id=user_id, is_active=active,
            imap_host="imap.invalid",
        )
        session.add_all(new.rows)
        await insert_row(
            session, Folder, id=folder_id, account_id=account_id, imap_name="INBOX",
            special_use="inbox", initial_sync_done=True,
        )
    return account_id, folder_id
