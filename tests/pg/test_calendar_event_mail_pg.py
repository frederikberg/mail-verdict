"""
Who an event write mails, against a real database and a real PostIMAP:
`notify` on create, edit, delete and revert; no mail for a change of only
the person's own side (reminders, Busy/Free, calendar); a guest's own
edits; the guest list changed after creation; an occurrence reverted to
its series; an answer that carries the person's reminders.

Every assertion on mail reads the outbox rows of the calendar identity's
own mail account, which each test seeds afresh: the database is shared by
the whole invocation.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from mail_verdict.api.calendar_events import router as events_router
from mail_verdict.api.calendars import router as calendars_router
from mail_verdict.calendar import ical
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    CalendarPrefs,
    DavAccount,
    DavCollection,
    DavObject,
    Identity,
)
from mail_verdict.settings.service import init_settings_service, reset_settings_service
from tests.helpers.auth import act_as_owner_of_everything
from tests.helpers.dav_rows import dav_body, sent_drafts, sent_files, written_here
from tests.helpers.mail_rows import insert_row

_TARGET = "mail_verdict.api.calendar_events.get_db_connection"
_CALENDARS_TARGET = "mail_verdict.api.calendars.get_db_connection"
_ME = "organizer@work.example"


@pytest.fixture()
def client(migrated_db: DatabaseConnection) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(events_router)
    app.include_router(calendars_router)
    act_as_owner_of_everything(app, migrated_db)
    with (
        TestClient(app) as c,
        patch(_TARGET, return_value=migrated_db),
        patch(_CALENDARS_TARGET, return_value=migrated_db),
    ):
        c.portal.call(init_settings_service, migrated_db)
        yield c
        c.portal.call(reset_settings_service)


async def _seed(db: DatabaseConnection, *, identity: bool = True) -> dict[str, Any]:
    """A DAV account with two writable calendars, the first linked to an
    identity of a fresh, inactive mail account (PostIMAP leaves inactive
    accounts and their outbox alone)."""
    dav_account_id, calendar_id, other_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    account_id, identity_id = uuid.uuid4(), uuid.uuid4()
    async with db.session() as session:
        await insert_row(
            session, DavAccount, id=dav_account_id, name=f"dav-{dav_account_id}",
            url="https://dav.example.com/", username="user@example.com", password="pw",
        )
        for cid, slug in ((calendar_id, "work"), (other_id, "home")):
            await insert_row(
                session, DavCollection, id=cid, account_id=dav_account_id, kind="calendar",
                slug=slug, display_name=slug,
            )
        await insert_row(
            session, Account, id=account_id, name=f"acct-{account_id}",
            imap_host="imap.example.com", imap_port=993, imap_user="user@example.com",
            imap_password="pw", is_active=False,
        )
        await insert_row(session, Identity, id=identity_id, account_id=account_id, email=_ME)
        await session.flush()
        if identity:
            await insert_row(
                session, CalendarPrefs, collection_id=calendar_id, identity_id=identity_id,
            )
        await session.commit()
    return {
        "dav_account_id": dav_account_id, "calendar_id": calendar_id, "other_id": other_id,
        "account_id": account_id, "identity_id": identity_id,
    }


async def _seed_without_identity(db: DatabaseConnection) -> dict[str, Any]:
    return await _seed(db, identity=False)


async def _mails(db: DatabaseConnection, account_id: uuid.UUID) -> list[tuple[str, str, list[str]]]:
    """(iTIP method, subject, recipients) of every mail from this account,
    sorted so the order of sending does not matter."""
    async with db.session() as session:
        drafts = await sent_drafts(session, account_id=account_id)
        files = await sent_files(session, account_id)
    assert len(files) == len(drafts), "every mail from the calendar carries one invitation"
    return sorted(
        (meta["content_type"].split("method=")[1].split(";")[0], draft["subject"],
         sorted(draft["to"]))
        for draft, meta, _ in files
    )


async def _stored(db: DatabaseConnection, object_id: str) -> str:
    async with db.session() as session:
        return await dav_body(session, uuid.UUID(object_id))


async def _bodies(db: DatabaseConnection, calendar_id: uuid.UUID) -> dict[uuid.UUID, str]:
    """The live events of a calendar, each with its body."""
    async with db.session() as session:
        ids = list(await session.scalars(select(DavObject.id).where(
            DavObject.collection_id == calendar_id, DavObject.deleted_at.is_(None),
        )))
        return {object_id: await dav_body(session, object_id) for object_id in ids}


def _create(client: TestClient, world: dict[str, Any], **fields: Any) -> dict[str, Any]:
    body = {
        "calendar_id": str(world["calendar_id"]), "summary": "Planning",
        "dtstart": "2026-09-10T10:00:00+00:00", "dtend": "2026-09-10T11:00:00+00:00",
        **fields,
    }
    created = client.post("/calendar/events", json=body)
    assert created.status_code == 201, created.text
    return created.json()


def _guests(*emails: str) -> list[dict[str, str]]:
    return [{"email": e} for e in emails]


def _mails_of(client: TestClient, db: DatabaseConnection, world: dict[str, Any]) -> list[Any]:
    return client.portal.call(_mails, db, world["account_id"])


class TestNotify:
    def test_create_mails_the_guests_only_when_asked(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(_seed, migrated_db)
        quiet = _create(client, world, summary="Quiet", attendees=_guests("anna@example.com"),
                        notify=False)
        assert [a["email"] for a in quiet["attendees"]] == ["anna@example.com"]
        assert quiet["organizer"]["email"] == _ME
        assert quiet["mailed"] == {"invited": [], "updated": [], "cancelled": []}
        assert _mails_of(client, migrated_db, world) == []

        loud = _create(client, world, summary="Loud", attendees=_guests("anna@example.com"))
        assert loud["mailed"]["invited"] == ["anna@example.com"]
        assert _mails_of(client, migrated_db, world) == [
            ("REQUEST", "Invitation: Loud", ["anna@example.com"]),
        ]

    def test_an_edit_mails_the_guests_only_when_asked(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(_seed, migrated_db)
        event = _create(client, world, attendees=_guests("anna@example.com"), notify=False)

        quiet = client.patch(f"/calendar/events/{event['object_id']}", json={
            "dtstart": "2026-09-10T12:00:00+00:00", "dtend": "2026-09-10T13:00:00+00:00",
            "notify": False,
        })
        assert quiet.status_code == 200, quiet.text
        # Stored, and a new version for when the guests are told.
        assert quiet.json()["dtstart"].startswith("2026-09-10T12:00:00")
        assert quiet.json()["sequence"] == 1
        assert _mails_of(client, migrated_db, world) == []

        loud = client.patch(f"/calendar/events/{event['object_id']}", json={
            "summary": "Planning (moved)",
        })
        assert loud.status_code == 200, loud.text
        assert loud.json()["mailed"]["updated"] == ["anna@example.com"]
        assert _mails_of(client, migrated_db, world) == [
            ("REQUEST", "Updated: Planning (moved)", ["anna@example.com"]),
        ]

    def test_a_change_of_only_the_own_side_mails_nobody(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """Reminders, Busy/Free and the calendar are the organizer's own
        side too: nobody is mailed for them, notify or not -- also when a
        form sends every other field back unchanged with them."""
        world = client.portal.call(_seed, migrated_db)
        event = _create(client, world, attendees=_guests("anna@example.com"), notify=False)
        path = f"/calendar/events/{event['object_id']}"

        own_side = client.patch(path, json={
            "summary": event["summary"], "dtstart": event["dtstart"], "dtend": event["dtend"],
            "all_day": False, "location": "", "description": "",
            "reminders": [{"offset_minutes": -30}], "transparency": "transparent",
        })
        assert own_side.status_code == 200, own_side.text
        assert own_side.json()["reminders"][0]["offset_minutes"] == -30
        assert own_side.json()["transparency"] == "transparent"
        assert own_side.json()["sequence"] == 0
        moved = client.patch(path, json={"calendar_id": str(world["other_id"])})
        assert moved.status_code == 200, moved.text
        assert moved.json()["calendar_id"] == str(world["other_id"])
        assert moved.json()["mailed"] == {"invited": [], "updated": [], "cancelled": []}

        assert _mails_of(client, migrated_db, world) == []

    def test_one_occurrences_reminder_mails_nobody_and_moves_nothing(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(_seed, migrated_db)
        series = _create(
            client, world, rrule="FREQ=WEEKLY;COUNT=4", attendees=_guests("anna@example.com"),
            notify=False,
        )
        listed = client.get("/calendar/events", params={
            "month": "2026-09", "calendars": str(world["calendar_id"]),
        }).json()["events"]
        second = listed[1]

        changed = client.patch(f"/calendar/events/{series['object_id']}", json={
            "scope": "this", "recurrence_id": second["recurrence_id"],
            "reminders": [{"offset_minutes": -5}],
        })
        assert changed.status_code == 200, changed.text
        assert changed.json()["dtstart"] == second["dtstart"]
        assert _mails_of(client, migrated_db, world) == []

        relisted = client.get("/calendar/events", params={
            "month": "2026-09", "calendars": str(world["calendar_id"]),
        }).json()["events"]
        assert [e["dtstart"] for e in relisted] == [e["dtstart"] for e in listed]

    def test_a_delete_cancels_only_when_asked_and_says_who_was_told(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """One occurrence, a single event and a whole series: each answer
        names exactly the guests the cancellation went to, none with
        notify false."""
        world = client.portal.call(_seed, migrated_db)
        series = _create(
            client, world, summary="Series", rrule="FREQ=WEEKLY;COUNT=4",
            attendees=_guests("anna@example.com", "carl@example.com"), notify=False,
        )
        quiet_single = _create(
            client, world, summary="Quiet", attendees=_guests("ben@example.com"), notify=False,
        )
        loud_single = _create(
            client, world, summary="Loud", attendees=_guests("dora@example.com"), notify=False,
        )
        occurrences = [
            e for e in client.get("/calendar/events", params={
                "month": "2026-09", "calendars": str(world["calendar_id"]),
            }).json()["events"] if e["object_id"] == series["object_id"]
        ]
        nobody = {"invited": [], "updated": [], "cancelled": []}

        one = client.request("DELETE", f"/calendar/events/{series['object_id']}", json={
            "scope": "this", "recurrence_id": occurrences[1]["recurrence_id"], "notify": False,
        })
        assert one.status_code == 200, one.text
        assert one.json() == {"mailed": nobody}
        whole = client.request(
            "DELETE", f"/calendar/events/{quiet_single['object_id']}", json={"notify": False},
        )
        assert whole.status_code == 200, whole.text
        assert whole.json() == {"mailed": nobody}
        assert _mails_of(client, migrated_db, world) == []

        told_one = client.request("DELETE", f"/calendar/events/{series['object_id']}", json={
            "scope": "this", "recurrence_id": occurrences[2]["recurrence_id"],
        })
        assert told_one.status_code == 200, told_one.text
        assert sorted(told_one.json()["mailed"]["cancelled"]) == [
            "anna@example.com", "carl@example.com",
        ]
        told_single = client.delete(f"/calendar/events/{loud_single['object_id']}")
        assert told_single.status_code == 200, told_single.text
        assert told_single.json()["mailed"] == {**nobody, "cancelled": ["dora@example.com"]}
        gone = client.request("DELETE", f"/calendar/events/{series['object_id']}")
        assert gone.status_code == 200, gone.text
        assert sorted(gone.json()["mailed"]["cancelled"]) == [
            "anna@example.com", "carl@example.com",
        ]
        assert _mails_of(client, migrated_db, world) == [
            ("CANCEL", "Cancelled: Loud", ["dora@example.com"]),
            ("CANCEL", "Cancelled: Series", ["anna@example.com", "carl@example.com"]),
            ("CANCEL", "Cancelled: Series", ["anna@example.com", "carl@example.com"]),
        ]

    def test_deleting_an_event_without_guests_mails_nobody(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(_seed, migrated_db)
        alone = _create(client, world, summary="Alone")
        deleted = client.delete(f"/calendar/events/{alone['object_id']}")
        assert deleted.status_code == 200, deleted.text
        assert deleted.json() == {"mailed": {"invited": [], "updated": [], "cancelled": []}}
        assert _mails_of(client, migrated_db, world) == []


class TestTogetherOrNotAtAll:
    """Interrupted between the event and the mail about it, neither is
    stored, so the same request made again does both."""

    _SERIES = "FREQ=DAILY;COUNT=5"

    def _request(
        self, client: TestClient, world: dict[str, Any], write: str, event: dict[str, Any],
    ) -> Any:
        path = f"/calendar/events/{event['object_id']}"
        if write == "create":
            return client.post("/calendar/events", json={
                "calendar_id": str(world["calendar_id"]), "summary": "New", "uid": world["uid"],
                "dtstart": "2026-09-10T10:00:00+00:00", "dtend": "2026-09-10T11:00:00+00:00",
                "attendees": _guests("anna@example.com"),
            })
        if write == "edit":
            return client.patch(path, json={"scope": "all", "location": "Room 2"})
        if write == "delete":
            return client.request("DELETE", path, json={"scope": "all"})
        if write == "delete one":
            return client.request(
                "DELETE", path, json={"scope": "this", "recurrence_id": world["second"]},
            )
        return client.post(f"{path}/occurrences/{world['second']}/revert", json={})

    @pytest.mark.parametrize("write", ["create", "edit", "delete", "delete one", "revert"])
    def test_an_interrupted_write_leaves_neither_and_the_repeat_does_both(
        self, client: TestClient, migrated_db: DatabaseConnection, write: str,
    ) -> None:
        world = client.portal.call(_seed, migrated_db)
        event = _create(
            client, world, rrule=self._SERIES, attendees=_guests("anna@example.com"), notify=False,
        )
        found = client.get("/calendar/events", params={
            "start": "2026-09-11", "end": "2026-09-12", "calendars": str(world["calendar_id"]),
        }).json()
        world["uid"] = f"new-{uuid.uuid4()}"
        world["second"] = found["events"][0]["recurrence_id"]
        if write == "revert":
            moved = client.patch(f"/calendar/events/{event['object_id']}", json={
                "scope": "this", "recurrence_id": world["second"], "location": "Room 3",
                "notify": False,
            })
            assert moved.status_code == 200, moved.text
        before = client.portal.call(_bodies, migrated_db, world["calendar_id"])

        # A delete stores the mail first, everything else the event.
        second_half = "delete_object" if write == "delete" else "insert_outbox"
        with (
            patch(
                f"mail_verdict.api.calendar_events.{second_half}",
                side_effect=RuntimeError("stopped"),
            ),
            pytest.raises(RuntimeError, match="stopped"),
        ):
            self._request(client, world, write, event)
        assert client.portal.call(_bodies, migrated_db, world["calendar_id"]) == before
        assert _mails_of(client, migrated_db, world) == []

        again = self._request(client, world, write, event)
        assert again.status_code in (200, 201), again.text
        assert client.portal.call(_bodies, migrated_db, world["calendar_id"]) != before
        [(_, _, told)] = _mails_of(client, migrated_db, world)
        assert told == ["anna@example.com"]


class TestGuestCopy:
    async def _seed_received(self, db: DatabaseConnection) -> dict[str, Any]:
        world = await _seed(db)
        data = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            "UID:received-mail-1\r\nDTSTAMP:20260901T120000Z\r\n"
            "DTSTART:20260910T090000Z\r\nDTEND:20260910T100000Z\r\n"
            "SUMMARY:Their meeting\r\nSEQUENCE:3\r\n"
            "ORGANIZER;CN=Anna:mailto:anna@example.com\r\n"
            f"ATTENDEE;PARTSTAT=ACCEPTED:mailto:{_ME}\r\n"
            "ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:ben@example.com\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        async with db.session() as session:
            object_id = await written_here(session, world["calendar_id"], data)
            await session.commit()
        return {**world, "object_id": str(object_id)}

    def test_a_guest_changes_their_own_side_and_mails_nobody(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(self._seed_received, migrated_db)
        path = f"/calendar/events/{world['object_id']}"
        for change in (
            {"reminders": [{"offset_minutes": -10}]},
            {"transparency": "transparent"},
            {"calendar_id": str(world["other_id"])},
        ):
            answered = client.patch(path, json=change)
            assert answered.status_code == 200, answered.text
        body = answered.json()
        assert body["calendar_id"] == str(world["other_id"])
        assert body["transparency"] == "transparent"
        assert [r["offset_minutes"] for r in body["reminders"]] == [-10]
        # The organizer's version is theirs alone.
        assert body["sequence"] == 3
        assert _mails_of(client, migrated_db, world) == []

    def test_a_guest_cannot_change_the_guest_list(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(self._seed_received, migrated_db)
        before = client.portal.call(_stored, migrated_db, world["object_id"])
        refused = client.patch(f"/calendar/events/{world['object_id']}", json={
            "attendees": _guests(_ME, "ben@example.com", "carl@example.com"),
        })
        assert refused.status_code == 409, refused.text
        assert "organizer" in refused.json()["detail"]
        assert client.portal.call(_stored, migrated_db, world["object_id"]) == before
        assert _mails_of(client, migrated_db, world) == []


class TestGuestList:
    def test_added_removed_and_kept_guests_each_get_their_mail(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(_seed, migrated_db)
        event = _create(
            client, world, attendees=_guests("anna@example.com", "ben@example.com"), notify=False,
        )
        changed = client.patch(f"/calendar/events/{event['object_id']}", json={
            "attendees": [
                {"email": "Ben@Example.com"}, {"email": "carl@example.com", "cn": "Carl"},
            ],
        })
        assert changed.status_code == 200, changed.text
        body = changed.json()
        assert sorted(a["email"].lower() for a in body["attendees"]) == [
            "ben@example.com", "carl@example.com",
        ]
        assert body["mailed"] == {
            "invited": ["carl@example.com"], "updated": ["ben@example.com"],
            "cancelled": ["anna@example.com"],
        }
        assert body["sequence"] == 1
        assert _mails_of(client, migrated_db, world) == [
            ("CANCEL", "Cancelled: Planning", ["anna@example.com"]),
            ("REQUEST", "Invitation: Planning", ["carl@example.com"]),
            ("REQUEST", "Updated: Planning", ["ben@example.com"]),
        ]

    def test_a_changed_guest_list_mails_nobody_without_notify(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(_seed, migrated_db)
        event = _create(client, world, attendees=_guests("anna@example.com"), notify=False)
        changed = client.patch(f"/calendar/events/{event['object_id']}", json={
            "attendees": _guests("ben@example.com"), "notify": False,
        })
        assert changed.status_code == 200, changed.text
        assert [a["email"] for a in changed.json()["attendees"]] == ["ben@example.com"]
        assert _mails_of(client, migrated_db, world) == []

    def test_the_first_guests_make_the_calendars_identity_the_organizer(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(_seed, migrated_db)
        event = _create(client, world)
        assert event["organizer"] is None
        changed = client.patch(f"/calendar/events/{event['object_id']}", json={
            "attendees": _guests("anna@example.com"),
        })
        assert changed.status_code == 200, changed.text
        assert changed.json()["organizer"]["email"] == _ME
        assert _mails_of(client, migrated_db, world) == [
            ("REQUEST", "Invitation: Planning", ["anna@example.com"]),
        ]

    def test_removing_every_guest_cancels_for_all_of_them(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(_seed, migrated_db)
        event = _create(
            client, world, attendees=_guests("anna@example.com", "ben@example.com"), notify=False,
        )
        changed = client.patch(f"/calendar/events/{event['object_id']}", json={"attendees": []})
        assert changed.status_code == 200, changed.text
        assert changed.json()["attendees"] == []
        assert changed.json()["organizer"] is None
        assert _mails_of(client, migrated_db, world) == [
            ("CANCEL", "Cancelled: Planning", ["anna@example.com", "ben@example.com"]),
        ]

    def test_guests_without_an_identity_to_send_from_are_refused(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(_seed_without_identity, migrated_db)
        event = _create(client, world)
        refused = client.patch(f"/calendar/events/{event['object_id']}", json={
            "attendees": _guests("anna@example.com"),
        })
        assert refused.status_code == 409, refused.text
        assert client.get(f"/calendar/events/{event['object_id']}").json()["attendees"] == []

    def test_one_occurrences_guest_list_is_refused(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(_seed, migrated_db)
        series = _create(client, world, rrule="FREQ=WEEKLY;COUNT=4")
        occurrence = client.get("/calendar/events", params={
            "month": "2026-09", "calendars": str(world["calendar_id"]),
        }).json()["events"][1]
        refused = client.patch(f"/calendar/events/{series['object_id']}", json={
            "scope": "this", "recurrence_id": occurrence["recurrence_id"],
            "attendees": _guests("anna@example.com"),
        })
        assert refused.status_code == 422, refused.text
        assert _mails_of(client, migrated_db, world) == []


class TestRevert:
    def _series_and_second(
        self, client: TestClient, world: dict[str, Any], **fields: Any,
    ) -> tuple[str, dict[str, Any]]:
        series = _create(client, world, rrule="FREQ=WEEKLY;COUNT=4", **fields)
        second = client.get("/calendar/events", params={
            "month": "2026-09", "calendars": str(world["calendar_id"]),
        }).json()["events"][1]
        return series["object_id"], second

    def test_a_moved_occurrence_follows_its_series_again(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(_seed, migrated_db)
        object_id, second = self._series_and_second(client, world)
        moved = client.patch(f"/calendar/events/{object_id}", json={
            "scope": "this", "recurrence_id": second["recurrence_id"],
            "dtstart": "2026-09-18T15:00:00+00:00", "dtend": "2026-09-18T16:00:00+00:00",
        })
        assert moved.status_code == 200, moved.text
        assert moved.json()["is_exception"] is True

        reverted = client.post(
            f"/calendar/events/{object_id}/occurrences/{second['recurrence_id']}/revert",
        )
        assert reverted.status_code == 200, reverted.text
        body = reverted.json()
        assert body["is_exception"] is False
        for key in ("dtstart", "dtend", "summary", "recurrence_id", "attendees", "reminders"):
            assert body[key] == second[key], key
        relisted = client.get("/calendar/events", params={
            "month": "2026-09", "calendars": str(world["calendar_id"]),
        }).json()["events"]
        assert relisted[1]["dtstart"] == second["dtstart"]
        assert not any(e["is_exception"] for e in relisted)
        assert _mails_of(client, migrated_db, world) == []

    def test_reverting_with_guests_mails_only_when_asked(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(_seed, migrated_db)
        object_id, second = self._series_and_second(
            client, world, attendees=_guests("anna@example.com"), notify=False,
        )
        revert = f"/calendar/events/{object_id}/occurrences/{second['recurrence_id']}/revert"
        for notify in (False, True):
            moved = client.patch(f"/calendar/events/{object_id}", json={
                "scope": "this", "recurrence_id": second["recurrence_id"], "notify": False,
                "dtstart": "2026-09-18T15:00:00+00:00", "dtend": "2026-09-18T16:00:00+00:00",
            })
            assert moved.status_code == 200, moved.text
            reverted = client.post(revert, json={"notify": notify})
            assert reverted.status_code == 200, reverted.text
            assert reverted.json()["dtstart"] == second["dtstart"]
            if not notify:
                assert _mails_of(client, migrated_db, world) == []
        assert _mails_of(client, migrated_db, world) == [
            ("REQUEST", "Updated: Planning", ["anna@example.com"]),
        ]

    def test_an_occurrence_that_follows_its_series_is_left_alone(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(_seed, migrated_db)
        object_id, second = self._series_and_second(
            client, world, attendees=_guests("anna@example.com"), notify=False,
        )
        before = client.portal.call(_stored, migrated_db, object_id)
        answered = client.post(
            f"/calendar/events/{object_id}/occurrences/{second['recurrence_id']}/revert",
        )
        assert answered.status_code == 200, answered.text
        assert answered.json()["dtstart"] == second["dtstart"]
        assert client.portal.call(_stored, migrated_db, object_id) == before
        assert _mails_of(client, migrated_db, world) == []

        missing = client.post(
            f"/calendar/events/{object_id}/occurrences/20260911T100000Z/revert",
        )
        assert missing.status_code == 404, missing.text


class TestAnswerWithReminders:
    async def _seed_invitation(self, db: DatabaseConnection) -> dict[str, Any]:
        world = await _seed(db)
        data = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            f"UID:invite-{uuid.uuid4()}\r\nDTSTAMP:20260901T120000Z\r\n"
            "DTSTART:20260910T090000Z\r\nDTEND:20260910T100000Z\r\n"
            "SUMMARY:Kickoff\r\nSEQUENCE:0\r\n"
            "ORGANIZER;CN=Anna:mailto:anna@example.com\r\n"
            f"ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:{_ME}\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        async with db.session() as session:
            object_id = await written_here(session, world["calendar_id"], data)
            await session.commit()
        return {**world, "object_id": str(object_id)}

    async def _reply_attachment(self, db: DatabaseConnection, account_id: uuid.UUID) -> str:
        async with db.session() as session:
            [(_draft, _meta, data)] = await sent_files(session, account_id)
        return data.decode()

    def test_the_reminders_land_on_the_copy_and_never_in_the_reply(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(self._seed_invitation, migrated_db)
        answered = client.post(f"/calendar/events/{world['object_id']}/respond", json={
            "identity_id": str(world["identity_id"]), "partstat": "accepted",
            "reminders": [{"offset_minutes": -15}],
        })
        assert answered.status_code == 200, answered.text
        reminders = answered.json()["reminders"]
        assert [r["offset_minutes"] for r in reminders] == [-15]
        assert reminders[0]["id"].startswith("mvr-")

        listed = client.get(f"/calendar/events/{world['object_id']}").json()
        assert [r["offset_minutes"] for r in listed["reminders"]] == [-15]
        assert listed["partstat"] == "accepted"

        assert _mails_of(client, migrated_db, world) == [
            ("REPLY", "Accepted: Kickoff", ["anna@example.com"]),
        ]
        reply = client.portal.call(self._reply_attachment, migrated_db, world["account_id"])
        assert "VALARM" not in reply
        assert ical.get_method(reply) == "REPLY"

    def test_an_answer_without_reminders_leaves_them_as_they_are(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        world = client.portal.call(self._seed_invitation, migrated_db)
        path = f"/calendar/events/{world['object_id']}"
        set_first = client.patch(path, json={"reminders": [{"offset_minutes": -60}]})
        assert set_first.status_code == 200, set_first.text
        answered = client.post(f"{path}/respond", json={
            "identity_id": str(world["identity_id"]), "partstat": "tentative",
            "send_reply": False,
        })
        assert answered.status_code == 200, answered.text
        assert [r["offset_minutes"] for r in answered.json()["reminders"]] == [-60]

    def test_an_interrupted_answer_is_neither_kept_nor_sent(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """The own calendar would show it as accepted, and the organizer
        would never hear of it."""
        world = client.portal.call(self._seed_invitation, migrated_db)
        before = client.portal.call(_stored, migrated_db, world["object_id"])
        with (
            patch(
                "mail_verdict.api.calendar_events.CalendarReplyRepository.create",
                side_effect=RuntimeError("stopped"),
            ),
            pytest.raises(RuntimeError, match="stopped"),
        ):
            client.post(f"/calendar/events/{world['object_id']}/respond", json={
                "identity_id": str(world["identity_id"]), "partstat": "accepted",
            })
        assert client.portal.call(_stored, migrated_db, world["object_id"]) == before
        assert _mails_of(client, migrated_db, world) == []
