"""
A refused scoped key leaves a trail and tells its user, against a real
database: one audit row per key and route and hour with the repeats counted,
a cap on how many rows one key can write, and one alert per key and day for
the key's own user.
"""

from __future__ import annotations

import uuid
from contextlib import AbstractContextManager
from typing import Any

import pytest
from sqlalchemy import select

from mail_verdict.alerts import access_key_refused
from mail_verdict.alerts.access_key_refused import record_refusal
from mail_verdict.auth.grants import Grant, Refusal
from mail_verdict.auth.principal import OWNER_USER_ID, Principal
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import AccessKeyEvent, Alert, UserIdentity
from mail_verdict.seal.keys import ring_for, unsealed


async def _key(db: DatabaseConnection, label: str | None = "Calendar sync") -> Principal:
    subject = f"refused-key-{uuid.uuid4()}"
    with _open():
        async with db.session() as session:
            session.add(UserIdentity(
                subject=subject, user_id=OWNER_USER_ID, label=label, access="scoped",
                scopes=["calendar:read"],
            ))
    return Principal(
        user_id=OWNER_USER_ID, subject=subject, is_admin=False,
        grant=Grant(frozenset({"calendar:read"})),
    )


def _open() -> AbstractContextManager[None]:
    """The owner's content, for the test's own reading. What is tested binds
    no keys, as the gate has none."""
    return unsealed(ring_for(OWNER_USER_ID, frozenset()))


async def _events(db: DatabaseConnection, subject: str) -> list[dict[str, Any] | None]:
    with _open():
        async with db.session() as session:
            return list(await session.scalars(
                select(AccessKeyEvent.detail).where(
                    AccessKeyEvent.subject == subject, AccessKeyEvent.kind == "refused",
                ).order_by(AccessKeyEvent.at)
            ))


async def _alerts(db: DatabaseConnection, subject: str) -> list[Alert]:
    with _open():
        async with db.session() as session:
            return list(await session.scalars(
                select(Alert).where(Alert.dedupe_key.like(f"access-key-refused:{subject}:%"))
            ))


@pytest.mark.asyncio
async def test_a_repeat_counts_on_the_same_row_and_another_route_gets_its_own(
    migrated_db: DatabaseConnection,
) -> None:
    key = await _key(migrated_db)

    for _ in range(3):
        await record_refusal(key, Refusal(None, "GET /api/accounts"))
    await record_refusal(key, Refusal("calendar:write", "POST /api/calendar/events"))

    assert await _events(migrated_db, key.subject) == [
        {"what": "GET /api/accounts", "scope": None, "count": 3},
        {"what": "POST /api/calendar/events", "scope": "calendar:write", "count": 1},
    ]


@pytest.mark.asyncio
async def test_a_name_longer_than_the_bound_is_cut_before_it_is_stored_or_shown(
    migrated_db: DatabaseConnection,
) -> None:
    key = await _key(migrated_db)

    await record_refusal(key, Refusal(None, "tool " + "x" * 5000))

    (event,) = await _events(migrated_db, key.subject)
    (alert,) = await _alerts(migrated_db, key.subject)
    assert event is not None and len(event["what"]) == 200
    assert alert.body is not None and len(alert.body) < 400


@pytest.mark.asyncio
async def test_a_key_probing_many_routes_cannot_write_more_than_the_cap(
    migrated_db: DatabaseConnection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(access_key_refused, "MAX_ROWS_PER_HOUR", 3)
    key = await _key(migrated_db)

    for number in range(6):
        await record_refusal(key, Refusal(None, f"GET /api/probe-{number}"))

    events = await _events(migrated_db, key.subject)
    assert len(events) == 3
    assert sum(e["count"] + e.get("suppressed", 0) for e in events if e) == 6


@pytest.mark.asyncio
async def test_the_alert_goes_to_the_keys_user_once_a_day_and_names_the_key(
    migrated_db: DatabaseConnection,
) -> None:
    key = await _key(migrated_db, label="Calendar sync")

    await record_refusal(key, Refusal(None, "GET /api/accounts"))
    await record_refusal(key, Refusal(None, "POST /api/outbox"))

    (alert,) = await _alerts(migrated_db, key.subject)
    assert alert.kind == "access_key_refused"
    assert alert.user_id == OWNER_USER_ID and alert.account_id is None
    assert alert.body is not None
    assert "Calendar sync" in alert.body and "GET /api/accounts" in alert.body


@pytest.mark.asyncio
async def test_an_unlabelled_key_is_named_by_its_subject(migrated_db: DatabaseConnection) -> None:
    key = await _key(migrated_db, label=None)

    await record_refusal(key, Refusal(None, "GET /api/accounts"))

    (alert,) = await _alerts(migrated_db, key.subject)
    assert alert.body is not None and key.subject in alert.body


@pytest.mark.asyncio
async def test_a_failure_to_record_never_reaches_the_caller(
    migrated_db: DatabaseConnection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(*args: object) -> None:
        raise RuntimeError("database gone")

    monkeypatch.setattr(access_key_refused, "_record", broken)

    await record_refusal(await _key(migrated_db), Refusal(None, "GET /api/accounts"))
