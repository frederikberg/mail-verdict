"""
PATCH /accounts/{id} with imap_user: changes the login on a PostIMAP that
grants it, is refused with 501 on one that does not, and treats the login the
account already has as no change.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.accounts import router as accounts_router
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.postimap.contract import PostimapVersionInfo
from tests.helpers.auth import act_as_owner_of_everything

_DB_TARGET = "mail_verdict.api.accounts.get_db_connection"
_EVENT_RING_TARGET = "mail_verdict.api.accounts.get_event_ring"
_INFO_TARGET = "mail_verdict.api.accounts.read_postimap_info"
_SEEDED_USER = "old-login@example.com"


@pytest.fixture()
def client(migrated_db: DatabaseConnection) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(accounts_router)
    act_as_owner_of_everything(app, migrated_db)
    with TestClient(app) as c:
        yield c


async def _seed(session: AsyncSession) -> uuid.UUID:
    """An inactive account, so PostIMAP leaves its state alone."""
    account_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO accounts "
            "(id, name, imap_host, imap_port, imap_user, imap_password, is_active) "
            "VALUES (:id, :name, 'imap.example.com', 993, :user, "
            "'\\x00' || convert_to('pw', 'UTF8'), false)"
        ),
        {"id": account_id, "name": f"acct-{account_id}", "user": _SEEDED_USER},
    )
    await session.commit()
    return account_id


async def _info(version: str) -> PostimapVersionInfo:
    return PostimapVersionInfo(contract_version=1, service_version=version)


def _patch(
    client: TestClient, migrated_db: DatabaseConnection, account_id: uuid.UUID,
    body: dict[str, object], version: str,
) -> Response:
    with (
        patch(_DB_TARGET, return_value=migrated_db),
        patch(_EVENT_RING_TARGET, return_value=None),
        patch(_INFO_TARGET, return_value=client.portal.call(_info, version)),
    ):
        return client.patch(f"/accounts/{account_id}", json=body)


def test_login_changes_on_a_postimap_that_grants_it(
    client: TestClient, migrated_db: DatabaseConnection,
) -> None:
    async def seed() -> uuid.UUID:
        async with migrated_db.session() as session:
            return await _seed(session)

    account_id = client.portal.call(seed)
    resp = _patch(
        client, migrated_db, account_id, {"imap_user": "new-login@example.com"}, "1.12.0",
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["imap_user"] == "new-login@example.com"


def test_login_is_refused_on_an_older_postimap_and_left_alone(
    client: TestClient, migrated_db: DatabaseConnection,
) -> None:
    async def seed() -> uuid.UUID:
        async with migrated_db.session() as session:
            return await _seed(session)

    account_id = client.portal.call(seed)
    resp = _patch(
        client, migrated_db, account_id, {"imap_user": "new-login@example.com"}, "1.11.0",
    )
    assert resp.status_code == 501, resp.text
    assert "1.12.0" in resp.json()["detail"]

    with (
        patch(_DB_TARGET, return_value=migrated_db),
        patch(_EVENT_RING_TARGET, return_value=None),
    ):
        assert client.get(f"/accounts/{account_id}").json()["imap_user"] == _SEEDED_USER


def test_the_login_it_already_has_is_no_change_on_an_older_postimap(
    client: TestClient, migrated_db: DatabaseConnection,
) -> None:
    async def seed() -> uuid.UUID:
        async with migrated_db.session() as session:
            return await _seed(session)

    account_id = client.portal.call(seed)
    resp = _patch(
        client, migrated_db, account_id,
        {"imap_user": _SEEDED_USER, "name": f"renamed-{account_id}"}, "1.11.0",
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["imap_user"] == _SEEDED_USER


def test_an_empty_login_is_rejected(
    client: TestClient, migrated_db: DatabaseConnection,
) -> None:
    async def seed() -> uuid.UUID:
        async with migrated_db.session() as session:
            return await _seed(session)

    account_id = client.portal.call(seed)
    resp = _patch(client, migrated_db, account_id, {"imap_user": ""}, "1.12.0")
    assert resp.status_code == 422, resp.text
