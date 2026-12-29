"""
The secret store against a real database: names listed, values never
returned by any endpoint, ciphertext at rest, replacement and deletion, and one
person's never another's.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import text

from mail_verdict.api.secrets import router
from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.settings.secret_store import (
    SecretRepository,
    SecretUnavailableError,
    init_secret_repo,
    reset_secret_repo,
)
from tests.helpers.auth import act_as, owner_scope, user_scope
from tests.helpers.orders_pg import keys_of
from tests.helpers.pipeline_pg import insert_user
from tests.helpers.sealed_pg import TEST_KEYS

pytestmark = pytest.mark.usefixtures("owner_keys")

_VALUE = "tok-ZXCVBNM-not-a-real-token"


@pytest.fixture()
def client(migrated_db: DatabaseConnection) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(router)
    act_as(app, owner_scope())
    with TestClient(app) as c:
        c.portal.call(init_secret_repo, migrated_db)
        try:
            yield c
        finally:
            reset_secret_repo()


def _put(client: TestClient, name: str, value: str) -> Response:
    return client.put("/secrets", json={"name": name, "value": value})


def _delete(client: TestClient, name: str) -> int:
    """Remove the caller's secret of that name, as a client does. Returns the status."""
    ids = [s["id"] for s in client.get("/secrets").json() if s["name"] == name]
    return client.delete(f"/secrets/{ids[0]}").status_code


def test_round_trip_never_returns_the_value(client: TestClient) -> None:
    put = _put(client, "ROUND_TRIP", _VALUE)
    assert put.status_code == 200
    assert put.json() == {"name": "ROUND_TRIP", "created": True}

    listing = client.get("/secrets")
    assert listing.status_code == 200
    mine = [s for s in listing.json() if s["name"] == "ROUND_TRIP"]
    assert len(mine) == 1
    assert set(mine[0]) == {"id", "name", "created_at", "updated_at"}

    replaced = _put(client, "ROUND_TRIP", _VALUE + "-2")
    assert replaced.json()["created"] is False

    for body in (put.text, listing.text, replaced.text):
        assert _VALUE not in body

    assert client.delete(f"/secrets/{mine[0]['id']}").status_code == 204
    assert client.delete(f"/secrets/{mine[0]['id']}").status_code == 404
    assert all(s["name"] != "ROUND_TRIP" for s in client.get("/secrets").json())


def test_invalid_names_and_values_are_rejected_without_echo(client: TestClient) -> None:
    assert _put(client, "1bad", _VALUE).status_code == 400
    empty = _put(client, "GOOD_NAME", "")
    assert empty.status_code == 400
    too_long = _put(client, "GOOD_NAME", "x" * 9000)
    assert too_long.status_code == 400
    assert "x" * 100 not in too_long.text


def test_value_is_ciphertext_at_rest_and_resolves_back(
    client: TestClient, migrated_db: DatabaseConnection,
) -> None:
    _put(client, "AT_REST", _VALUE)

    async def stored() -> bytes:
        async with migrated_db.session() as session:
            return bytes(
                (
                    await session.execute(
                        text(
                            "SELECT value FROM secrets WHERE user_id = :u "
                            "ORDER BY created_at DESC LIMIT 1"
                        ),
                        {"u": OWNER_USER_ID},
                    )
                ).scalar_one()
            )

    assert _VALUE.encode() not in client.portal.call(stored)

    repo = SecretRepository(migrated_db)
    assert client.portal.call(repo.resolve_many, OWNER_USER_ID, ["AT_REST"]) == {"AT_REST": _VALUE}
    assert _delete(client, "AT_REST") == 204


def test_resolving_a_missing_secret_names_it_and_nothing_else(
    client: TestClient, migrated_db: DatabaseConnection,
) -> None:
    repo = SecretRepository(migrated_db)
    with pytest.raises(SecretUnavailableError, match="NOT_THERE"):
        client.portal.call(repo.resolve_many, OWNER_USER_ID, ["NOT_THERE"])


def test_a_secret_is_its_persons_alone(
    client: TestClient, migrated_db: DatabaseConnection,
) -> None:
    """One name, two people: neither lists, resolves, replaces or deletes the
    other's, and the other's row does not open."""
    other = client.portal.call(insert_user, migrated_db)
    _put(client, "SHARED_NAME", _VALUE)
    owners = client.get("/secrets").json()[0]["id"]
    repo = SecretRepository(migrated_db)

    act_as(client.app, user_scope(other))  # type: ignore[arg-type]
    assert client.get("/secrets").json() == []
    assert client.delete(f"/secrets/{owners}").status_code == 404
    assert _put(client, "SHARED_NAME", "other").json()["created"] is True
    with keys_of(other):
        assert client.portal.call(repo.resolve_many, other, ["SHARED_NAME"]) == {
            "SHARED_NAME": "other",
        }
        with pytest.raises(SecretUnavailableError):
            client.portal.call(repo.resolve_many, OWNER_USER_ID, ["SHARED_NAME"])
    assert client.portal.call(repo.resolve_many, OWNER_USER_ID, ["SHARED_NAME"]) == {
        "SHARED_NAME": _VALUE,
    }


def test_a_locked_person_is_told_so(client: TestClient) -> None:
    TEST_KEYS.lock(OWNER_USER_ID)
    try:
        assert client.get("/secrets").status_code == 423
        assert _put(client, "LOCKED", _VALUE).status_code == 423
    finally:
        TEST_KEYS.unlock(OWNER_USER_ID)
