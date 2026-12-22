"""
What a phone needs beyond a month of events: a search over every event in
every year, and what changed since its last sync -- against a real
Postgres with PostIMAP's own schema and triggers (`updated_at` is stamped
by PostIMAP's trigger on every write, and a deleted event stays as a
tombstone).

The database is shared by the whole pg layer, so every request acts as a
user owning only what its own test seeded, and every title a test searches
for carries that test's own tag.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from mail_verdict.api.calendar_events import router as events_router
from mail_verdict.api.sync_tokens import mint_sync_token
from mail_verdict.auth.scope import Scope
from mail_verdict.config.loader import reset_config
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.settings.service import init_settings_service, reset_settings_service
from tests.helpers.auth import act_as, user_scope

_TARGETS = (
    "mail_verdict.api.calendar_events.get_db_connection",
    "mail_verdict.api.deps.get_db_connection",
)


@dataclass
class Person:
    """One user with one DAV account and its calendars."""

    app: FastAPI
    test_client: TestClient
    scope: Scope
    dav_account_id: uuid.UUID
    calendar_id: uuid.UUID
    tag: str

    @property
    def client(self) -> TestClient:
        """The one client, acting as this user from now on."""
        act_as(self.app, self.scope)
        return self.test_client


@pytest.fixture(autouse=True)
def config(monkeypatch: pytest.MonkeyPatch, postgres_url: str) -> Iterator[None]:
    """The configuration the changes feed reads its oldest token from."""
    monkeypatch.setenv("MAIL_VERDICT_DATABASE_URL", postgres_url)
    reset_config()
    yield
    reset_config()


@pytest.fixture()
def app_client(migrated_db: DatabaseConnection) -> Iterator[tuple[FastAPI, TestClient]]:
    """One app and one client for the whole test: a second client would run
    its own event loop over the same connection pool."""
    app = FastAPI()
    app.include_router(events_router)
    with ExitStack() as stack:
        for target in _TARGETS:
            stack.enter_context(patch(target, return_value=migrated_db))
        client = stack.enter_context(TestClient(app))
        # A create resolves the calendar's default reminder against the
        # global settings.
        client.portal.call(init_settings_service, migrated_db)
        stack.callback(client.portal.call, reset_settings_service)
        yield app, client


async def _seed_dav_account(db: DatabaseConnection) -> tuple[uuid.UUID, uuid.UUID]:
    """An inactive DAV account (PostIMAP leaves it alone) with one calendar."""
    dav_account_id = uuid.uuid4()
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO dav_accounts (id, name, url, username, password, is_active) "
                "VALUES (:id, :name, 'https://dav.example.com/', 'user@example.com', "
                "'\\x00' || convert_to('pw', 'UTF8'), false)"
            ),
            {"id": dav_account_id, "name": f"dav-{dav_account_id}"},
        )
        await session.commit()
    return dav_account_id, await _seed_calendar(db, dav_account_id, "Work")


async def _seed_calendar(
    db: DatabaseConnection, dav_account_id: uuid.UUID, name: str, *,
    is_visible: bool | None = None, is_enabled: bool | None = None,
) -> uuid.UUID:
    calendar_id = uuid.uuid4()
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO dav_collections (id, account_id, kind, slug, display_name) "
                "VALUES (:id, :account_id, 'calendar', :slug, :name)"
            ),
            {"id": calendar_id, "account_id": dav_account_id, "slug": f"c-{calendar_id}",
             "name": name},
        )
        if is_visible is not None or is_enabled is not None:
            await session.execute(
                text(
                    "INSERT INTO calendar_prefs (collection_id, is_visible, is_enabled) "
                    "VALUES (:id, coalesce(:visible, true), :enabled)"
                ),
                {"id": calendar_id, "visible": is_visible, "enabled": is_enabled},
            )
        await session.commit()
    return calendar_id


def _person(app_client: tuple[FastAPI, TestClient], db: DatabaseConnection) -> Person:
    app, client = app_client
    dav_account_id, calendar_id = client.portal.call(_seed_dav_account, db)
    scope = user_scope(uuid.uuid4(), [], [dav_account_id])
    return Person(app, client, scope, dav_account_id, calendar_id, uuid.uuid4().hex[:8])


@pytest.fixture()
def me(app_client: tuple[FastAPI, TestClient], migrated_db: DatabaseConnection) -> Person:
    return _person(app_client, migrated_db)


@pytest.fixture()
def someone_else(
    app_client: tuple[FastAPI, TestClient], migrated_db: DatabaseConnection,
) -> Person:
    return _person(app_client, migrated_db)


def _ics(start: datetime, *lines: str, minutes: int = 60, uid: str | None = None) -> str:
    """A stored event body: VTIMEZONE and zone-bound times as a CalDAV
    server writes them, then `lines` verbatim (already folded)."""
    end = start + timedelta(minutes=minutes)
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n"
        "BEGIN:VTIMEZONE\r\nTZID:Europe/Berlin\r\nBEGIN:STANDARD\r\nTZOFFSETFROM:+0100\r\n"
        "TZOFFSETTO:+0100\r\nTZNAME:CET\r\nDTSTART:19700101T000000\r\nEND:STANDARD\r\n"
        "END:VTIMEZONE\r\n"
        f"BEGIN:VEVENT\r\nUID:{uid or uuid.uuid4()}\r\nDTSTAMP:20260101T000000Z\r\n"
        f"DTSTART:{start:%Y%m%dT%H%M%SZ}\r\nDTEND:{end:%Y%m%dT%H%M%SZ}\r\n"
        + "".join(f"{line}\r\n" for line in lines)
        + "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )


async def _insert_event(
    db: DatabaseConnection, person: Person, data: str, start: datetime, *,
    recurring: bool = False, calendar_id: uuid.UUID | None = None,
    updated_at: datetime | None = None,
) -> uuid.UUID:
    """An event row as PostIMAP mirrors one, its parsed columns filled."""
    object_id = uuid.uuid4()
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO dav_objects (id, account_id, collection_id, kind, data, etag, uid, "
                "component, dtstart, dtend, is_recurring, updated_at) VALUES (:id, :account, "
                ":calendar, 'calendar', :data, :etag, :uid, 'VEVENT', :start, :end, :recurring, "
                "coalesce(:updated, now()))"
            ),
            {
                "id": object_id, "account": person.dav_account_id,
                "calendar": calendar_id or person.calendar_id, "data": data,
                "etag": f"etag-{object_id}", "uid": str(object_id), "start": start,
                "end": start + timedelta(hours=1), "recurring": recurring,
                "updated": updated_at,
            },
        )
        await session.commit()
    return object_id


def _today_at(hour: int, days: int = 0) -> datetime:
    today = datetime.now(UTC).replace(hour=hour, minute=0, second=0, microsecond=0)
    return today + timedelta(days=days)


def _search(person: Person, **params: Any) -> dict[str, Any]:
    response = person.client.get("/calendar/events/search", params=params)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _ids(body: dict[str, Any]) -> list[str]:
    return [hit["object_id"] for hit in body["hits"]]


class TestSearch:
    def test_notes_folded_and_escaped_on_the_server_are_found(
        self, me: Person, migrated_db: DatabaseConnection,
    ) -> None:
        notes = (
            f"DESCRIPTION:Agenda {me.tag}: the signed contract\\, the slides\\; and the budg\r\n"
            " et sheet\\nRoom 4"
        )
        found = me.client.portal.call(
            _insert_event, migrated_db, me,
            _ics(_today_at(9, 3), "SUMMARY:Review", notes), _today_at(9, 3),
        )
        body = _search(me, q=f"{me.tag}: the signed contract, the slides; and the budget sheet")
        assert _ids(body) == [str(found)]
        [hit] = body["hits"]
        assert hit["match"]["field"] == "notes"
        assert "budget sheet" in hit["match"]["text"]
        # Every event here is bound to Europe/Berlin, which no field shows.
        assert _search(me, q="berlin")["hits"] == []

    def test_one_hit_per_event_upcoming_nearest_first_then_past_newest_first(
        self, me: Person, migrated_db: DatabaseConnection,
    ) -> None:
        title = f"SUMMARY:Sync {me.tag}"

        def seed(start: datetime, *lines: str, recurring: bool = False) -> str:
            return str(me.client.portal.call(lambda: _insert_event(
                migrated_db, me, _ics(start, title, *lines), start, recurring=recurring,
            )))

        weekly = seed(_today_at(8, -30), "RRULE:FREQ=WEEKLY", recurring=True)
        ended = seed(_today_at(8, -60), "RRULE:FREQ=DAILY;COUNT=3", recurring=True)
        tomorrow = seed(_today_at(9, 1))
        next_week = seed(_today_at(9, 8))
        last_month = seed(_today_at(9, -30))

        body = _search(me, q=f"sync {me.tag}")
        hits = {hit["object_id"]: hit for hit in body["hits"]}
        assert len(body["hits"]) == len(hits) == 5
        series = hits[weekly]
        assert series["is_recurring"] and series["rrule"] == "FREQ=WEEKLY"
        assert series["upcoming"]
        start = datetime.fromisoformat(series["dtstart"])
        assert datetime.now(UTC) - timedelta(hours=1) < start <= _today_at(8, 7)
        assert series["recurrence_id"] is not None
        assert not hits[ended]["upcoming"]
        assert datetime.fromisoformat(hits[ended]["dtstart"]) == _today_at(8, -58)

        upcoming = [h["object_id"] for h in body["hits"] if h["upcoming"]]
        past = [h["object_id"] for h in body["hits"] if not h["upcoming"]]
        assert _ids(body) == upcoming + past
        assert past == [last_month, ended]
        assert set(upcoming) == {weekly, tomorrow, next_week}
        assert upcoming.index(tomorrow) < upcoming.index(next_week)

        paged: list[str] = []
        cursor: str | None = None
        while True:
            more = {"cursor": cursor} if cursor else {}
            page = _search(me, q=f"sync {me.tag}", limit=2, **more)
            assert len(page["hits"]) <= 2
            paged += _ids(page)
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert paged == _ids(body)

    def test_events_with_a_person_as_guest_or_organizer(
        self, me: Person, migrated_db: DatabaseConnection,
    ) -> None:
        lena = f"lena-{me.tag}@example.com"
        start = _today_at(10, 2)
        guest = me.client.portal.call(
            _insert_event, migrated_db, me, _ics(
                start, "SUMMARY:Planning", f"ATTENDEE;CN=Lena Fischer:mailto:{lena}",
            ), start,
        )
        organizer = me.client.portal.call(
            _insert_event, migrated_db, me, _ics(
                start + timedelta(days=1), "SUMMARY:Her review",
                f"ORGANIZER;CN=Lena Fischer:mailto:{lena.upper()}",
            ), start + timedelta(days=1),
        )
        me.client.portal.call(
            _insert_event, migrated_db, me, _ics(
                start, "SUMMARY:Planning", f"DESCRIPTION:Ask {lena} about it",
            ), start,
        )
        body = _search(me, attendee=lena)
        assert _ids(body) == [str(guest), str(organizer)]
        assert [h["match"]["field"] for h in body["hits"]] == ["guest", "organizer"]
        assert body["hits"][0]["match"]["text"] == f"Lena Fischer <{lena}>"
        narrowed = _search(me, attendee=lena, q="planning")
        assert _ids(narrowed) == [str(guest)]

    def test_hidden_calendars_are_searched_and_marked_and_disabled_ones_are_not(
        self, me: Person, migrated_db: DatabaseConnection,
    ) -> None:
        hidden = me.client.portal.call(lambda: _seed_calendar(
            migrated_db, me.dav_account_id, "Hidden", is_visible=False,
        ))
        disabled = me.client.portal.call(lambda: _seed_calendar(
            migrated_db, me.dav_account_id, "Off", is_enabled=False,
        ))
        start = _today_at(9, 4)
        in_hidden = me.client.portal.call(lambda: _insert_event(
            migrated_db, me, _ics(start, f"SUMMARY:Gym {me.tag}"), start, calendar_id=hidden,
        ))
        me.client.portal.call(lambda: _insert_event(
            migrated_db, me, _ics(start, f"SUMMARY:Gym {me.tag}"), start, calendar_id=disabled,
        ))
        shown = me.client.portal.call(
            _insert_event, migrated_db, me, _ics(start, f"SUMMARY:Gym {me.tag}"), start,
        )
        hits = {h["object_id"]: h for h in _search(me, q=f"gym {me.tag}")["hits"]}
        assert set(hits) == {str(in_hidden), str(shown)}
        assert hits[str(in_hidden)]["calendar_hidden"]
        assert not hits[str(shown)]["calendar_hidden"]

    def test_an_edit_is_searched_as_it_reads_now(
        self, me: Person, migrated_db: DatabaseConnection,
    ) -> None:
        """Each event's searchable text and parsed body are kept between
        reads; an edit has to replace them, though the row keeps its etag
        until the server has the new body."""
        start = _today_at(9, 5)
        event = me.client.portal.call(
            _insert_event, migrated_db, me, _ics(start, f"SUMMARY:Dentist {me.tag}"), start,
        )
        days = {
            "start": start.date().isoformat(),
            "end": (start + timedelta(days=1)).date().isoformat(),
        }

        def listed() -> list[str]:
            response = me.client.get("/calendar/events", params=days)
            assert response.status_code == 200, response.text
            return [e["summary"] for e in response.json()["events"] if e["object_id"] == str(event)]

        assert listed() == [f"Dentist {me.tag}"]
        assert _ids(_search(me, q=f"dentist {me.tag}")) == [str(event)]
        edited = me.client.patch(
            f"/calendar/events/{event}", json={"summary": f"Physio {me.tag}"},
        )
        assert edited.status_code == 200, edited.text
        assert _search(me, q=f"dentist {me.tag}")["hits"] == []
        [hit] = _search(me, q=f"physio {me.tag}")["hits"]
        assert hit["object_id"] == str(event) and hit["summary"] == f"Physio {me.tag}"
        assert listed() == [f"Physio {me.tag}"]

    def test_another_users_events_are_never_found(
        self, me: Person, someone_else: Person, migrated_db: DatabaseConnection,
    ) -> None:
        start = _today_at(9, 6)
        title = f"SUMMARY:Board meeting {me.tag}"
        guest = f"ATTENDEE:mailto:board-{me.tag}@example.com"
        theirs = someone_else.client.portal.call(
            _insert_event, migrated_db, someone_else, _ics(start, title, guest), start,
        )
        assert _ids(_search(someone_else, q=f"board meeting {me.tag}")) == [str(theirs)]
        assert _search(me, q=f"board meeting {me.tag}")["hits"] == []
        assert _search(me, attendee=f"board-{me.tag}@example.com")["hits"] == []

    def test_a_search_needs_text_or_a_person(self, me: Person) -> None:
        assert me.client.get("/calendar/events/search", params={"q": "  "}).status_code == 400


def _token(person: Person) -> str:
    response = person.client.get(
        "/calendar/events", params={"start": "2026-01-01", "end": "2026-01-02"},
    )
    assert response.status_code == 200, response.text
    token: str = response.json()["sync_token"]
    return token


def _changes(person: Person, token: str) -> dict[str, Any]:
    response = person.client.get("/calendar/events/changes", params={"since": token})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


class TestChanges:
    def test_created_edited_deleted_and_moved_events_come_back(
        self, me: Person, migrated_db: DatabaseConnection,
    ) -> None:
        an_hour_ago = datetime.now(UTC) - timedelta(hours=1)
        start = _today_at(9, 3)

        def seed(summary: str, *lines: str, recurring: bool = False) -> uuid.UUID:
            object_id: uuid.UUID = me.client.portal.call(
                lambda: _insert_event(
                    migrated_db, me, _ics(start, f"SUMMARY:{summary}", *lines), start,
                    recurring=recurring, updated_at=an_hour_ago,
                ),
            )
            return object_id

        untouched, edited, deleted, moved, hidden_away, series = (
            seed("Untouched"), seed("Edited"), seed("Deleted"), seed("Moved"),
            seed("Disabled"), seed("Series", "RRULE:FREQ=WEEKLY", recurring=True),
        )
        other = me.client.portal.call(_seed_calendar, migrated_db, me.dav_account_id, "Home")
        off = me.client.portal.call(lambda: _seed_calendar(
            migrated_db, me.dav_account_id, "Off", is_enabled=False,
        ))
        token = _token(me)

        assert me.client.patch(
            f"/calendar/events/{edited}", json={"summary": "Edited again"},
        ).status_code == 200
        assert me.client.patch(
            f"/calendar/events/{series}", json={"summary": "Series renamed"},
        ).status_code == 200
        assert me.client.delete(f"/calendar/events/{deleted}").status_code == 204
        assert me.client.patch(
            f"/calendar/events/{moved}", json={"calendar_id": str(other)},
        ).status_code == 200
        assert me.client.patch(
            f"/calendar/events/{hidden_away}", json={"calendar_id": str(off)},
        ).status_code == 200
        created = me.client.post(
            "/calendar/events",
            json={
                "calendar_id": str(me.calendar_id), "summary": "Created",
                "dtstart": "2026-09-10T10:00:00+00:00", "dtend": "2026-09-10T11:00:00+00:00",
            },
        )
        assert created.status_code == 201, created.text

        body = _changes(me, token)
        changed = {c["object_id"]: c for c in body["changed"]}
        assert set(changed) == {
            str(edited), str(series), str(moved), created.json()["object_id"],
        }
        assert changed[str(moved)]["calendar_id"] == str(other)
        assert changed[str(edited)]["start"] is not None
        assert datetime.fromisoformat(changed[str(edited)]["start"]) == start
        assert changed[str(series)]["recurring"]
        assert changed[str(series)]["start"] is None and changed[str(series)]["end"] is None
        # A create not yet parsed by PostIMAP is placed from its own body.
        new = changed[created.json()["object_id"]]
        assert new["start"] == "2026-09-10T10:00:00Z" and new["end"] == "2026-09-10T11:00:00Z"
        assert sorted(body["removed"]) == sorted([str(deleted), str(hidden_away)])
        assert str(untouched) not in str(body)
        assert set(body["calendar_ids"]) == {str(me.calendar_id), str(other)}

        again = _changes(me, body["sync_token"])
        assert str(untouched) not in str(again["changed"])

    def test_a_token_too_old_or_minted_over_other_accounts_says_read_again(
        self, me: Person, someone_else: Person,
    ) -> None:
        old = mint_sync_token(datetime.now(UTC) - timedelta(days=30), me.scope)
        assert me.client.get(
            "/calendar/events/changes", params={"since": old},
        ).status_code == 410
        theirs = _token(someone_else)
        assert me.client.get(
            "/calendar/events/changes", params={"since": theirs},
        ).status_code == 410
        assert me.client.get(
            "/calendar/events/changes", params={"since": "not-a-token"},
        ).status_code == 400

    def test_another_users_changes_never_reach_the_feed(
        self, me: Person, someone_else: Person, migrated_db: DatabaseConnection,
    ) -> None:
        token, their_token = _token(me), _token(someone_else)
        start = _today_at(9, 2)
        theirs = someone_else.client.portal.call(
            _insert_event, migrated_db, someone_else, _ics(start, "SUMMARY:Theirs"), start,
        )
        their_changes = _changes(someone_else, their_token)["changed"]
        assert str(theirs) in [c["object_id"] for c in their_changes]
        body = _changes(me, token)
        assert str(theirs) not in str(body)
        assert str(someone_else.calendar_id) not in str(body)
