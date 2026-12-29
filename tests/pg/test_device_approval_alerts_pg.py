"""A new device asks to be let in: the person's phone is told, and untold."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from mail_verdict.alerts.device_approvals import settle_approvals
from mail_verdict.auth.scope import Scope
from mail_verdict.core.encryption import encrypt
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Alert, DeviceApproval
from mail_verdict.push import relay
from mail_verdict.push.vapid import VapidKeyRepository
from mail_verdict.settings.service import SettingsService
from tests.helpers.pipeline_pg import insert_user
from tests.pg.test_native_push_pg import (  # noqa: F401 -- fixtures
    _FakeRelay,
    _register,
    fake_relay,
    settings_service,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("instance_key", "settings_service")]


async def _push_tasks() -> None:
    from mail_verdict.alerts import dispatch

    for task in list(dispatch._background_push_tasks):
        await task


async def test_a_waiting_device_is_pushed_once_without_its_digits_and_taken_back(
    migrated_db: DatabaseConnection, fake_relay: _FakeRelay,  # noqa: F811
    settings_service: SettingsService,  # noqa: F811
    instance_key: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada = await insert_user(migrated_db)
    phone = await _register(migrated_db, fake_relay.client, user_id=ada, muted=["system", "mail"])
    monkeypatch.setattr(relay, "_relay_client", fake_relay.client)
    vapid = VapidKeyRepository(migrated_db, instance_key)
    asked = uuid.uuid4()
    async with migrated_db.session() as session:
        session.add(DeviceApproval(
            id=asked, user_id=ada, kind="browser", label=encrypt("Firefox at home", instance_key),
            digits="47", copy="one", secret=b"sealed",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        ))
    scope = await Scope.for_user(migrated_db, ada)
    with scope.unsealed():
        await settings_service.load_user(ada)
        await settle_approvals(migrated_db, scope, None, vapid)
        await settle_approvals(migrated_db, scope, None, vapid)
        await _push_tasks()

        [push] = [p for p in fake_relay.for_ticket(phone.ticket) if p["type"] == "alert"]
        content = phone.opened(push)
        assert content["kind"] == "device_approval" and content["approval_id"] == str(asked)
        assert "Firefox at home" in content["body"]
        assert "47" not in json.dumps({k: content[k] for k in ("title", "body", "url")})
        assert 0 < push["ttl_seconds"] <= 600

        async with migrated_db.session() as session:
            await session.execute(
                update(DeviceApproval).where(DeviceApproval.id == asked).values(state="approved")
            )
        await settle_approvals(migrated_db, scope, None, vapid)
    async with migrated_db.session() as session:
        dismissed = await session.scalar(
            select(Alert.dismissed_at).where(Alert.object_id == asked)
        )
    assert dismissed is not None
