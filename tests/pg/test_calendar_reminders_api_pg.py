"""
The events API's date ranges, reminder ids and "reminds", an event's own
link, the mail an event is made from, and a calendar's "Reminders from this
calendar" -- against a real database and a real PostIMAP.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import datetime
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from mail_verdict.api.calendar_events import router as events_router
from mail_verdict.api.calendars import router as calendars_router
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Identity
from mail_verdict.postimap.actions import create_object
from mail_verdict.settings.service import init_settings_service, reset_settings_service
from tests.helpers.auth import act_as, act_as_owner_of_everything, user_scope

_TARGET = "mail_verdict.api.calendar_events.get_db_connection"
_CALENDARS_TARGET = "mail_verdict.api.calendars.get_db_connection"
_BERLIN = ZoneInfo("Europe/Berlin")


@pytest.fixture()
def app(migrated_db: DatabaseConnection) -> FastAPI:
    app = FastAPI()
    app.include_router(events_router)
    app.include_router(calendars_router)
    act_as_owner_of_everything(app, migrated_db)
    return app


@pytest.fixture()
def client(app: FastAPI, migrated_db: DatabaseConnection) -> Iterator[TestClient]:
    with (
        TestClient(app) as c,
        patch(_TARGET, return_value=migrated_db),
        patch(_CALENDARS_TARGET, return_value=migrated_db),
    ):
        c.portal.call(init_settings_service, migrated_db)
        yield c
        c.portal.call(reset_settings_service)


async def _seed_calendar(db: DatabaseConnection, *, read_only: bool = False) -> dict[str, Any]:
    dav_account_id, calendar_id = uuid.uuid4(), uuid.uuid4()
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO dav_accounts (id, name, url, username, password) "
                "VALUES (:id, :name, 'https://dav.example.com/', 'user@example.com', "
                "'\\x00' || convert_to('pw', 'UTF8'))"
            ),
            {"id": dav_account_id, "name": f"dav-{dav_account_id}"},
        )
        await session.execute(
            text(
                "INSERT INTO dav_collections (id, account_id, kind, slug, display_name, read_only) "
                "VALUES (:id, :account_id, 'calendar', 'work', 'Work', :read_only)"
            ),
            {"id": calendar_id, "account_id": dav_account_id, "read_only": read_only},
        )
        await session.commit()
    return {"dav_account_id": dav_account_id, "calendar_id": calendar_id}


async def _seed_read_only_calendar(db: DatabaseConnection) -> dict[str, Any]:
    return await _seed_calendar(db, read_only=True)


async def _seed_mailbox(
    db: DatabaseConnection, folder_role: str | None = None, email: str | None = None,
) -> dict[str, Any]:
    """A mail account with one folder and one message in it, and an
    identity when `email` is given."""
    account_id, folder_id, message_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    header = f"<{message_id}@example.com>"
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO accounts (id, name, imap_host, imap_port, imap_user, imap_password, "
                "is_active) VALUES (:id, :name, 'imap.example.com', 993, 'user@example.com', "
                "'\\x00' || convert_to('pw', 'UTF8'), false)"
            ),
            {"id": account_id, "name": f"acct-{account_id}"},
        )
        await session.execute(
            text(
                "INSERT INTO folders (id, account_id, imap_name, special_use) "
                "VALUES (:id, :account_id, 'Mail', :role)"
            ),
            {"id": folder_id, "account_id": account_id, "role": folder_role},
        )
        await session.execute(
            text(
                "INSERT INTO messages (id, account_id, folder_id, imap_uid, thread_id, "
                "message_id, subject, from_addr, received_at, size_bytes) VALUES "
                "(:id, :account_id, :folder_id, 1, :id, :header, 'Kickoff', "
                "'anna@example.com', now(), 1024)"
            ),
            {"id": message_id, "account_id": account_id, "folder_id": folder_id, "header": header},
        )
        identity_id = None
        if email is not None:
            identity_id = uuid.uuid4()
            session.add(Identity(id=identity_id, account_id=account_id, email=email))
        await session.commit()
    return {
        "account_id": account_id, "folder_id": folder_id, "message_id": message_id,
        "header": header, "identity_id": identity_id,
    }


async def _store_event(db: DatabaseConnection, calendar: dict[str, Any], data: str) -> uuid.UUID:
    """An event as a DAV server would hand it over, written to the mirror."""
    async with db.session() as session:
        obj = await create_object(
            session, dav_account_id=calendar["dav_account_id"],
            collection_id=calendar["calendar_id"], data=data,
        )
        await session.commit()
    return obj.id


async def _execute(db: DatabaseConnection, sql: str, params: dict[str, Any]) -> None:
    async with db.session() as session:
        await session.execute(text(sql), params)
        await session.commit()


def _create(client: TestClient, calendar: dict[str, Any], **fields: Any) -> dict[str, Any]:
    body = {
        "calendar_id": str(calendar["calendar_id"]), "summary": "Planning",
        "dtstart": "2026-12-21T10:00:00", "dtend": "2026-12-21T11:00:00",
        "tz": "Europe/Berlin", **fields,
    }
    created = client.post("/calendar/events", json=body)
    assert created.status_code == 201, created.text
    result: dict[str, Any] = created.json()
    return result


def _instances(
    client: TestClient, calendar: dict[str, Any], object_id: str, **params: Any,
) -> list[dict[str, Any]]:
    listed = client.get(
        "/calendar/events", params={"calendars": str(calendar["calendar_id"]), **params},
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["truncated"] is False
    return [e for e in listed.json()["events"] if e["object_id"] == object_id]


class TestRange:
    def test_a_range_over_a_month_edge_and_the_change_to_summer_time_lists_each_once(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar = client.portal.call(_seed_calendar, migrated_db)
        created = _create(
            client, calendar, summary="Daily", dtstart="2027-03-25T09:00:00",
            dtend="2027-03-25T09:30:00", rrule="FREQ=DAILY;COUNT=10",
        )
        object_id = created["object_id"]

        ranged = _instances(
            client, calendar, object_id, start="2027-03-25", end="2027-04-04", tz="Europe/Berlin",
        )
        march = _instances(client, calendar, object_id, month="2027-03", tz="Europe/Berlin")
        april = _instances(client, calendar, object_id, month="2027-04", tz="Europe/Berlin")

        starts = [datetime.fromisoformat(e["dtstart"]).astimezone(_BERLIN) for e in ranged]
        assert [s.day for s in starts] == [25, 26, 27, 28, 29, 30, 31, 1, 2, 3]
        assert {(s.hour, s.minute) for s in starts} == {(9, 0)}
        assert len({e["recurrence_id"] for e in ranged}) == 10
        assert [e["recurrence_id"] for e in march + april] == [e["recurrence_id"] for e in ranged]

    def test_the_end_day_is_not_listed(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar = client.portal.call(_seed_calendar, migrated_db)
        created = _create(
            client, calendar, dtstart="2026-12-22T00:30:00", dtend="2026-12-22T01:00:00",
        )

        until_the_day = _instances(
            client, calendar, created["object_id"], start="2026-12-21", end="2026-12-22",
            tz="Europe/Berlin",
        )
        with_the_day = _instances(
            client, calendar, created["object_id"], start="2026-12-21", end="2026-12-23",
            tz="Europe/Berlin",
        )

        assert (len(until_the_day), len(with_the_day)) == (0, 1)

    @pytest.mark.parametrize(
        "params",
        [
            {"month": "2026-12", "start": "2026-12-01", "end": "2026-12-31"},
            {"start": "2026-12-01"},
            {},
            {"start": "2026-12-10", "end": "2026-12-10"},
            {"start": "2026-12-01", "end": "2027-03-12"},
            {"start": "2026-12-01", "end": "2026-12-08", "tz": "Mars/Olympus"},
        ],
        ids=["month and range", "start alone", "nothing", "empty range", "101 days",
             "unknown zone"],
    )
    def test_a_window_that_is_not_one_month_or_one_range_is_refused(
        self, client: TestClient, params: dict[str, str],
    ) -> None:
        listed = client.get("/calendar/events", params=params)

        assert listed.status_code == 400, listed.text


class TestReminders:
    def test_every_instance_names_its_reminder_and_when_it_fires(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar = client.portal.call(_seed_calendar, migrated_db)
        created = _create(
            client, calendar, dtstart="2026-12-21T15:00:00", dtend="2026-12-21T15:45:00",
            rrule="FREQ=WEEKLY;COUNT=2", reminders=[{"offset_minutes": -15}],
        )
        first, second = _instances(client, calendar, created["object_id"], month="2026-12")

        [one], [two] = first["reminders"], second["reminders"]
        assert one["fires_at"] == "2026-12-21T13:45:00Z"
        assert two["fires_at"] == "2026-12-28T13:45:00Z"
        assert one["id"].startswith("mvr-") and one["id"].endswith("@20261221T134500Z")
        assert one["id"].split("@")[0] != two["id"].split("@")[0]
        assert first["reminds"] is True

        detail = client.get(
            f"/calendar/events/{created['object_id']}",
            params={"recurrence_id": second["recurrence_id"]},
        )
        assert detail.status_code == 200, detail.text
        assert detail.json()["reminders"] == second["reminders"]

    def test_an_all_day_reminder_follows_the_zone_the_request_names(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar = client.portal.call(_seed_calendar, migrated_db)
        created = _create(
            client, calendar, summary="Christmas Eve", dtstart="2026-12-24T00:00:00Z",
            dtend="2026-12-25T00:00:00Z", all_day=True, tz=None,
            reminders=[{"offset_minutes": 540}],
        )
        object_id = created["object_id"]

        [berlin] = _instances(client, calendar, object_id, month="2026-12", tz="Europe/Berlin")
        [utc] = _instances(client, calendar, object_id, month="2026-12")
        detail = client.get(f"/calendar/events/{object_id}", params={"tz": "Europe/Berlin"})

        assert berlin["reminders"][0]["fires_at"] == "2026-12-24T08:00:00Z"
        assert utc["reminders"][0]["fires_at"] == "2026-12-24T09:00:00Z"
        assert detail.json()["reminders"] == berlin["reminders"]

    def test_a_reminder_sent_back_with_its_id_is_stored_as_its_trigger(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar = client.portal.call(_seed_calendar, migrated_db)
        created = _create(client, calendar, reminders=[{"offset_minutes": -15}])
        echoed = [{**created["reminders"][0], "offset_minutes": -30}]

        patched = client.patch(
            f"/calendar/events/{created['object_id']}", json={"reminders": echoed},
        )

        assert patched.status_code == 200, patched.text
        [reminder] = patched.json()["reminders"]
        assert reminder["offset_minutes"] == -30
        assert reminder["fires_at"] == "2026-12-21T08:30:00Z"
        assert reminder["id"] != created["reminders"][0]["id"]

    def test_a_read_only_calendar_reminds_only_once_switched_on(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar = client.portal.call(_seed_read_only_calendar, migrated_db)
        object_id = str(
            client.portal.call(
                _store_event, migrated_db, calendar,
                "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:holiday-1\r\n"
                "DTSTAMP:20261201T000000Z\r\nDTSTART:20261221T100000Z\r\n"
                "DTEND:20261221T110000Z\r\nSUMMARY:Team offsite\r\n"
                "BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:Reminder\r\n"
                "TRIGGER:-PT1H\r\nEND:VALARM\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
            )
        )

        def _calendar() -> dict[str, Any]:
            listed = client.get("/calendars")
            assert listed.status_code == 200, listed.text
            [found] = [c for c in listed.json() if c["id"] == str(calendar["calendar_id"])]
            return dict(found)

        [before] = _instances(client, calendar, object_id, month="2026-12")
        notify_before = _calendar()["notify_reminders"]
        switched = client.patch(
            f"/calendars/{calendar['calendar_id']}", json={"notify_reminders": True},
        )
        [after] = _instances(client, calendar, object_id, month="2026-12")
        reset = client.patch(
            f"/calendars/{calendar['calendar_id']}", json={"notify_reminders": None},
        )

        assert (notify_before, before["reminds"]) == (False, False)
        assert before["reminders"][0]["fires_at"] == "2026-12-21T09:00:00Z"
        assert switched.status_code == 200, switched.text
        assert switched.json()["notify_reminders"] is True
        assert after["reminds"] is True
        assert reset.json()["notify_reminders"] is False

    def test_an_unanswered_invitation_whose_mail_is_spam_does_not_remind(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar = client.portal.call(_seed_calendar, migrated_db)
        mailbox = client.portal.call(
            _seed_mailbox, migrated_db, "junk", "sam@example.com",
        )
        client.portal.call(
            _execute, migrated_db,
            "INSERT INTO calendar_prefs (collection_id, identity_id) VALUES (:c, :i)",
            {"c": calendar["calendar_id"], "i": mailbox["identity_id"]},
        )
        uid = f"invite-{uuid.uuid4().hex}"
        object_id = client.portal.call(
            _store_event, migrated_db, calendar,
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            f"UID:{uid}\r\nDTSTAMP:20261201T000000Z\r\nDTSTART:20261221T100000Z\r\n"
            "DTEND:20261221T110000Z\r\nSUMMARY:Kickoff\r\n"
            "ORGANIZER:mailto:anna@example.com\r\n"
            "ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:sam@example.com\r\n"
            "BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:Reminder\r\n"
            "TRIGGER:-PT15M\r\nEND:VALARM\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
        )
        client.portal.call(
            _execute, migrated_db,
            "INSERT INTO calendar_intake (id, account_id, msg_key, ical_uid, method, status, "
            "object_id) VALUES (:id, :a, :k, :u, 'REQUEST', 'imported', :o)",
            {
                "id": uuid.uuid4(), "a": mailbox["account_id"], "k": mailbox["header"],
                "u": uid, "o": object_id,
            },
        )

        [in_junk] = _instances(client, calendar, str(object_id), month="2026-12")
        client.portal.call(
            _execute, migrated_db, "UPDATE folders SET special_use = NULL WHERE id = :f",
            {"f": mailbox["folder_id"]},
        )
        [in_inbox] = _instances(client, calendar, str(object_id), month="2026-12")
        client.portal.call(
            _execute, migrated_db,
            "INSERT INTO verdicts (id, mail_id, account_id, message_id_hdr, msg_key, is_spam, "
            "source) VALUES (:id, :m, :a, :k, :k, true, 'ai')",
            {
                "id": uuid.uuid4(), "m": mailbox["message_id"], "a": mailbox["account_id"],
                "k": mailbox["header"],
            },
        )
        [verdict_spam] = _instances(client, calendar, str(object_id), month="2026-12")

        assert in_junk["partstat"] == "needs-action"
        assert in_junk["source_message_id"] == str(mailbox["message_id"])
        assert [in_junk["reminds"], in_inbox["reminds"], verdict_spam["reminds"]] == [
            False, True, False,
        ]


class TestLink:
    def test_a_link_round_trips_through_the_stored_event(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar = client.portal.call(_seed_calendar, migrated_db)
        created = _create(client, calendar, url="https://todo.example.com/items/42?x=1,2")
        object_id = created["object_id"]

        async def _stored(db: DatabaseConnection) -> str:
            async with db.session() as session:
                data = await session.scalar(
                    text("SELECT data FROM dav_objects WHERE id = :id"), {"id": object_id},
                )
            return str(data)

        stored = client.portal.call(_stored, migrated_db)
        read = client.get(f"/calendar/events/{object_id}").json()
        changed = client.patch(
            f"/calendar/events/{object_id}", json={"url": "https://example.org/b"},
        ).json()
        removed = client.patch(f"/calendar/events/{object_id}", json={"url": ""})

        assert created["url"] == "https://todo.example.com/items/42?x=1,2"
        assert "URL:https://todo.example.com/items/42?x=1,2" in stored
        assert read["url"] == created["url"]
        assert changed["url"] == "https://example.org/b"
        assert removed.status_code == 200, removed.text
        assert removed.json()["url"] is None

    def test_only_a_web_address_is_written_or_read_as_a_link(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar = client.portal.call(_seed_calendar, migrated_db)
        refused = client.post(
            "/calendar/events",
            json={
                "calendar_id": str(calendar["calendar_id"]), "summary": "x",
                "dtstart": "2026-12-21T10:00:00Z", "dtend": "2026-12-21T11:00:00Z",
                "url": "javascript:alert(1)",
            },
        )
        object_id = client.portal.call(
            _store_event, migrated_db, calendar,
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:script-link\r\n"
            "DTSTAMP:20261201T000000Z\r\nDTSTART:20261221T100000Z\r\n"
            "DTEND:20261221T110000Z\r\nSUMMARY:Synced\r\nURL:javascript:alert(1)\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n",
        )

        read = client.get(f"/calendar/events/{object_id}")

        assert refused.status_code == 422, refused.text
        assert read.status_code == 200, read.text
        assert read.json()["url"] is None


class TestSourceMail:
    def test_an_event_made_from_a_mail_names_it_until_the_mail_is_gone(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar = client.portal.call(_seed_calendar, migrated_db)
        mailbox = client.portal.call(_seed_mailbox, migrated_db)
        created = _create(client, calendar, source_message_id=str(mailbox["message_id"]))
        object_id = created["object_id"]

        read = client.get(f"/calendar/events/{object_id}").json()
        [listed] = _instances(client, calendar, object_id, month="2026-12")
        client.portal.call(
            _execute, migrated_db, "UPDATE messages SET expunged_at = now() WHERE id = :m",
            {"m": mailbox["message_id"]},
        )
        gone = client.get(f"/calendar/events/{object_id}").json()

        assert created["source_message_id"] == str(mailbox["message_id"])
        assert read["source_message_id"] == str(mailbox["message_id"])
        assert listed["source_message_id"] == str(mailbox["message_id"])
        assert gone["source_message_id"] is None

    def test_a_mail_of_another_person_or_none_at_all_makes_no_event(
        self, app: FastAPI, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar = client.portal.call(_seed_calendar, migrated_db)
        theirs = client.portal.call(_seed_mailbox, migrated_db)
        body = {
            "calendar_id": str(calendar["calendar_id"]), "summary": "Not mine",
            "dtstart": "2026-12-21T10:00:00Z", "dtend": "2026-12-21T11:00:00Z",
        }

        act_as(app, user_scope(uuid.uuid4(), dav_account_ids=[calendar["dav_account_id"]]))
        foreign = client.post(
            "/calendar/events", json={**body, "source_message_id": str(theirs["message_id"])},
        )
        missing = client.post(
            "/calendar/events", json={**body, "source_message_id": str(uuid.uuid4())},
        )
        listed = client.get(
            "/calendar/events",
            params={"month": "2026-12", "calendars": str(calendar["calendar_id"])},
        )

        assert foreign.status_code == 403, foreign.text
        assert missing.status_code == 404, missing.text
        assert missing.json()["detail"] == "Message not found"
        assert listed.status_code == 200, listed.text
        assert listed.json()["events"] == []
