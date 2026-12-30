"""
The device side of the calendar alert kinds, against a real database:
reminder and invitation alerts stay out of the bell's list, counts and badge
while the lookup phones withdraw notifications by still answers for them; they
reach only a device that switched each kind on, under the right channel mute;
and the time zone a device reports places all-day reminder times.

Nothing produces either kind here, so the alerts are rows the tests insert.
Every test acts for a user of its own: the database is shared across the run,
and a zone stored for the instance owner would move other modules' all-day
reminder times.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mail_verdict.api.alerts import router as alerts_router
from mail_verdict.api.calendar_events import router as events_router
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Alert
from mail_verdict.database.repository import AlertRepository, PushSubscriptionRepository
from mail_verdict.push.vapid import VapidKeyRepository
from mail_verdict.seal.keys import unsealed
from mail_verdict.settings.service import init_settings_service, reset_settings_service
from tests.helpers.auth import act_as, user_scope
from tests.helpers.pipeline_pg import insert_user
from tests.helpers.sealed_pg import TEST_KEYS
from tests.pg.test_calendar_reminders_api_pg import _seed_calendar
from tests.pg.test_native_push_pg import (  # noqa: F401 -- fake_relay is a fixture
    _ENCRYPTION_KEY,
    _FakeRelay,
    _register_body,
    fake_relay,
)

pytestmark = pytest.mark.usefixtures("owner_keys", "instance_key")

_CALENDAR_DB = "mail_verdict.api.calendar_events.get_db_connection"


class _Person:
    """A user of the test's own, the client acting for them, and the scope
    that client acts as (re-pointed when the test gives them a calendar)."""

    def __init__(self, app: FastAPI, client: TestClient, user_id: uuid.UUID) -> None:
        self.app, self.client, self.user_id = app, client, user_id
        self.act_as()

    def act_as(self, dav_account_ids: tuple[uuid.UUID, ...] = ()) -> Scope:
        scope = user_scope(self.user_id, dav_account_ids=dav_account_ids)
        act_as(self.app, scope)
        return scope

    def call(self, fn: Callable[..., Any], *args: Any) -> Any:
        return self.client.portal.call(fn, *args)


@pytest.fixture()
def person(
    migrated_db: DatabaseConnection,
    fake_relay: _FakeRelay,  # noqa: F811 -- the relay native registration posts to
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[_Person]:
    app = FastAPI()
    app.include_router(alerts_router)
    app.include_router(events_router)
    monkeypatch.setattr(
        "mail_verdict.push.vapid._vapid_repo", VapidKeyRepository(migrated_db, _ENCRYPTION_KEY),
    )
    with TestClient(app) as client, patch(_CALENDAR_DB, return_value=migrated_db):
        client.portal.call(init_settings_service, migrated_db)
        try:
            yield _Person(app, client, client.portal.call(insert_user, migrated_db))
        finally:
            reset_settings_service()


async def _insert_alerts(
    db: DatabaseConnection, user_id: uuid.UUID, kinds: tuple[str, ...],
) -> dict[str, uuid.UUID]:
    """One delivered, undismissed alert of each kind for the user."""
    now = datetime.now(timezone.utc)
    ids = {kind: uuid.uuid4() for kind in kinds}
    ring = TEST_KEYS.ring_of_everything(user_id)
    async with db.session() as session:
        for kind, alert_id in ids.items():
            session.add(Alert(
                id=alert_id, kind=kind, deliver_at=now, delivered_at=now, title=kind,
                dedupe_key=f"{kind}:{alert_id}", user_id=user_id,
            ))
        with unsealed(ring):
            await session.commit()
    return ids


def _register(person: _Person, **fields: Any) -> dict[str, Any]:
    response = person.client.post("/alerts/subscriptions/native", json=_register_body(**fields))
    assert response.status_code == 201, response.text
    result: dict[str, Any] = response.json()
    return result


def _patch(person: _Person, device: dict[str, Any], **fields: Any) -> dict[str, Any]:
    response = person.client.patch(f"/alerts/subscriptions/{device['id']}", json=fields)
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()
    return result


class TestOutOfTheBell:
    def test_calendar_alerts_are_not_listed_counted_or_cleared_but_lookup_knows_them(
        self, person: _Person, migrated_db: DatabaseConnection,
    ) -> None:
        ids = person.call(
            _insert_alerts, migrated_db, person.user_id,
            ("outbox_stalled", "reminder", "invitation"),
        )
        calendar = {ids["reminder"], ids["invitation"]}
        device = _register(person)

        listed = {a["id"] for a in person.client.get("/alerts").json()}
        unseen = person.client.get("/alerts/unseen-count").json()
        badge = person.client.get("/alerts/badge", params={"subscription_id": device["id"]})
        looked_up = person.client.post(
            "/alerts/lookup", json={"ids": [str(i) for i in ids.values()]},
        ).json()

        assert listed == {str(ids["outbox_stalled"])}
        assert unseen == {"unseen": 1, "by_kind": {"outbox_stalled": 1}}
        assert badge.json() == {"count": 1}
        assert {a["id"]: a["dismissed_at"] for a in looked_up} == {
            str(i): None for i in ids.values()
        }

        assert person.client.post("/alerts/dismiss-all").status_code == 204
        after_clearing = person.client.post(
            "/alerts/lookup", json={"ids": [str(i) for i in calendar]},
        ).json()
        assert {a["id"]: a["dismissed_at"] for a in after_clearing} == {
            str(i): None for i in calendar
        }

    def test_a_dismissed_calendar_alert_is_named_for_withdrawal(
        self, person: _Person, migrated_db: DatabaseConnection,
    ) -> None:
        """The ids a push's `resolved` carries, so other devices withdraw the
        banner."""
        ids = person.call(_insert_alerts, migrated_db, person.user_id, ("reminder", "invitation"))
        repo = AlertRepository(migrated_db)
        scope = user_scope(person.user_id)
        for alert_id in ids.values():
            assert person.call(repo.dismiss, scope, alert_id) is True

        resolved = person.call(
            lambda: repo.recently_resolved(
                scope, kinds=("reminder", "invitation"), limit=10, within=timedelta(hours=1),
            ),
        )
        assert set(resolved) == set(ids.values())


class TestWhoIsSentTo:
    @pytest.mark.asyncio
    async def test_each_kind_reaches_only_devices_that_switched_it_on_under_its_mute(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        user_id = await insert_user(migrated_db)
        audience = str(user_id)
        repo = PushSubscriptionRepository(migrated_db)

        async def device(**prefs: Any) -> uuid.UUID:
            sub = await repo.upsert(
                user_id, endpoint=f"https://push.example/{uuid.uuid4()}", p256dh="p", auth="a",
                label=None,
            )
            await repo.update_prefs(sub.id, **prefs)
            return sub.id

        untouched = await device()
        reminders = await device(reminders_enabled=True)
        invitations = await device(invitations_enabled=True)
        both_muted_mail = await device(
            reminders_enabled=True, invitations_enabled=True, muted_channels=["mail"],
        )
        both_muted_everything = await device(
            reminders_enabled=True, invitations_enabled=True, muted_channels=["mail", "system"],
        )

        async def reached(kind: str, folder_id: uuid.UUID | None = None) -> set[uuid.UUID]:
            subs = await repo.list_for_alert(audience, kind=kind, folder_id=folder_id)
            return {s.id for s in subs}

        assert await reached("reminder") == {reminders, both_muted_mail, both_muted_everything}
        assert await reached("invitation") == {invitations}
        assert untouched in await reached("outbox_stalled")

    @pytest.mark.asyncio
    async def test_a_summary_reaches_devices_that_chose_one_of_its_folders(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        user_id = await insert_user(migrated_db)
        repo = PushSubscriptionRepository(migrated_db)
        chosen, other = uuid.uuid4(), uuid.uuid4()

        async def device(folders: list[uuid.UUID] | None) -> uuid.UUID:
            sub = await repo.upsert(
                user_id, endpoint=f"https://push.example/{uuid.uuid4()}", p256dh="p", auth="a",
                label=None,
            )
            await repo.update_prefs(sub.id, alert_folder_ids=folders)
            return sub.id

        every, one = await device(None), await device([chosen, other])
        await device([])
        await device([uuid.uuid4()])

        async def reached(*folder_ids: uuid.UUID) -> set[uuid.UUID]:
            found = await repo.list_for_alert(
                str(user_id), kind="mail_summary", folder_id=None, folder_ids=folder_ids,
            )
            return {s.id for s in found}

        assert await reached(chosen) == await reached(uuid.uuid4(), other) == {every, one}
        assert await reached(uuid.uuid4()) == {every}
        assert await reached() == {every}

    @pytest.mark.asyncio
    async def test_an_invitation_follows_the_folders_a_device_alerts_for(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        user_id = await insert_user(migrated_db)
        repo = PushSubscriptionRepository(migrated_db)
        alerting, elsewhere = uuid.uuid4(), uuid.uuid4()
        sub = await repo.upsert(
            user_id, endpoint=f"https://push.example/{uuid.uuid4()}", p256dh="p", auth="a",
            label=None,
        )
        await repo.update_prefs(sub.id, invitations_enabled=True, alert_folder_ids=[alerting])

        async def reached(folder_id: uuid.UUID) -> bool:
            subs = await repo.list_for_alert(str(user_id), kind="invitation", folder_id=folder_id)
            return sub.id in {s.id for s in subs}

        assert (await reached(alerting), await reached(elsewhere)) == (True, False)


class TestDeviceSwitches:
    def test_a_device_registers_with_both_kinds_off_and_switches_each_through_patch(
        self, person: _Person,
    ) -> None:
        body = _register_body()
        device = person.client.post("/alerts/subscriptions/native", json=body).json()
        assert (device["reminders_enabled"], device["invitations_enabled"]) == (False, False)

        _patch(person, device, invitations_enabled=True)
        patched = _patch(person, device, reminders_enabled=True)
        refreshed = person.client.post(
            "/alerts/subscriptions/native",
            json=_register_body(installation_id=body["installation_id"]),
        ).json()
        [listed] = [
            d for d in person.client.get("/alerts/subscriptions").json() if d["id"] == device["id"]
        ]

        assert (patched["reminders_enabled"], patched["invitations_enabled"]) == (True, True)
        assert refreshed["id"] == device["id"]
        assert (refreshed["reminders_enabled"], refreshed["invitations_enabled"]) == (True, True)
        assert (listed["reminders_enabled"], listed["invitations_enabled"]) == (True, True)


class TestTimeZone:
    def test_a_zone_is_taken_on_registration_kept_on_refresh_and_changed_by_patch(
        self, person: _Person,
    ) -> None:
        body = _register_body(time_zone="Europe/Berlin")
        registered = person.client.post("/alerts/subscriptions/native", json=body).json()
        refreshed = person.client.post(
            "/alerts/subscriptions/native",
            json={**_register_body(installation_id=body["installation_id"])},
        ).json()
        patched = _patch(person, registered, time_zone="America/New_York")

        assert registered["time_zone"] == "Europe/Berlin"
        assert refreshed["id"] == registered["id"]
        assert refreshed["time_zone"] == "Europe/Berlin"
        assert patched["time_zone"] == "America/New_York"

    def test_a_browser_registers_its_zone(
        self, person: _Person, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("mail_verdict.api.alerts.check_push_endpoint", AsyncMock())
        response = person.client.post(
            "/alerts/subscriptions",
            json={
                "endpoint": f"https://push.example/{uuid.uuid4()}",
                "keys": {"p256dh": "p", "auth": "a"}, "time_zone": "Europe/Lisbon",
            },
        )

        assert response.status_code == 201, response.text
        assert response.json()["time_zone"] == "Europe/Lisbon"

    def test_a_zone_this_server_does_not_know_is_refused(self, person: _Person) -> None:
        device = _register(person)

        registering = person.client.post(
            "/alerts/subscriptions/native", json=_register_body(time_zone="Mars/Olympus"),
        )
        patching = person.client.patch(
            f"/alerts/subscriptions/{device['id']}", json={"time_zone": "Mars/Olympus"},
        )

        assert (registering.status_code, patching.status_code) == (422, 422)
        assert "time_zone" in registering.text and "time_zone" in patching.text
        assert person.client.get("/alerts/subscriptions").json()[0]["time_zone"] is None

    @pytest.mark.asyncio
    async def test_the_users_zone_is_the_last_one_a_device_changed_to(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """A device that keeps reporting the zone it always had does not take
        the user's zone back from one that reported a new zone since."""
        user_id = await insert_user(migrated_db)
        repo = PushSubscriptionRepository(migrated_db)
        assert await repo.latest_time_zone(user_id) is None

        async def device(zone: str) -> uuid.UUID:
            sub = await repo.upsert(
                user_id, endpoint=f"https://push.example/{uuid.uuid4()}", p256dh="p", auth="a",
                label=None, time_zone=zone,
            )
            return sub.id

        home = await device("Europe/Berlin")
        await device("Europe/Lisbon")
        await repo.update_prefs(home, time_zone="Europe/Berlin")
        after_same_again = await repo.latest_time_zone(user_id)
        await repo.update_prefs(home, time_zone="Asia/Tokyo")

        assert after_same_again == "Europe/Lisbon"
        assert await repo.latest_time_zone(user_id) == "Asia/Tokyo"


class TestAllDayReminderZone:
    def test_an_all_day_reminder_uses_the_stored_zone_over_the_requests(
        self, person: _Person, migrated_db: DatabaseConnection,
    ) -> None:
        calendar = person.call(_seed_calendar, migrated_db)
        person.act_as(dav_account_ids=(calendar["dav_account_id"],))

        def create() -> dict[str, Any]:
            created = person.client.post("/calendar/events", json={
                "calendar_id": str(calendar["calendar_id"]), "summary": "Christmas Eve",
                "dtstart": "2026-12-24T00:00:00Z", "dtend": "2026-12-25T00:00:00Z",
                "all_day": True, "reminders": [{"offset_minutes": 540}],
            })
            assert created.status_code == 201, created.text
            result: dict[str, Any] = created.json()
            return result

        def fires_at(object_id: str, tz: str) -> str:
            listed = person.client.get("/calendar/events", params={
                "month": "2026-12", "calendars": str(calendar["calendar_id"]), "tz": tz,
            })
            assert listed.status_code == 200, listed.text
            [instance] = [e for e in listed.json()["events"] if e["object_id"] == object_id]
            result: str = instance["reminders"][0]["fires_at"]
            return result

        before = create()
        assert fires_at(before["object_id"], "America/New_York") == "2026-12-24T14:00:00Z"
        _register(person, time_zone="Europe/Berlin")
        after = create()

        assert fires_at(before["object_id"], "America/New_York") == "2026-12-24T08:00:00Z"
        assert after["reminders"][0]["fires_at"] == "2026-12-24T08:00:00Z"
        assert before["reminders"][0]["fires_at"] == "2026-12-24T09:00:00Z"
