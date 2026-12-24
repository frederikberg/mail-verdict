"""Calendar event API endpoints, against a real database and a real PostIMAP."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.calendar_events import router as events_router
from mail_verdict.api.calendars import router as calendars_router
from mail_verdict.calendar import ical
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Identity
from mail_verdict.postimap.actions import create_object
from mail_verdict.settings.service import init_settings_service, reset_settings_service
from tests.helpers.auth import act_as_owner_of_everything

_TARGET = "mail_verdict.api.calendar_events.get_db_connection"
_CALENDARS_TARGET = "mail_verdict.api.calendars.get_db_connection"

# A starvation test repeats its burst, up to this many times, until its poller
# has a handful of samples: a burst that finishes quickly on a fast machine
# otherwise leaves too few to judge, which is not starvation.
_MAX_BURSTS = 20


# Shaped like what a real CalDAV server (Nextcloud, or an Outlook
# invitation) actually emits for a timezone-bound recurring series: a
# VTIMEZONE component, an RRULE narrowed by an EXDATE, an RDATE adding an
# extra occurrence, an exception overriding one occurrence, and
# properties this codebase never models (CATEGORIES, an X- property, a
# VALARM subcomponent). A round-trip proof for the PATCH endpoint itself,
# not just the ical.py functions underneath it.
_EXOTIC_RECURRING_ICS = (
    "BEGIN:VCALENDAR\r\n"
    "VERSION:2.0\r\n"
    "BEGIN:VTIMEZONE\r\n"
    "TZID:Europe/Berlin\r\n"
    "BEGIN:DAYLIGHT\r\n"
    "TZOFFSETFROM:+0100\r\n"
    "TZOFFSETTO:+0200\r\n"
    "TZNAME:CEST\r\n"
    "DTSTART:19700329T020000\r\n"
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU\r\n"
    "END:DAYLIGHT\r\n"
    "BEGIN:STANDARD\r\n"
    "TZOFFSETFROM:+0200\r\n"
    "TZOFFSETTO:+0100\r\n"
    "TZNAME:CET\r\n"
    "DTSTART:19701025T030000\r\n"
    "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU\r\n"
    "END:STANDARD\r\n"
    "END:VTIMEZONE\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:exotic-pg-1\r\n"
    "DTSTAMP:20260901T120000Z\r\n"
    "DTSTART;TZID=Europe/Berlin:20260907T090000\r\n"
    "DTEND;TZID=Europe/Berlin:20260907T100000\r\n"
    "SUMMARY:Weekly standup\r\n"
    "CATEGORIES:WORK,PLANNING\r\n"
    "SEQUENCE:0\r\n"
    "X-CUSTOM-CLIENT-ID:abc-123\r\n"
    "RRULE:FREQ=WEEKLY;COUNT=6\r\n"
    "EXDATE;TZID=Europe/Berlin:20260914T090000\r\n"
    "RDATE;TZID=Europe/Berlin:20261020T130000\r\n"
    "BEGIN:VALARM\r\n"
    "ACTION:DISPLAY\r\n"
    "DESCRIPTION:Reminder\r\n"
    "TRIGGER:-PT15M\r\n"
    "END:VALARM\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:exotic-pg-1\r\n"
    "RECURRENCE-ID;TZID=Europe/Berlin:20260921T090000\r\n"
    "DTSTAMP:20260901T120000Z\r\n"
    "DTSTART;TZID=Europe/Berlin:20260921T100000\r\n"
    "DTEND;TZID=Europe/Berlin:20260921T110000\r\n"
    "SUMMARY:Weekly standup (moved)\r\n"
    "SEQUENCE:1\r\n"
    "END:VEVENT\r\n"
    "END:VCALENDAR\r\n"
)


@pytest.fixture()
def client(migrated_db: DatabaseConnection) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(events_router)
    app.include_router(calendars_router)
    act_as_owner_of_everything(app, migrated_db)
    with TestClient(app) as c:
        # api/calendars.py resolves a calendar's default reminder against
        # the global settings.calendar category -- the same global
        # settings service singleton embeddings.py/pipeline.py already
        # depend on, so it needs initializing here too.
        c.portal.call(init_settings_service, migrated_db)
        yield c
        c.portal.call(reset_settings_service)


async def _seed_calendar(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID]:
    dav_account_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO dav_accounts (id, name, url, username, password) "
            "VALUES (:id, :name, 'https://dav.example.com/', 'user@example.com', "
            "'\\x00' || convert_to('pw', 'UTF8'))"
        ),
        {"id": dav_account_id, "name": f"dav-{dav_account_id}"},
    )
    collection_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO dav_collections (id, account_id, kind, slug, display_name) "
            "VALUES (:id, :account_id, 'calendar', 'work', 'Work')"
        ),
        {"id": collection_id, "account_id": dav_account_id},
    )
    return dav_account_id, collection_id


async def _seed_mail_account_and_identity(
    session: AsyncSession, email: str,
) -> tuple[uuid.UUID, uuid.UUID]:
    account_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO accounts (id, name, imap_host, imap_port, imap_user, imap_password) "
            "VALUES (:id, :name, 'imap.example.com', 993, 'user@example.com', "
            "'\\x00' || convert_to('pw', 'UTF8'))"
        ),
        {"id": account_id, "name": f"acct-{account_id}"},
    )
    identity_id = uuid.uuid4()
    session.add(Identity(id=identity_id, account_id=account_id, email=email))
    await session.flush()
    return account_id, identity_id


async def _seed(db: DatabaseConnection) -> uuid.UUID:
    async with db.session() as session:
        _dav_account_id, collection_id = await _seed_calendar(session)
        await session.commit()
    return collection_id


async def _seed_identity_and_link(
    db: DatabaseConnection, calendar_id: uuid.UUID, email: str = "freddy@work.example",
) -> uuid.UUID:
    async with db.session() as session:
        _account_id, identity_id = await _seed_mail_account_and_identity(session, email)
        await session.execute(
            text(
                "INSERT INTO calendar_prefs (collection_id, identity_id) "
                "VALUES (:collection_id, :identity_id)"
            ),
            {"collection_id": calendar_id, "identity_id": identity_id},
        )
        await session.commit()
    return identity_id


class TestCreateAndList:
    def test_create_and_list_a_simple_event(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Planning",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                },
            )
            assert created.status_code == 201, created.text
            body = created.json()
            assert body["summary"] == "Planning"
            assert body["pending"] is True
            assert body["calendar_id"] == str(calendar_id)

            listed = client.get(
                "/calendar/events", params={"month": "2026-09", "calendars": str(calendar_id)},
            )
        assert listed.status_code == 200
        summaries = [e["summary"] for e in listed.json()["events"]]
        assert "Planning" in summaries

    def test_list_expands_a_recurring_series(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Standup",
                    "dtstart": "2026-09-01T09:00:00+00:00",
                    "dtend": "2026-09-01T09:15:00+00:00",
                    "rrule": "FREQ=WEEKLY;COUNT=4",
                },
            )
            assert created.status_code == 201, created.text

            listed = client.get(
                "/calendar/events", params={"month": "2026-09", "calendars": str(calendar_id)},
            )
        assert listed.status_code == 200
        standups = [e for e in listed.json()["events"] if e["summary"] == "Standup"]
        assert len(standups) == 4
        assert all(e["is_recurring"] for e in standups)

    def test_an_all_day_yearly_occurrence_is_listed_once(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """A birthday on the first of the month -- the occurrence spans a
        whole day at the point where the expansion probes are still
        minutes wide, which is where one stored event turns into seven
        rendered ones."""
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Birthday",
                    "dtstart": "2026-09-01T00:00:00+00:00",
                    "dtend": "2026-09-02T00:00:00+00:00",
                    "all_day": True, "rrule": "FREQ=YEARLY",
                },
            )
            assert created.status_code == 201, created.text

            listed = client.get(
                "/calendar/events", params={"month": "2026-09", "calendars": str(calendar_id)},
            )
        assert listed.status_code == 200
        birthdays = [e for e in listed.json()["events"] if e["summary"] == "Birthday"]
        assert len(birthdays) == 1

    def test_a_plain_event_is_not_reported_as_an_exception(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Planning",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                },
            )
            listed = client.get(
                "/calendar/events", params={"month": "2026-09", "calendars": str(calendar_id)},
            )
        events = [e for e in listed.json()["events"] if e["summary"] == "Planning"]
        assert [e["is_exception"] for e in events] == [False]

    def test_get_unknown_event_is_404(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        with patch(_TARGET, return_value=migrated_db):
            resp = client.get(f"/calendar/events/{uuid.uuid4()}")
        assert resp.status_code == 404

    def test_create_with_dtend_before_dtstart_is_a_400(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """A CalDAV server accepts an inverted range without complaint,
        and every range query the API's own month view issues then
        excludes it -- the object would exist on the server forever with
        no route back to it from this application."""
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Backwards",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T09:00:00+00:00",
                },
            )
        assert created.status_code == 400, created.text
        assert "dtstart" in created.json()["detail"] or "dtend" in created.json()["detail"]


class TestListWithTimezone:
    """The list endpoint's own optional tz windows the month against local
    rather than UTC boundaries -- see _parse_month's docstring for why an
    event stored close to midnight UTC on a month's edge needs this."""

    def test_an_event_near_midnight_moves_month_with_tz_and_stays_put_without_it(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Near midnight",
                    # 22:30 UTC on the last day of August is 00:30 CEST
                    # (UTC+2) on the 1st of September -- the exact edge
                    # case a Europe/Berlin browser grouping by local month
                    # needs the September window to reach.
                    "dtstart": "2026-08-31T22:30:00+00:00",
                    "dtend": "2026-08-31T23:00:00+00:00",
                },
            )
            assert created.status_code == 201, created.text

            without_tz_september = client.get(
                "/calendar/events", params={"month": "2026-09", "calendars": str(calendar_id)},
            )
            without_tz_august = client.get(
                "/calendar/events", params={"month": "2026-08", "calendars": str(calendar_id)},
            )
            with_tz_september = client.get(
                "/calendar/events",
                params={
                    "month": "2026-09", "calendars": str(calendar_id), "tz": "Europe/Berlin",
                },
            )
        assert without_tz_september.status_code == 200, without_tz_september.text
        assert without_tz_august.status_code == 200, without_tz_august.text
        assert with_tz_september.status_code == 200, with_tz_september.text

        def _summaries(resp: httpx.Response) -> list[str]:
            return [e["summary"] for e in resp.json()["events"]]

        assert "Near midnight" not in _summaries(without_tz_september)
        assert "Near midnight" in _summaries(without_tz_august)
        assert "Near midnight" in _summaries(with_tz_september)

    def test_an_unknown_tz_is_a_400(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            listed = client.get(
                "/calendar/events",
                params={
                    "month": "2026-09", "calendars": str(calendar_id), "tz": "Not/AZone",
                },
            )
        assert listed.status_code == 400, listed.text


class TestVisibilityFiltering:
    """is_visible (the sidebar's per-view checkbox) and is_enabled (the
    manage dialog's own "offered at all" level) are independent, and only
    one of them is this endpoint's concern. is_enabled off removes the
    calendar's events from the default (no `calendars` param) list.
    is_visible is a client-side view concept -- every instance carries its
    own calendar_id (EventInstanceOut) for the browser to filter by, and
    this endpoint returns them regardless, so toggling visibility never
    invalidates or refetches anything server-side."""

    def test_is_visible_false_does_not_hide_a_calendars_events_here(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db), \
             patch(_CALENDARS_TARGET, return_value=migrated_db):
            client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Toggled off",
                    "dtstart": "2026-09-10T10:00:00+00:00", "dtend": "2026-09-10T11:00:00+00:00",
                },
            )
            before = client.get("/calendar/events", params={"month": "2026-09"})
            assert "Toggled off" in [e["summary"] for e in before.json()["events"]]

            patched = client.patch(f"/calendars/{calendar_id}", json={"is_visible": False})
            assert patched.status_code == 200, patched.text

            after = client.get("/calendar/events", params={"month": "2026-09"})
        assert "Toggled off" in [e["summary"] for e in after.json()["events"]]

    def test_is_enabled_false_hides_a_calendars_events_from_the_default_list(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db), \
             patch(_CALENDARS_TARGET, return_value=migrated_db):
            client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Disabled calendar",
                    "dtstart": "2026-09-11T10:00:00+00:00", "dtend": "2026-09-11T11:00:00+00:00",
                },
            )
            # is_visible stays true -- only is_enabled goes off, proving the
            # two levels are independent rather than one flag doing both.
            patched = client.patch(f"/calendars/{calendar_id}", json={"is_enabled": False})
            assert patched.status_code == 200, patched.text
            assert patched.json()["is_visible"] is True
            assert patched.json()["is_enabled"] is False

            after = client.get("/calendar/events", params={"month": "2026-09"})
        assert "Disabled calendar" not in [e["summary"] for e in after.json()["events"]]


class TestTaskListFiltering:
    """A to-do-only collection (what PostIMAP reports for a Nextcloud task
    list -- supported_components names VTODO and nothing else) never
    contributes to a month view, even naming it explicitly -- there is
    nothing a VEVENT-shaped expansion could ever find in one."""

    async def _seed_task_list(self, db: DatabaseConnection) -> uuid.UUID:
        async with db.session() as session:
            _dav_account_id, collection_id = await _seed_calendar(session)
            await session.execute(
                text(
                    "UPDATE dav_collections SET supported_components = '{VTODO}' "
                    "WHERE id = :id"
                ),
                {"id": collection_id},
            )
            await session.commit()
        return collection_id

    def test_a_task_lists_events_never_appear_even_requested_explicitly(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        collection_id = client.portal.call(self._seed_task_list, migrated_db)
        with patch(_TARGET, return_value=migrated_db), \
             patch(_CALENDARS_TARGET, return_value=migrated_db):
            # is_enabled/is_visible default true here since calendar_prefs
            # was seeded with an explicit row by _seed_identity_and_link in
            # other tests -- this one has no prefs row at all, so this also
            # proves the filtering is not merely a side effect of the
            # default-is_enabled-off behaviour calendars.py applies to a
            # task list with no prefs row yet.
            client.patch(f"/calendars/{collection_id}", json={"is_enabled": True})
            client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(collection_id), "summary": "Should never show",
                    "dtstart": "2026-09-12T10:00:00+00:00",
                    "dtend": "2026-09-12T11:00:00+00:00",
                },
            )
            default_list = client.get("/calendar/events", params={"month": "2026-09"})
            assert "Should never show" not in [
                e["summary"] for e in default_list.json()["events"]
            ]

            explicit = client.get(
                "/calendar/events",
                params={"month": "2026-09", "calendars": str(collection_id)},
            )
        assert "Should never show" not in [e["summary"] for e in explicit.json()["events"]]


class TestExpansionTruncation:
    """The whole month view's expansion shares one budget across every
    visible calendar -- exceeding it returns zero events from all of them,
    which is indistinguishable from an empty month unless the response
    says so."""

    def test_a_timed_out_expansion_is_reported_as_truncated(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Slow",
                    "dtstart": "2026-09-13T10:00:00+00:00",
                    "dtend": "2026-09-13T11:00:00+00:00",
                },
            )
            assert created.status_code == 201, created.text

            with patch(
                "mail_verdict.api.calendar_events._EXPANSION_TIMEOUT_SECONDS", 0.0,
            ), patch(
                "mail_verdict.calendar.ical.expand_instances",
                side_effect=lambda *a, **kw: (time.sleep(0.2), [])[1],
            ):
                resp = client.get("/calendar/events", params={"month": "2026-09"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["truncated"] is True
        assert resp.json()["events"] == []


class TestRruleField:
    """The editor reopens an event to show its own recurrence, and needs a
    way to drop it -- both go through this field, not just ical.py."""

    def test_get_reports_the_recurring_events_own_rrule(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Standup",
                    "dtstart": "2026-09-01T09:00:00+00:00",
                    "dtend": "2026-09-01T09:15:00+00:00",
                    "rrule": "FREQ=WEEKLY;COUNT=4",
                },
            )
            assert created.json()["rrule"] == "FREQ=WEEKLY;COUNT=4"

            fetched = client.get(f"/calendar/events/{created.json()['object_id']}")
        assert fetched.json()["rrule"] == "FREQ=WEEKLY;COUNT=4"

    def test_get_reports_none_for_a_non_recurring_event(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Solo focus block",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                },
            )
        assert created.json()["rrule"] is None

    def test_patch_with_an_empty_rrule_removes_the_recurrence(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Standup",
                    "dtstart": "2026-09-01T09:00:00+00:00",
                    "dtend": "2026-09-01T09:15:00+00:00",
                    "rrule": "FREQ=WEEKLY;COUNT=4",
                },
            )
            object_id = created.json()["object_id"]

            updated = client.patch(
                f"/calendar/events/{object_id}",
                json={"rrule": "", "scope": "all"},
            )
        assert updated.status_code == 200, updated.text
        assert updated.json()["rrule"] is None
        assert updated.json()["is_recurring"] is False

    def test_patch_with_no_rrule_field_leaves_it_unchanged(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Standup",
                    "dtstart": "2026-09-01T09:00:00+00:00",
                    "dtend": "2026-09-01T09:15:00+00:00",
                    "rrule": "FREQ=WEEKLY;COUNT=4",
                },
            )
            object_id = created.json()["object_id"]

            updated = client.patch(
                f"/calendar/events/{object_id}",
                json={"summary": "Renamed", "scope": "all"},
            )
        assert updated.status_code == 200, updated.text
        assert updated.json()["rrule"] == "FREQ=WEEKLY;COUNT=4"


class TestCreateWithTimezone:
    """Creating an event with tz either honours it or refuses
    it -- through the actual POST endpoint, not just ical.build_new_event
    directly."""

    def test_create_with_tz_stores_a_named_zone_dtstart(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Standup",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                    "tz": "Europe/Berlin",
                },
            )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["tz"] == "Europe/Berlin"
        # The wall-clock reading given (10:00) is kept; only the zone it
        # resolves against changed -- Europe/Berlin's own CEST offset in
        # September (+02:00), not the fixed +00:00 the request carried --
        # so the instant moved from 10:00 UTC to 08:00 UTC.
        returned_dtstart = datetime.fromisoformat(body["dtstart"])
        assert returned_dtstart.utcoffset() == timedelta(hours=2)
        assert returned_dtstart.astimezone(timezone.utc) == datetime(
            2026, 9, 10, 8, 0, tzinfo=timezone.utc,
        )

        object_id = body["object_id"]

        async def _raw_data(db: DatabaseConnection) -> str:
            async with db.session() as session:
                result = await session.execute(
                    text("SELECT data FROM dav_objects WHERE id = :id"), {"id": object_id},
                )
                return str(result.scalar_one())

        raw = client.portal.call(_raw_data, migrated_db)
        assert "DTSTART;TZID=Europe/Berlin:20260910T100000" in raw

    def test_a_zone_bound_events_own_occurrence_id_finds_it_again(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """The regression this guards: the identifier the month view hands
        out for a zone-bound occurrence carried no zone, so resolving it
        back to an instant guessed UTC and looked for the occurrence two
        hours away from where it is -- 404 for every event stored with a
        TZID, which is every event a real CalDAV server holds. The chip
        clicked in the calendar, the popover, the Delete key and the MCP
        tools all reach an occurrence by exactly this id.

        A UTC-stamped event cannot show it: its identifier is the same
        string either way.

        A recurring series, not a plain event: a non-recurring object's
        single occurrence carries no recurrence_id at all (see
        ical.py's expand_from_query -- there is no series for a
        synthetic one to be naming an occurrence *of*), so only a
        genuine series exercises id resolution here."""
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Zone bound",
                    "dtstart": "2026-09-10T10:00:00",
                    "dtend": "2026-09-10T11:00:00",
                    "tz": "Europe/Berlin",
                    "rrule": "FREQ=WEEKLY;COUNT=3",
                },
            )
            assert created.status_code == 201, created.text
            object_id = created.json()["object_id"]

            listed = client.get("/calendar/events", params={"month": "2026-09"})
            assert listed.status_code == 200, listed.text
            instance = next(
                e for e in listed.json()["events"] if e["object_id"] == object_id
            )
            recurrence_id = instance["recurrence_id"]

            fetched = client.get(
                f"/calendar/events/{object_id}",
                params={"recurrence_id": recurrence_id},
            )
        assert fetched.status_code == 200, (
            f"the month view's own recurrence_id {recurrence_id!r} did not resolve: "
            f"{fetched.text}"
        )
        assert datetime.fromisoformat(fetched.json()["dtstart"]) == datetime.fromisoformat(
            instance["dtstart"],
        )

    def test_editing_a_zone_bound_series_leaves_its_zone_alone(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """The regression this guards: PATCH wrote the instant it was
        given with whatever tzinfo that instant carried, so a named zone
        became a bare UTC stamp and the series' later occurrences moved
        with the next daylight-saving change. The rule itself, and the
        wall clocks either side of the change, are proven directly in
        TestEditKeepsTheSeriesZone in the unit layer; this only has to
        show the endpoint applies it to what a caller really sends -- the
        instants the editor reads back out of a previous response."""
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Standup",
                    "dtstart": "2026-10-20T09:00:00", "dtend": "2026-10-20T09:30:00",
                    "tz": "Europe/Berlin", "rrule": "FREQ=WEEKLY;COUNT=4",
                },
            )
            assert created.status_code == 201, created.text
            body = created.json()
            object_id = body["object_id"]

            updated = client.patch(
                f"/calendar/events/{object_id}",
                json={
                    "summary": "Renamed", "scope": "all",
                    "dtstart": body["dtstart"], "dtend": body["dtend"],
                    "rrule": "FREQ=WEEKLY;COUNT=4",
                },
            )
            assert updated.status_code == 200, updated.text

            listed = client.get("/calendar/events", params={"month": "2026-11"})
            assert listed.status_code == 200, listed.text

        november = [e for e in listed.json()["events"] if e["object_id"] == object_id]
        assert november, "the series has occurrences in November"
        for occurrence in november:
            starts = datetime.fromisoformat(occurrence["dtstart"])
            assert (starts.hour, starts.minute) == (9, 0), (
                f"a 09:00 Berlin series must still read 09:00 after the October "
                f"change, got {occurrence['dtstart']}"
            )
            # CET, not the CEST offset the series was created under -- and
            # not a naive reading, which is what an unresolvable invented
            # TZID leaves behind and which reads as the right hour.
            assert starts.utcoffset() == timedelta(hours=1)
        assert updated.json()["tz"] == "Europe/Berlin"

    def test_create_with_an_unknown_tz_is_refused(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            resp = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Standup",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                    "tz": "Not/AZone",
                },
            )
        assert resp.status_code == 400, resp.text

    def test_create_with_tz_and_all_day_is_refused(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            resp = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Holiday",
                    "dtstart": "2026-09-10T00:00:00+00:00",
                    "dtend": "2026-09-11T00:00:00+00:00",
                    "all_day": True,
                    "tz": "Europe/Berlin",
                },
            )
        assert resp.status_code == 400, resp.text


class TestMalformedObjectResilience:
    """A re-verification found the RRULE occurrence guard's own bug: two
    RRULE lines on one VEVENT raised AttributeError, uncaught by
    list_events' `except ValueError`, so the whole month view 500'd for
    every visible calendar rather than just excluding the one object."""

    def test_an_unparseable_object_does_not_500_the_month_view(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)

        async def _seed_two_rrule_object(db: DatabaseConnection) -> uuid.UUID:
            async with db.session() as session:
                dav_account_id = (
                    await session.execute(
                        text("SELECT account_id FROM dav_collections WHERE id = :id"),
                        {"id": calendar_id},
                    )
                ).scalar_one()
                object_id = uuid.uuid4()
                await session.execute(
                    text(
                        "INSERT INTO dav_objects (id, account_id, collection_id, kind, data) "
                        "VALUES (:id, :account_id, :collection_id, 'calendar', "
                        "'BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:two-rrules\r\n"
                        "DTSTART:20260901T090000Z\r\nDTEND:20260901T100000Z\r\n"
                        "SUMMARY:Double-ruled\r\nSEQUENCE:0\r\n"
                        "RRULE:FREQ=DAILY\r\nRRULE:FREQ=WEEKLY\r\n"
                        "END:VEVENT\r\nEND:VCALENDAR')"
                    ),
                    {
                        "id": object_id, "account_id": dav_account_id,
                        "collection_id": calendar_id,
                    },
                )
                await session.commit()
            return object_id

        client.portal.call(_seed_two_rrule_object, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Ordinary",
                    "dtstart": "2026-09-15T10:00:00+00:00",
                    "dtend": "2026-09-15T11:00:00+00:00",
                },
            )
            assert created.status_code == 201, created.text

            listed = client.get(
                "/calendar/events", params={"month": "2026-09", "calendars": str(calendar_id)},
            )
        # The point is only that the request survives an object the
        # occurrence bound has to interpret two RRULE lines for --
        # whatever recurring-ical-events itself makes of that is between
        # it and RFC 5545, not something this test judges.
        assert listed.status_code == 200, listed.text
        summaries = [e["summary"] for e in listed.json()["events"]]
        assert "Ordinary" in summaries


class TestWriteErrors:
    """A reverted write -- the server's copy already overwrote
    the user's edit -- has to say so, not read as "nothing happened"."""

    def test_reverted_write_is_surfaced_with_its_own_wording(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        async def _seed(db: DatabaseConnection) -> uuid.UUID:
            async with db.session() as session:
                dav_account_id, collection_id = await _seed_calendar(session)
                object_id = uuid.uuid4()
                await session.execute(
                    text(
                        "INSERT INTO dav_objects (id, account_id, collection_id, kind, data) "
                        "VALUES (:id, :account_id, :collection_id, 'calendar', "
                        "'BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:reverted-1\r\n"
                        "DTSTART:20260910T090000Z\r\nDTEND:20260910T100000Z\r\nSUMMARY:Kickoff\r\n"
                        "END:VEVENT\r\nEND:VCALENDAR')"
                    ),
                    {"id": object_id, "account_id": dav_account_id, "collection_id": collection_id},
                )
                await session.execute(
                    text(
                        "INSERT INTO dav_notifications "
                        "(account_id, action, object_id, error, reverted_at) "
                        "VALUES (:account_id, 'put', :object_id, 'stale etag', now())"
                    ),
                    {"account_id": dav_account_id, "object_id": object_id},
                )
                await session.commit()
            return object_id

        object_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            resp = client.get(f"/calendar/events/{object_id}")
        assert resp.status_code == 200, resp.text
        assert resp.json()["sync_error"] is not None
        assert "replaced" in resp.json()["sync_error"].lower()

    def test_unresolved_write_keeps_the_servers_own_error(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        async def _seed(db: DatabaseConnection) -> uuid.UUID:
            async with db.session() as session:
                dav_account_id, collection_id = await _seed_calendar(session)
                object_id = uuid.uuid4()
                await session.execute(
                    text(
                        "INSERT INTO dav_objects (id, account_id, collection_id, kind, data) "
                        "VALUES (:id, :account_id, :collection_id, 'calendar', "
                        "'BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:unresolved-1\r\n"
                        "DTSTART:20260910T090000Z\r\nDTEND:20260910T100000Z\r\nSUMMARY:Kickoff\r\n"
                        "END:VEVENT\r\nEND:VCALENDAR')"
                    ),
                    {"id": object_id, "account_id": dav_account_id, "collection_id": collection_id},
                )
                await session.execute(
                    text(
                        "INSERT INTO dav_notifications "
                        "(account_id, action, object_id, error) "
                        "VALUES (:account_id, 'put', :object_id, 'connection refused')"
                    ),
                    {"account_id": dav_account_id, "object_id": object_id},
                )
                await session.commit()
            return object_id

        object_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            resp = client.get(f"/calendar/events/{object_id}")
        assert resp.status_code == 200, resp.text
        assert resp.json()["sync_error"] == "connection refused"


class TestCreateWithAttendees:
    def test_create_with_attendees_requires_a_linked_identity(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            resp = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Kickoff",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                    "attendees": [{"email": "anna@example.com"}],
                },
            )
        assert resp.status_code == 409

    def test_create_with_attendees_sends_a_request_and_records_organizer(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        identity_id = client.portal.call(_seed_identity_and_link, migrated_db, calendar_id)

        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Kickoff",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                    "attendees": [{"email": "anna@example.com", "cn": "Anna"}],
                },
            )
        assert created.status_code == 201, created.text
        assert created.json()["organizer"]["email"] == "freddy@work.example"
        assert len(created.json()["attendees"]) == 1

        async def _check_outbox(db: DatabaseConnection) -> int:
            async with db.session() as session:
                result = await session.execute(
                    text(
                        "SELECT count(*) FROM outbox WHERE from_addr = 'freddy@work.example' "
                        "AND 'anna@example.com' = ANY(SELECT jsonb_array_elements_text(to_addrs))"
                    ),
                )
                return result.scalar_one()

        count = client.portal.call(_check_outbox, migrated_db)
        assert count == 1
        assert identity_id  # identity used above


class TestUpdateAndDelete:
    def test_update_scope_all_renames_and_bumps_sequence(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Original",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                },
            )
            object_id = created.json()["object_id"]

            updated = client.patch(
                f"/calendar/events/{object_id}",
                json={"summary": "Renamed", "scope": "all"},
            )
        assert updated.status_code == 200, updated.text
        assert updated.json()["summary"] == "Renamed"
        assert updated.json()["sequence"] == 1

    def test_update_as_attendee_does_not_bump_sequence(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """SEQUENCE is the organizer's own version counter --
        editing an event this calendar was only invited to, not created,
        must not advance it, or the real organizer's next genuine update
        loses to it as stale."""
        calendar_id = client.portal.call(_seed, migrated_db)
        client.portal.call(_seed_identity_and_link, migrated_db, calendar_id)

        async def _seed_received_invitation(db: DatabaseConnection) -> uuid.UUID:
            async with db.session() as session:
                dav_account_id = (
                    await session.execute(
                        text("SELECT account_id FROM dav_collections WHERE id = :id"),
                        {"id": calendar_id},
                    )
                ).scalar_one()
                object_id = uuid.uuid4()
                await session.execute(
                    text(
                        "INSERT INTO dav_objects (id, account_id, collection_id, kind, data) "
                        "VALUES (:id, :account_id, :collection_id, 'calendar', "
                        "'BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:received-1\r\n"
                        "DTSTART:20260910T090000Z\r\nDTEND:20260910T100000Z\r\nSUMMARY:Kickoff\r\n"
                        "SEQUENCE:0\r\nORGANIZER:mailto:anna@example.com\r\n"
                        "ATTENDEE:mailto:freddy@work.example\r\nEND:VEVENT\r\nEND:VCALENDAR')"
                    ),
                    {
                        "id": object_id, "account_id": dav_account_id,
                        "collection_id": calendar_id,
                    },
                )
                await session.commit()
            return object_id

        object_id = client.portal.call(_seed_received_invitation, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            updated = client.patch(
                f"/calendar/events/{object_id}",
                json={"summary": "My own note on this", "scope": "all"},
            )
        assert updated.status_code == 200, updated.text
        assert updated.json()["summary"] == "My own note on this"
        assert updated.json()["sequence"] == 0

    def test_update_with_attendees_sends_a_request(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """Create notifies, delete notifies -- an edit that
        moves the time has to as well, or an attendee's calendar is
        simply wrong with nothing telling them."""
        calendar_id = client.portal.call(_seed, migrated_db)
        client.portal.call(_seed_identity_and_link, migrated_db, calendar_id)

        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Kickoff",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                    "attendees": [{"email": "anna@example.com", "cn": "Anna"}],
                },
            )
            object_id = created.json()["object_id"]

            updated = client.patch(
                f"/calendar/events/{object_id}",
                json={"dtstart": "2026-09-10T12:00:00+00:00",
                      "dtend": "2026-09-10T13:00:00+00:00", "scope": "all"},
            )
        assert updated.status_code == 200, updated.text

        async def _count_update_requests(db: DatabaseConnection) -> int:
            async with db.session() as session:
                result = await session.execute(
                    text(
                        "SELECT count(*) FROM outbox WHERE from_addr = 'freddy@work.example' "
                        "AND subject LIKE 'Updated:%' "
                        "AND 'anna@example.com' = ANY(SELECT jsonb_array_elements_text(to_addrs))"
                    ),
                )
                return result.scalar_one()

        assert client.portal.call(_count_update_requests, migrated_db) == 1

    def test_update_without_attendees_sends_nothing(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Solo focus block",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                },
            )
            object_id = created.json()["object_id"]

            updated = client.patch(
                f"/calendar/events/{object_id}",
                json={"summary": "Renamed", "scope": "all"},
            )
        assert updated.status_code == 200, updated.text

        async def _outbox_count(db: DatabaseConnection) -> int:
            async with db.session() as session:
                result = await session.execute(
                    text("SELECT count(*) FROM outbox WHERE subject = 'Updated: Renamed'"),
                )
                return result.scalar_one()

        assert client.portal.call(_outbox_count, migrated_db) == 0

    def test_update_scope_this_edits_one_occurrence_only(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Standup",
                    "dtstart": "2026-09-01T09:00:00+00:00",
                    "dtend": "2026-09-01T09:15:00+00:00",
                    "rrule": "FREQ=WEEKLY;COUNT=4",
                },
            )
            object_id = created.json()["object_id"]

            listed = client.get(
                "/calendar/events", params={"month": "2026-09", "calendars": str(calendar_id)},
            )
            second = listed.json()["events"][1]

            updated = client.patch(
                f"/calendar/events/{object_id}",
                json={
                    "summary": "Standup (special)", "scope": "this",
                    "recurrence_id": second["recurrence_id"],
                },
            )
            assert updated.status_code == 200, updated.text
            assert updated.json()["summary"] == "Standup (special)"

            relisted = client.get(
                "/calendar/events", params={"month": "2026-09", "calendars": str(calendar_id)},
            )
        summaries = [e["summary"] for e in relisted.json()["events"]]
        assert summaries.count("Standup") == 3
        assert summaries.count("Standup (special)") == 1

    def test_update_scope_following_is_rejected(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Standup",
                    "dtstart": "2026-09-01T09:00:00+00:00",
                    "dtend": "2026-09-01T09:15:00+00:00",
                    "rrule": "FREQ=WEEKLY;COUNT=4",
                },
            )
            object_id = created.json()["object_id"]
            resp = client.patch(
                f"/calendar/events/{object_id}", json={"summary": "x", "scope": "following"},
            )
        assert resp.status_code == 422

    def test_update_naming_tz_is_refused_not_silently_dropped(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Standup",
                    "dtstart": "2026-09-01T09:00:00+00:00",
                    "dtend": "2026-09-01T09:15:00+00:00",
                },
            )
            object_id = created.json()["object_id"]
            resp = client.patch(
                f"/calendar/events/{object_id}", json={"tz": "Europe/Berlin"},
            )
        assert resp.status_code == 422, resp.text

    def test_delete_removes_the_event(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Delete me",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                },
            )
            object_id = created.json()["object_id"]

            deleted = client.delete(f"/calendar/events/{object_id}")
            assert deleted.status_code == 200

            gone = client.get(f"/calendar/events/{object_id}")
        assert gone.status_code == 404

    def test_delete_scope_this_cancels_rather_than_removes(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Standup",
                    "dtstart": "2026-09-01T09:00:00+00:00",
                    "dtend": "2026-09-01T09:15:00+00:00",
                    "rrule": "FREQ=WEEKLY;COUNT=4",
                },
            )
            object_id = created.json()["object_id"]
            listed = client.get(
                "/calendar/events", params={"month": "2026-09", "calendars": str(calendar_id)},
            )
            second = listed.json()["events"][1]

            # TestClient.delete() has no json= parameter (httpx/starlette
            # keep DELETE bodies out of the convenience methods) -- send it
            # through the generic request() instead.
            deleted = client.request(
                "DELETE", f"/calendar/events/{object_id}",
                json={"scope": "this", "recurrence_id": second["recurrence_id"]},
            )
            assert deleted.status_code == 200

            relisted = client.get(
                "/calendar/events", params={"month": "2026-09", "calendars": str(calendar_id)},
            )
        statuses = {e["recurrence_id"]: e["status"] for e in relisted.json()["events"]}
        assert statuses[second["recurrence_id"]] == "cancelled"
        # The object still exists (soft-cancelled, not deleted).
        still_there = client.get(
            f"/calendar/events/{object_id}", params={}, follow_redirects=True,
        )
        assert still_there.status_code == 200

    def test_update_scope_all_with_dtend_before_dtstart_is_a_400(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """A CalDAV server accepts an inverted range without complaint,
        and every range query the API's own month view issues then
        excludes it -- the object would exist on the server forever with
        no route back to it from this application."""
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Kickoff",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                },
            )
            object_id = created.json()["object_id"]

            # Only dtstart moves in this request -- dtend (11:00) is left
            # untouched, so the inversion only exists once the two are
            # compared against each other, not against anything in the
            # request body alone.
            updated = client.patch(
                f"/calendar/events/{object_id}",
                json={"dtstart": "2026-09-10T12:00:00+00:00", "scope": "all"},
            )
        assert updated.status_code == 400, updated.text
        assert "dtstart" in updated.json()["detail"] or "dtend" in updated.json()["detail"]

    def test_update_scope_this_with_dtend_before_dtstart_is_a_400(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """The scope=this branch calls a different ical.py function
        (edit_occurrence rather than replace_master_fields) than
        scope=all, and had no try/except around it at all -- an inverted
        range there raised ValueError straight through as an unhandled
        500 rather than the 400 the create path and scope=all both
        already gave."""
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Standup",
                    "dtstart": "2026-09-01T09:00:00+00:00",
                    "dtend": "2026-09-01T09:15:00+00:00",
                    "rrule": "FREQ=WEEKLY;COUNT=4",
                },
            )
            object_id = created.json()["object_id"]
            listed = client.get(
                "/calendar/events", params={"month": "2026-09", "calendars": str(calendar_id)},
            )
            second = listed.json()["events"][1]

            updated = client.patch(
                f"/calendar/events/{object_id}",
                json={
                    "dtend": "2026-09-01T08:00:00+00:00", "scope": "this",
                    "recurrence_id": second["recurrence_id"],
                },
            )
        assert updated.status_code == 400, updated.text


class TestRemindersAndTransparency:
    """The full API path -- schemas.py, calendar_events.py, ical.py --
    rather than ical.py alone (test_calendar_ical.py already proves the
    round trip at that layer)."""

    def test_create_with_reminders_and_transparency_round_trips(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Planning",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                    "reminders": [
                        {"offset_minutes": -15}, {"offset_minutes": -1440},
                    ],
                    "transparency": "transparent",
                },
            )
            assert created.status_code == 201, created.text
            body = created.json()
            assert [(r["offset_minutes"], r["at"]) for r in body["reminders"]] == [
                (-15, None), (-1440, None),
            ]
            assert body["transparency"] == "transparent"

            fetched = client.get(f"/calendar/events/{body['object_id']}")
        assert fetched.json()["reminders"] == body["reminders"]
        assert fetched.json()["transparency"] == "transparent"

    def test_create_with_neither_field_defaults_to_none_and_opaque(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Plain",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                },
            )
        assert created.json()["reminders"] == []
        assert created.json()["transparency"] == "opaque"

    def test_update_replaces_the_whole_reminder_list(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Planning",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                    "reminders": [{"offset_minutes": -15}],
                },
            )
            object_id = created.json()["object_id"]

            updated = client.patch(
                f"/calendar/events/{object_id}",
                json={"scope": "all", "reminders": [], "transparency": "transparent"},
            )
        assert updated.status_code == 200, updated.text
        assert updated.json()["reminders"] == []
        assert updated.json()["transparency"] == "transparent"

    def test_update_with_reminders_omitted_leaves_them_unchanged(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """None on the wire means "unchanged", not "clear them" -- the
        same rule every other optional field on an update already
        follows."""
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Planning",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                    "reminders": [{"offset_minutes": -30}],
                },
            )
            object_id = created.json()["object_id"]

            updated = client.patch(
                f"/calendar/events/{object_id}", json={"scope": "all", "summary": "Renamed"},
            )
        assert updated.status_code == 200, updated.text
        assert [r["offset_minutes"] for r in updated.json()["reminders"]] == [-30]

    def test_reminder_needs_exactly_one_of_offset_or_at(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Bad reminder",
                    "dtstart": "2026-09-10T10:00:00+00:00",
                    "dtend": "2026-09-10T11:00:00+00:00",
                    "reminders": [{}],
                },
            )
        assert created.status_code == 422, created.text


class TestRespond:
    async def _seed_invitation(
        self, db: DatabaseConnection,
    ) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
        """A calendar holding an event this identity is invited to, as an
        attendee -- the shape intake would have produced."""
        async with db.session() as session:
            dav_account_id, collection_id = await _seed_calendar(session)
            _account_id, identity_id = await _seed_mail_account_and_identity(
                session, "freddy@work.example",
            )
            object_id = uuid.uuid4()
            data = (
                "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
                "UID:invite-1\r\nDTSTAMP:20260901T120000Z\r\n"
                "DTSTART:20260910T090000Z\r\nDTEND:20260910T100000Z\r\n"
                "SUMMARY:Kickoff\r\nSEQUENCE:0\r\n"
                "ORGANIZER;CN=Anna:mailto:anna@example.com\r\n"
                "ATTENDEE;CN=Freddy;PARTSTAT=NEEDS-ACTION;ROLE=REQ-PARTICIPANT:"
                "mailto:freddy@work.example\r\n"
                "END:VEVENT\r\nEND:VCALENDAR\r\n"
            )
            await session.execute(
                text(
                    "INSERT INTO dav_objects (id, account_id, collection_id, kind, data) "
                    "VALUES (:id, :account_id, :collection_id, 'calendar', :data)"
                ),
                {
                    "id": object_id, "account_id": dav_account_id,
                    "collection_id": collection_id, "data": data,
                },
            )
            await session.commit()
        return collection_id, object_id, identity_id

    def test_respond_accepted_updates_partstat_and_sends_reply(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        _calendar_id, object_id, identity_id = client.portal.call(
            self._seed_invitation, migrated_db,
        )
        with patch(_TARGET, return_value=migrated_db):
            resp = client.post(
                f"/calendar/events/{object_id}/respond",
                json={"identity_id": str(identity_id), "partstat": "accepted"},
            )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["partstat"] == "accepted"
        assert body["own_reply"] is not None
        assert body["own_reply"]["partstat"] == "accepted"

        async def _outbox_row(db: DatabaseConnection) -> tuple[str, list[str]]:
            async with db.session() as session:
                result = await session.execute(
                    text("SELECT from_addr, to_addrs FROM outbox WHERE id = :id"),
                    {"id": uuid.UUID(body["own_reply"]["outbox_id"])},
                )
                row = result.one()
                return row.from_addr, row.to_addrs

        from_addr, to_addrs = client.portal.call(_outbox_row, migrated_db)
        assert from_addr == "freddy@work.example"
        assert to_addrs == ["anna@example.com"]

    def test_the_note_reaches_the_reply_text(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        _calendar_id, object_id, identity_id = client.portal.call(
            self._seed_invitation, migrated_db,
        )
        with patch(_TARGET, return_value=migrated_db):
            resp = client.post(
                f"/calendar/events/{object_id}/respond",
                json={
                    "identity_id": str(identity_id), "partstat": "tentative",
                    "comment": "Might be ten minutes late",
                },
            )
        assert resp.status_code == 200, resp.text

        async def _body(db: DatabaseConnection) -> str:
            async with db.session() as session:
                return (await session.execute(
                    text("SELECT body_text FROM outbox WHERE id = :id"),
                    {"id": uuid.UUID(resp.json()["own_reply"]["outbox_id"])},
                )).scalar_one()

        assert "Might be ten minutes late" in client.portal.call(_body, migrated_db)

    def test_respond_without_a_reply_records_the_answer_and_mails_nobody(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        _calendar_id, object_id, identity_id = client.portal.call(
            self._seed_invitation, migrated_db,
        )
        with patch(_TARGET, return_value=migrated_db):
            resp = client.post(
                f"/calendar/events/{object_id}/respond",
                json={"identity_id": str(identity_id), "partstat": "declined", "send_reply": False},
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["partstat"] == "declined"
        assert resp.json()["own_reply"] is None

    def test_respond_from_a_non_attendee_is_refused(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        _calendar_id, object_id, _identity_id = client.portal.call(
            self._seed_invitation, migrated_db,
        )
        async def _seed_other(db: DatabaseConnection) -> uuid.UUID:
            async with db.session() as session:
                _account_id, other_identity_id = await _seed_mail_account_and_identity(
                    session, "notinvited@example.com",
                )
                await session.commit()
            return other_identity_id

        other_identity_id = client.portal.call(_seed_other, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            resp = client.post(
                f"/calendar/events/{object_id}/respond",
                json={"identity_id": str(other_identity_id), "partstat": "accepted"},
            )
        assert resp.status_code == 409

    def test_a_purged_outbox_row_reports_unknown_not_pending(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """An outbox row that has aged out of retention is a different
        fact from one genuinely still in flight, and has to read as one:
        "pending" is a claim that stops being true once the send lands,
        and a row that no longer exists can never revisit it."""
        _calendar_id, object_id, identity_id = client.portal.call(
            self._seed_invitation, migrated_db,
        )
        with patch(_TARGET, return_value=migrated_db):
            responded = client.post(
                f"/calendar/events/{object_id}/respond",
                json={"identity_id": str(identity_id), "partstat": "accepted"},
            )
        assert responded.status_code == 200, responded.text
        # Still in flight: the row exists, and its own live status shows.
        assert responded.json()["own_reply"]["outbox_status"] == "pending"
        outbox_id = uuid.UUID(responded.json()["own_reply"]["outbox_id"])

        async def _purge_outbox_row_and_link_identity(db: DatabaseConnection) -> None:
            # GET's own own_reply resolution reads the identity from
            # calendar_prefs (unlike respond_to_event's response, which
            # already knows it from the request) -- the link this test
            # needs to see own_reply at all on a plain GET, not just the
            # respond call's own echo of what it was just given.
            async with db.session() as session:
                await session.execute(
                    text(
                        "INSERT INTO calendar_prefs (collection_id, identity_id) "
                        "VALUES (:collection_id, :identity_id)"
                    ),
                    {"collection_id": _calendar_id, "identity_id": identity_id},
                )
                await session.execute(
                    text("DELETE FROM outbox WHERE id = :id"), {"id": outbox_id},
                )
                await session.commit()

        client.portal.call(_purge_outbox_row_and_link_identity, migrated_db)

        with patch(_TARGET, return_value=migrated_db):
            refetched = client.get(f"/calendar/events/{object_id}")
        assert refetched.status_code == 200, refetched.text
        own_reply = refetched.json()["own_reply"]
        assert own_reply is not None
        assert own_reply["outbox_status"] == "unknown"
        assert own_reply["outbox_status"] != "pending"
        assert own_reply["partstat"] == "accepted"


class TestListOwnRepliesForSeveralInstances:
    """list_events resolves own_reply for a whole month in two batched
    queries rather than resolve_own_reply's two-query round trip per
    invited instance -- the values still have to land on the right
    instance rather than on whichever one happened to run last."""

    async def _seed_invited_object(
        self, session: AsyncSession, *,
        dav_account_id: uuid.UUID, collection_id: uuid.UUID,
        uid: str, dtstart: str, attendee_email: str, rrule: str | None = None,
    ) -> uuid.UUID:
        object_id = uuid.uuid4()
        rrule_line = f"RRULE:{rrule}\r\n" if rrule else ""
        data = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            f"UID:{uid}\r\nDTSTAMP:20260901T120000Z\r\n"
            f"DTSTART:{dtstart}\r\nDTEND:{dtstart}\r\n"
            f"SUMMARY:{uid}\r\nSEQUENCE:0\r\n{rrule_line}"
            "ORGANIZER;CN=Anna:mailto:anna@example.com\r\n"
            f"ATTENDEE;CN=Invitee;PARTSTAT=NEEDS-ACTION;ROLE=REQ-PARTICIPANT:"
            f"mailto:{attendee_email}\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        await session.execute(
            text(
                "INSERT INTO dav_objects (id, account_id, collection_id, kind, data) "
                "VALUES (:id, :account_id, :collection_id, 'calendar', :data)"
            ),
            {
                "id": object_id, "account_id": dav_account_id,
                "collection_id": collection_id, "data": data,
            },
        )
        return object_id

    async def _seed_scenario(
        self, db: DatabaseConnection,
    ) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
        async with db.session() as session:
            dav_account_id, collection_id = await _seed_calendar(session)
            _account_id, identity_id = await _seed_mail_account_and_identity(
                session, "freddy@work.example",
            )
            await session.execute(
                text(
                    "INSERT INTO calendar_prefs (collection_id, identity_id) "
                    "VALUES (:collection_id, :identity_id)"
                ),
                {"collection_id": collection_id, "identity_id": identity_id},
            )
            accepted_id = await self._seed_invited_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id,
                uid="own-reply-a", dtstart="20260905T090000Z",
                attendee_email="freddy@work.example",
            )
            declined_id = await self._seed_invited_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id,
                uid="own-reply-b", dtstart="20260912T090000Z",
                attendee_email="freddy@work.example",
            )
            unanswered_id = await self._seed_invited_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id,
                uid="own-reply-c", dtstart="20260919T090000Z",
                attendee_email="freddy@work.example",
            )
            recurring_id = await self._seed_invited_object(
                session, dav_account_id=dav_account_id, collection_id=collection_id,
                uid="own-reply-recurring", dtstart="20260903T090000Z",
                attendee_email="freddy@work.example", rrule="FREQ=WEEKLY;COUNT=2",
            )
            await session.commit()
        return collection_id, identity_id, accepted_id, declined_id, unanswered_id, recurring_id

    def test_each_instances_own_reply_lands_on_the_right_instance(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """A plain invitation is answered at master scope, recurrence_id
        omitted, the way the single-event view already reads and writes
        it -- own_reply resolution in the batched month listing has to
        agree with that, not with the synthetic occurrence id
        recurring-ical-events stamps on a plain object's own expansion
        (see ical.py's expand_from_query). The recurring series is
        answered at one specific occurrence instead, and only that
        occurrence's own_reply may resolve -- proving the batch keys on
        (object_id, recurrence_id) together, not on the object alone."""
        (
            collection_id, identity_id, accepted_id, declined_id, unanswered_id, recurring_id,
        ) = client.portal.call(self._seed_scenario, migrated_db)
        list_params = {"month": "2026-09", "calendars": str(collection_id)}

        with patch(_TARGET, return_value=migrated_db):
            before = client.get("/calendar/events", params=list_params)
        assert before.status_code == 200, before.text
        recurring_occurrences = sorted(
            e["recurrence_id"] for e in before.json()["events"]
            if e["object_id"] == str(recurring_id)
        )
        assert len(recurring_occurrences) == 2
        answered_occurrence, unanswered_occurrence = recurring_occurrences

        with patch(_TARGET, return_value=migrated_db):
            resp_a = client.post(
                f"/calendar/events/{accepted_id}/respond",
                json={"identity_id": str(identity_id), "partstat": "accepted"},
            )
            resp_b = client.post(
                f"/calendar/events/{declined_id}/respond",
                json={"identity_id": str(identity_id), "partstat": "declined"},
            )
            resp_c = client.post(
                f"/calendar/events/{recurring_id}/respond",
                json={
                    "identity_id": str(identity_id), "partstat": "accepted",
                    "recurrence_id": answered_occurrence,
                },
            )
        assert resp_a.status_code == 200, resp_a.text
        assert resp_b.status_code == 200, resp_b.text
        assert resp_c.status_code == 200, resp_c.text

        with patch(_TARGET, return_value=migrated_db):
            listed = client.get("/calendar/events", params=list_params)
        assert listed.status_code == 200, listed.text
        by_object = {e["object_id"]: e for e in listed.json()["events"]}
        by_recurring_occurrence = {
            e["recurrence_id"]: e for e in listed.json()["events"]
            if e["object_id"] == str(recurring_id)
        }

        assert by_object[str(accepted_id)]["own_reply"]["partstat"] == "accepted"
        assert by_object[str(declined_id)]["own_reply"]["partstat"] == "declined"
        assert by_object[str(unanswered_id)]["own_reply"] is None
        assert by_recurring_occurrence[answered_occurrence]["own_reply"]["partstat"] == "accepted"
        assert by_recurring_occurrence[unanswered_occurrence]["own_reply"] is None


class TestRecurrenceRoundTrip:
    """An object shaped like something a real CalDAV server
    produced must survive an edit through the PATCH endpoint an agent or
    the UI actually calls, not just the pure ical.py functions
    underneath it."""

    async def _seed_exotic_event(self, db: DatabaseConnection) -> tuple[uuid.UUID, uuid.UUID]:
        async with db.session() as session:
            dav_account_id, collection_id = await _seed_calendar(session)
            object_id = uuid.uuid4()
            await session.execute(
                text(
                    "INSERT INTO dav_objects (id, account_id, collection_id, kind, data) "
                    "VALUES (:id, :account_id, :collection_id, 'calendar', :data)"
                ),
                {
                    "id": object_id, "account_id": dav_account_id,
                    "collection_id": collection_id, "data": _EXOTIC_RECURRING_ICS,
                },
            )
            await session.commit()
        return collection_id, object_id

    async def _raw_data(self, db: DatabaseConnection, object_id: uuid.UUID) -> str:
        async with db.session() as session:
            result = await session.execute(
                text("SELECT data FROM dav_objects WHERE id = :id"), {"id": object_id},
            )
            return str(result.scalar_one())

    def test_editing_the_summary_through_the_api_preserves_everything_else(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        _calendar_id, object_id = client.portal.call(self._seed_exotic_event, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            resp = client.patch(
                f"/calendar/events/{object_id}",
                json={"summary": "Renamed via API", "scope": "all"},
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["summary"] == "Renamed via API"

        raw = client.portal.call(self._raw_data, migrated_db, object_id)
        assert "BEGIN:VTIMEZONE" in raw
        assert "TZID:Europe/Berlin" in raw
        assert "EXDATE" in raw
        assert "RDATE" in raw
        assert "X-CUSTOM-CLIENT-ID:abc-123" in raw
        assert "CATEGORIES:WORK,PLANNING" in raw
        assert "BEGIN:VALARM" in raw
        assert "Weekly standup (moved)" in raw  # the exception, untouched

        master, exceptions = ical.parse_master_and_exceptions(raw)
        assert master.summary == "Renamed via API"
        assert len(exceptions) == 1

        # Excluding the EXDATE date and honouring the moved exception and
        # the RDATE addition still holds after an edit through the API.
        instances = ical.expand_instances(
            raw,
            datetime(2026, 9, 1, tzinfo=timezone.utc),
            datetime(2026, 11, 1, tzinfo=timezone.utc),
        )
        # 6 RRULE occurrences, one excluded by EXDATE, plus RDATE's addition.
        assert len(instances) == 6
        assert not any(i.dtstart.day == 14 and i.dtstart.month == 9 for i in instances)

    def test_editing_one_occurrence_leaves_the_master_and_its_recurrence_data_alone(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        _calendar_id, object_id = client.portal.call(self._seed_exotic_event, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            resp = client.patch(
                f"/calendar/events/{object_id}",
                json={
                    "summary": "Moved once more", "scope": "this",
                    "recurrence_id": "20260921T070000Z",
                },
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["summary"] == "Moved once more"

        raw = client.portal.call(self._raw_data, migrated_db, object_id)
        master, exceptions = ical.parse_master_and_exceptions(raw)
        assert master.summary == "Weekly standup"
        assert "BEGIN:VTIMEZONE" in raw
        assert "EXDATE" in raw
        assert "RDATE" in raw
        assert len(exceptions) == 1
        assert exceptions[0].summary == "Moved once more"


class TestCreateWithComplexRrule:
    """Creating complex recurrence through the API
    -- an interval and an end -- has to actually work, not just survive
    what already exists."""

    def test_create_with_interval_and_until(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = client.portal.call(_seed, migrated_db)
        with patch(_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Fortnightly review",
                    "dtstart": "2026-09-07T10:00:00+00:00",
                    "dtend": "2026-09-07T11:00:00+00:00",
                    "rrule": "FREQ=WEEKLY;INTERVAL=2;UNTIL=20261102T100000Z",
                },
            )
            assert created.status_code == 201, created.text

            listed = client.get(
                "/calendar/events", params={"month": "2026-10", "calendars": str(calendar_id)},
            )
        assert listed.status_code == 200
        starts = sorted(
            datetime.fromisoformat(e["dtstart"])
            for e in listed.json()["events"] if e["summary"] == "Fortnightly review"
        )
        # Every 2 weeks from 2026-09-07T10:00Z: 09-21, 10-05, 10-19, 11-02.
        # Only 10-05 and 10-19 fall inside October's [start, end) window;
        # 11-02 sits on UNTIL's own boundary but the following month.
        assert starts == [
            datetime(2026, 10, 5, 10, 0, tzinfo=timezone.utc),
            datetime(2026, 10, 19, 10, 0, tzinfo=timezone.utc),
        ]


class TestEventLoopNotBlocked:
    """A month view expands every recurring series across every visible
    calendar synchronously, and that CPU-bound work holds the process's
    one event loop unless it runs somewhere else. Proven behaviourally,
    against a real ASGI app on a real event loop -- a handler that
    touches nothing at all, polled while a burst of month requests is in
    flight -- rather than by asserting the source calls a particular
    function, which would pass on code that still blocks.

    Running expansion on a worker thread does not make the handler free
    of the burst entirely -- CPython's GIL still hands the interpreter
    back and forth between the event loop thread and however many worker
    threads are busy with pure-Python recurrence math, so a handler
    touching nothing can still cost tens to a few hundred milliseconds
    under a heavy concurrent burst rather than the low single digits it
    costs standing alone. What the fix rules out is what actually caused
    the outage: several *seconds* of complete unresponsiveness with
    nothing scheduled at all, which is what pushed liveness past
    Kubernetes' own readiness timeout and pulled the pod out of service.
    The bound below is set against that timeout, not against an idle
    baseline this burst was never going to reach."""

    @staticmethod
    async def _seed_old_recurring_calendar(
        db: DatabaseConnection, series_count: int,
    ) -> uuid.UUID:
        """One calendar carrying several long-running daily series --
        the ordinary shape a real mailbox's calendars have, not an
        adversarial one, and what turns a month view's fixed per-object
        cost into several seconds when it isn't kept off the loop."""
        async with db.session() as session:
            dav_account_id, collection_id = await _seed_calendar(session)
            await session.commit()
        for i in range(series_count):
            data = ical.build_new_event(
                summary=f"Old daily reminder {i}",
                dtstart=datetime(1975 + i, 1, 1, 9, 0, tzinfo=timezone.utc),
                dtend=datetime(1975 + i, 1, 1, 9, 30, tzinfo=timezone.utc),
                rrule="FREQ=DAILY",
            )
            async with db.session() as session:
                await create_object(
                    session, dav_account_id=dav_account_id,
                    collection_id=collection_id, data=data,
                )
        return collection_id

    @pytest.mark.asyncio
    async def test_a_handler_touching_nothing_stays_fast_during_a_calendar_burst(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id = await self._seed_old_recurring_calendar(migrated_db, series_count=5)

        app = FastAPI()
        app.include_router(events_router)
        act_as_owner_of_everything(app, migrated_db)

        @app.get("/live")
        async def live() -> dict[str, str]:
            """Shaped after the liveness listener in server.py (its own
            background socket, not part of this API): a literal
            constant, no database, no await on anything at all."""
            return {"status": "alive"}

        months = ["2026-09", "2026-08", "2026-07", "2026-06", "2026-05", "2026-04"]
        live_timings: list[float] = []
        burst_done = asyncio.Event()

        async def poll_live(client: httpx.AsyncClient) -> None:
            # started is captured before the pacing sleep, not after --
            # a stalled event loop delays the sleep's own wakeup exactly
            # as much as it would delay the request that follows it, so
            # timing only the request and starting the clock afterward
            # would let that delay hide in the untimed gap instead of
            # showing up in a measurement.
            while not burst_done.is_set():
                started = time.perf_counter()
                await asyncio.sleep(0.01)
                try:
                    response = await asyncio.wait_for(client.get("/live"), timeout=5.0)
                except TimeoutError:
                    live_timings.append(time.perf_counter() - started)
                    continue
                live_timings.append(time.perf_counter() - started)
                assert response.status_code == 200

        async def fetch_month(client: httpx.AsyncClient, month: str) -> None:
            response = await client.get(
                "/calendar/events", params={"month": month, "calendars": str(calendar_id)},
            )
            assert response.status_code == 200

        with patch(_TARGET, return_value=migrated_db):
            transport = httpx.ASGITransport(app=app)
            # Two separate clients (two separate connection pools) --
            # sharing one would let the pool's own concurrency limit
            # serialize the poller behind the burst, which is a
            # connection-pool artifact, not the event-loop defect this
            # test exists to catch.
            async with (
                httpx.AsyncClient(transport=transport, base_url="http://test") as burst_client,
                httpx.AsyncClient(transport=transport, base_url="http://test") as poll_client,
            ):
                poller = asyncio.create_task(poll_live(poll_client))
                for _ in range(_MAX_BURSTS):
                    await asyncio.gather(*(fetch_month(burst_client, m) for m in months))
                    if len(live_timings) > 5:
                        break
                burst_done.set()
                await poller

        assert len(live_timings) > 5, (
            "the poller barely ran at all -- the event loop was not free enough "
            "to service it during the burst"
        )
        # Kubernetes' own readiness probe against this endpoint uses a
        # 5-second timeout with a 3-failure threshold -- an order of
        # magnitude of headroom below that is what keeps a slow calendar
        # from ever pulling the pod out of service again, the failure
        # this test exists to catch.
        assert max(live_timings) < 1.0, (
            f"a handler touching nothing took up to {max(live_timings):.2f}s "
            f"to respond while a calendar burst was in flight"
        )


class TestReadOnlyCalendar:
    """A calendar the DAV server grants read access only refuses every write
    here, with the answer an edit already gave: the mirror would otherwise
    take the change, the server refuse it, and the person learn of it only
    as a sync error."""

    _INVITED = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        "UID:{uid}\r\nDTSTAMP:20260901T120000Z\r\n"
        "DTSTART:20260910T090000Z\r\nDTEND:20260910T100000Z\r\n"
        "SUMMARY:Shared planning\r\nSEQUENCE:0\r\n"
        "ORGANIZER;CN=Anna:mailto:anna@example.com\r\n"
        "ATTENDEE;CN=Sam;PARTSTAT=NEEDS-ACTION;ROLE=REQ-PARTICIPANT:"
        "mailto:{email}\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )

    async def _seed(
        self, db: DatabaseConnection, *, read_only: bool,
    ) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
        """A calendar holding one event its identity is invited to:
        (calendar, event, identity, the identity's mail account)."""
        email = f"sam-{uuid.uuid4().hex[:8]}@work.example"
        async with db.session() as session:
            dav_account_id, collection_id = await _seed_calendar(session)
            account_id, identity_id = await _seed_mail_account_and_identity(session, email)
            await session.execute(
                text(
                    "INSERT INTO calendar_prefs (collection_id, identity_id) "
                    "VALUES (:collection_id, :identity_id)"
                ),
                {"collection_id": collection_id, "identity_id": identity_id},
            )
            object_id = uuid.uuid4()
            await session.execute(
                text(
                    "INSERT INTO dav_objects (id, account_id, collection_id, kind, data) "
                    "VALUES (:id, :account_id, :collection_id, 'calendar', :data)"
                ),
                {
                    "id": object_id, "account_id": dav_account_id,
                    "collection_id": collection_id,
                    "data": self._INVITED.format(uid=uuid.uuid4().hex, email=email),
                },
            )
            await session.execute(
                text("UPDATE dav_collections SET read_only = :ro WHERE id = :id"),
                {"ro": read_only, "id": collection_id},
            )
            await session.commit()
        return collection_id, object_id, identity_id, account_id

    @staticmethod
    async def _state(
        db: DatabaseConnection, collection_id: uuid.UUID, account_id: uuid.UUID,
    ) -> tuple[list[tuple[uuid.UUID, uuid.UUID, str, bool]], int]:
        """Every event of the calendar (id, calendar, body, deleted) and
        how many mails the identity's account has queued."""
        async with db.session() as session:
            objects = (
                await session.execute(
                    text(
                        "SELECT id, collection_id, data, deleted_at IS NOT NULL "
                        "FROM dav_objects WHERE collection_id = :c ORDER BY id"
                    ),
                    {"c": collection_id},
                )
            ).all()
            outbox = await session.scalar(
                text("SELECT count(*) FROM outbox WHERE account_id = :a"), {"a": account_id},
            )
        return [tuple(o) for o in objects], int(outbox or 0)

    def _assert_refused(self, resp: httpx.Response) -> None:
        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"] == "This calendar is read-only"

    def test_create_is_refused(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id, _object_id, _identity_id, account_id = client.portal.call(
            lambda: self._seed(migrated_db, read_only=True),
        )
        before = client.portal.call(self._state, migrated_db, calendar_id, account_id)
        with patch(_TARGET, return_value=migrated_db):
            resp = client.post(
                "/calendar/events",
                json={
                    "calendar_id": str(calendar_id), "summary": "Mine",
                    "dtstart": "2026-09-11T10:00:00+00:00",
                    "dtend": "2026-09-11T11:00:00+00:00",
                },
            )
        self._assert_refused(resp)
        assert client.portal.call(self._state, migrated_db, calendar_id, account_id) == before

    def test_edit_is_refused(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id, object_id, _identity_id, account_id = client.portal.call(
            lambda: self._seed(migrated_db, read_only=True),
        )
        before = client.portal.call(self._state, migrated_db, calendar_id, account_id)
        with patch(_TARGET, return_value=migrated_db):
            resp = client.patch(f"/calendar/events/{object_id}", json={"summary": "Renamed"})
        self._assert_refused(resp)
        assert client.portal.call(self._state, migrated_db, calendar_id, account_id) == before

    def test_moving_an_event_into_it_is_refused(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        source_id, object_id, _identity_id, account_id = client.portal.call(
            lambda: self._seed(migrated_db, read_only=False),
        )
        target_id, _other, _identity, _account = client.portal.call(
            lambda: self._seed(migrated_db, read_only=True),
        )
        before = client.portal.call(self._state, migrated_db, source_id, account_id)
        with patch(_TARGET, return_value=migrated_db):
            resp = client.patch(
                f"/calendar/events/{object_id}", json={"calendar_id": str(target_id)},
            )
        self._assert_refused(resp)
        assert client.portal.call(self._state, migrated_db, source_id, account_id) == before

    def test_delete_is_refused(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id, object_id, _identity_id, account_id = client.portal.call(
            lambda: self._seed(migrated_db, read_only=True),
        )
        before = client.portal.call(self._state, migrated_db, calendar_id, account_id)
        with patch(_TARGET, return_value=migrated_db):
            resp = client.request("DELETE", f"/calendar/events/{object_id}")
        self._assert_refused(resp)
        assert client.portal.call(self._state, migrated_db, calendar_id, account_id) == before

    def test_answering_an_invitation_in_it_is_refused(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        calendar_id, object_id, identity_id, account_id = client.portal.call(
            lambda: self._seed(migrated_db, read_only=True),
        )
        before = client.portal.call(self._state, migrated_db, calendar_id, account_id)
        with patch(_TARGET, return_value=migrated_db):
            resp = client.post(
                f"/calendar/events/{object_id}/respond",
                json={"identity_id": str(identity_id), "partstat": "accepted"},
            )
        self._assert_refused(resp)
        assert client.portal.call(self._state, migrated_db, calendar_id, account_id) == before

    def test_a_writable_calendar_takes_the_same_answer(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """The control for the refusals above: the identical seed, writable,
        is answered and mailed."""
        calendar_id, object_id, identity_id, account_id = client.portal.call(
            lambda: self._seed(migrated_db, read_only=False),
        )
        before = client.portal.call(self._state, migrated_db, calendar_id, account_id)
        with patch(_TARGET, return_value=migrated_db):
            resp = client.post(
                f"/calendar/events/{object_id}/respond",
                json={"identity_id": str(identity_id), "partstat": "accepted"},
            )
        assert resp.status_code == 200, resp.text
        after = client.portal.call(self._state, migrated_db, calendar_id, account_id)
        assert after != before
        assert after[1] == before[1] + 1


class TestDeletedCalendar:
    """A calendar deleted on the server is a tombstone whose events stay live
    rows until PostIMAP purges it: by id they are gone, for reading and for
    every write, and nothing is created in it."""

    @staticmethod
    async def _delete_calendar(db: DatabaseConnection, collection_id: uuid.UUID) -> None:
        async with db.session() as session:
            await session.execute(
                text("UPDATE dav_collections SET deleted_at = now() WHERE id = :id"),
                {"id": collection_id},
            )

    def test_its_events_are_not_found_and_nothing_is_written_or_mailed(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        seed = TestReadOnlyCalendar()
        calendar_id, object_id, identity_id, account_id = client.portal.call(
            lambda: seed._seed(migrated_db, read_only=False),
        )
        with patch(_TARGET, return_value=migrated_db):
            assert client.get(f"/calendar/events/{object_id}").status_code == 200
        client.portal.call(self._delete_calendar, migrated_db, calendar_id)
        before = client.portal.call(seed._state, migrated_db, calendar_id, account_id)

        with patch(_TARGET, return_value=migrated_db):
            answers = {
                "read": client.get(f"/calendar/events/{object_id}"),
                "edit": client.patch(f"/calendar/events/{object_id}", json={"summary": "Renamed"}),
                "revert": client.post(
                    f"/calendar/events/{object_id}/occurrences/20260910T090000Z/revert",
                ),
                "answer": client.post(
                    f"/calendar/events/{object_id}/respond",
                    json={"identity_id": str(identity_id), "partstat": "accepted"},
                ),
                # Last of the writes: on a calendar that takes it, the event is gone.
                "delete": client.request("DELETE", f"/calendar/events/{object_id}"),
                "create": client.post(
                    "/calendar/events",
                    json={
                        "calendar_id": str(calendar_id), "summary": "Mine",
                        "dtstart": "2026-09-11T10:00:00+00:00",
                        "dtend": "2026-09-11T11:00:00+00:00",
                    },
                ),
            }

        refusals = {
            what: (
                answer.status_code,
                answer.json()["detail"] if answer.status_code >= 400 else None,
            )
            for what, answer in answers.items()
        }
        assert refusals == {
            **dict.fromkeys(answers, (404, "Event not found")),
            "create": (404, "Calendar not found"),
        }
        assert client.portal.call(seed._state, migrated_db, calendar_id, account_id) == before
