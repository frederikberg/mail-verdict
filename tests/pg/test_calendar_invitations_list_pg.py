"""
The list of what waits for a person -- invitations to answer, changes and
cancellations by mail not applied, invitations in no calendar -- with its
count, "Not now" and what each overlaps, against a real database and a real
PostIMAP. Every event is dated from the clock, since "waits" means "between
now and twelve months ahead".
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from mail_verdict.api.calendar_events import router as events_router
from mail_verdict.api.event_ring import EventRing
from mail_verdict.api.events import init_event_ring
from mail_verdict.api.invitations import router as invitations_router
from mail_verdict.calendar.intake import CalendarIntakeHandler
from mail_verdict.calendar.repository import CalendarIntakeRepository
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.postimap.actions import create_object
from tests.helpers.auth import act_as, user_scope

_ADDRESS = "sam@example.com"
_STAMP = "%Y%m%dT%H%M%SZ"


@dataclass
class Person:
    """One user with a mail account (an inbox and a junk folder, the
    address `_ADDRESS`) and a DAV account whose calendars this test makes."""

    user_id: uuid.UUID
    account_id: uuid.UUID
    inbox_id: uuid.UUID
    junk_id: uuid.UUID
    identity_id: uuid.UUID
    dav_account_id: uuid.UUID
    calendars: dict[str, uuid.UUID] = field(default_factory=dict)

    @property
    def scope(self) -> Any:
        return user_scope(self.user_id, [self.account_id], [self.dav_account_id])


async def _execute(db: DatabaseConnection, sql: str, params: dict[str, Any]) -> None:
    async with db.session() as session:
        await session.execute(text(sql), params)


async def _person(db: DatabaseConnection) -> Person:
    person = Person(
        user_id=uuid.uuid4(), account_id=uuid.uuid4(), inbox_id=uuid.uuid4(),
        junk_id=uuid.uuid4(), identity_id=uuid.uuid4(), dav_account_id=uuid.uuid4(),
    )
    async with db.session() as session:
        await session.execute(
            text("INSERT INTO users (id, display_name, role) VALUES (:id, 'Sam', 'user')"),
            {"id": person.user_id},
        )
        await session.execute(
            text(
                "INSERT INTO accounts (id, name, imap_host, imap_port, imap_user, imap_password, "
                "is_active) VALUES (:id, :name, 'imap.example.com', 993, 'sam@example.com', "
                "'\\x00' || convert_to('pw', 'UTF8'), false)"
            ),
            {"id": person.account_id, "name": f"acct-{person.account_id}"},
        )
        for folder_id, name, role in (
            (person.inbox_id, "INBOX", None), (person.junk_id, "Junk", "junk"),
        ):
            await session.execute(
                text(
                    "INSERT INTO folders (id, account_id, imap_name, special_use) "
                    "VALUES (:id, :account_id, :name, :role)"
                ),
                {"id": folder_id, "account_id": person.account_id, "name": name, "role": role},
            )
        await session.execute(
            text(
                "INSERT INTO identities (id, account_id, email) VALUES (:id, :account_id, :email)"
            ),
            {"id": person.identity_id, "account_id": person.account_id, "email": _ADDRESS},
        )
        await session.execute(
            text(
                "INSERT INTO dav_accounts (id, name, url, username, password, is_active) "
                "VALUES (:id, :name, 'https://dav.example.com/', 'sam@example.com', "
                "'\\x00' || convert_to('pw', 'UTF8'), false)"
            ),
            {"id": person.dav_account_id, "name": f"dav-{person.dav_account_id}"},
        )
    return person


async def _calendar(
    db: DatabaseConnection, person: Person, name: str, *,
    linked: bool = True, read_only: bool = False, visible: bool = True,
) -> uuid.UUID:
    calendar_id = uuid.uuid4()
    await _execute(
        db,
        "INSERT INTO dav_collections (id, account_id, kind, slug, display_name, read_only) "
        "VALUES (:id, :account_id, 'calendar', :slug, :name, :read_only)",
        {
            "id": calendar_id, "account_id": person.dav_account_id, "slug": name.lower(),
            "name": name, "read_only": read_only,
        },
    )
    await _execute(
        db,
        "INSERT INTO calendar_prefs (collection_id, identity_id, is_visible) "
        "VALUES (:c, :i, :v)",
        {"c": calendar_id, "i": person.identity_id if linked else None, "v": visible},
    )
    person.calendars[name] = calendar_id
    return calendar_id


def _at(days: float, hour: int = 10) -> datetime:
    """`hour`:00 UTC on the day `days` from today."""
    day = (datetime.now(UTC) + timedelta(days=days)).date()
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)


def _vevent(
    uid: str, start: datetime, end: datetime, *, partstat: str | None = "NEEDS-ACTION",
    summary: str = "Kickoff", rrule: str | None = None, recurrence_id: datetime | None = None,
    sequence: int = 0, extra: str = "",
) -> str:
    lines = [
        "BEGIN:VEVENT", f"UID:{uid}", "DTSTAMP:20261201T000000Z",
        f"DTSTART:{start.strftime(_STAMP)}", f"DTEND:{end.strftime(_STAMP)}",
        f"SUMMARY:{summary}", f"SEQUENCE:{sequence}",
        "ORGANIZER;CN=Anna Weber:mailto:anna@example.com",
    ]
    if recurrence_id is not None:
        lines.append(f"RECURRENCE-ID:{recurrence_id.strftime(_STAMP)}")
    if rrule is not None:
        lines.append(f"RRULE:{rrule}")
    if partstat is not None:
        lines.append(f"ATTENDEE;PARTSTAT={partstat}:mailto:{_ADDRESS}")
    if extra:
        lines.append(extra)
    lines.append("END:VEVENT")
    return "\r\n".join(lines)


def _calendar_text(*vevents: str, method: str | None = None) -> str:
    head = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Test//EN"]
    if method is not None:
        head.append(f"METHOD:{method}")
    return "\r\n".join([*head, *vevents, "END:VCALENDAR", ""])


async def _store(db: DatabaseConnection, person: Person, calendar: str, data: str) -> uuid.UUID:
    async with db.session() as session:
        obj = await create_object(
            session, dav_account_id=person.dav_account_id,
            collection_id=person.calendars[calendar], data=data,
        )
    return obj.id


async def _mail(
    db: DatabaseConnection, person: Person, data: str, *, folder: str = "inbox",
) -> tuple[uuid.UUID, str]:
    """An invitation mail from anna@ to the person, in their inbox or junk
    folder: (message id, msg_key)."""
    message_id = uuid.uuid4()
    header = f"<{message_id}@example.com>"
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO messages (id, account_id, folder_id, imap_uid, thread_id, "
                "message_id, subject, from_addr, received_at, size_bytes) VALUES "
                "(:id, :account_id, :folder_id, :uid, :id, :header, 'Kickoff', "
                "'anna@example.com', now(), 1024)"
            ),
            {
                "id": message_id, "account_id": person.account_id, "header": header,
                "uid": message_id.int % 2_000_000_000,
                "folder_id": person.junk_id if folder == "junk" else person.inbox_id,
            },
        )
        await session.execute(
            text(
                "INSERT INTO attachments (id, message_id, filename, content_type, data) "
                "VALUES (:id, :message_id, 'invite.ics', 'text/calendar', :data)"
            ),
            {"id": uuid.uuid4(), "message_id": message_id, "data": data.encode()},
        )
    return message_id, header


async def _intake(
    db: DatabaseConnection, person: Person, msg_key: str, uid: str, *,
    method: str, status: str, object_id: uuid.UUID | None = None, sequence: int = 0,
    ends_at: datetime | None = None, received: datetime | None = None,
    recurrence_id: str | None = None,
) -> uuid.UUID:
    """A calendar_intake row, `received` (its created_at) now unless given."""
    intake_id = uuid.uuid4()
    await _execute(
        db,
        "INSERT INTO calendar_intake (id, account_id, msg_key, ical_uid, method, sequence, "
        "recurrence_id, object_id, status, ends_at, created_at) "
        "VALUES (:id, :a, :k, :u, :m, :s, :r, :o, :status, :ends_at, "
        "coalesce(:received, now()))",
        {
            "id": intake_id, "a": person.account_id, "k": msg_key, "u": uid, "m": method,
            "s": sequence, "r": recurrence_id, "o": object_id, "status": status,
            "ends_at": ends_at, "received": received,
        },
    )
    return intake_id


@pytest.fixture()
def client(migrated_db: DatabaseConnection) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(invitations_router)
    app.include_router(events_router)
    with TestClient(app) as c:
        yield c


def _as(client: TestClient, person: Person) -> None:
    """Make every following request act as `person`."""
    act_as(client.app, person.scope)  # type: ignore[arg-type]


def _run(client: TestClient, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a coroutine function on the client's loop (the portal takes
    positional arguments only)."""
    return client.portal.call(partial(call, *args, **kwargs))


def _listed(client: TestClient) -> dict[str, Any]:
    response = client.get("/calendar/invitations", params={"open": "true"})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _new_uid() -> str:
    return f"invite-{uuid.uuid4().hex}@example.com"


class TestWhatWaits:
    def test_a_single_event_and_a_series_each_wait_once_at_their_next_occurrence(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        person = _run(client, _person, migrated_db)
        _run(client, _calendar, migrated_db, person, "Work")
        single = _run(client, _store, migrated_db, person, "Work", _calendar_text(
            _vevent(_new_uid(), _at(2), _at(2, 11)),
        ))
        series = _run(client, _store, migrated_db, person, "Work", _calendar_text(
            _vevent(_new_uid(), _at(-13), _at(-13, 11), rrule="FREQ=WEEKLY"),
        ))
        _run(client, _store, migrated_db, person, "Work", _calendar_text(
            _vevent(_new_uid(), _at(3), _at(3, 11), partstat="ACCEPTED"),
        ))
        _run(client, _store, migrated_db, person, "Work", _calendar_text(
            _vevent(_new_uid(), _at(4), _at(4, 11), partstat=None),
        ))
        _as(client, person)

        body = _listed(client)

        by_object = {item["object_id"]: item for item in body["items"]}
        assert set(by_object) == {str(single), str(series)}
        assert {item["kind"] for item in body["items"]} == {"needs_answer"}
        assert by_object[str(single)]["recurrence_id"] is None
        next_one = by_object[str(series)]
        assert next_one["rrule"] == "FREQ=WEEKLY"
        assert datetime.fromisoformat(next_one["start"]) == _at(1)
        assert next_one["recurrence_id"] == _at(1).strftime(_STAMP)
        assert next_one["organizer"]["email"] == "anna@example.com"
        assert body["count"] == 2

    def test_an_occurrence_answered_apart_from_its_series_is_read_from_its_own_component(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        person = _run(client, _person, migrated_db)
        _run(client, _calendar, migrated_db, person, "Work")
        accepted_series = _run(client, _store, migrated_db, person, "Work", _calendar_text(
            _vevent(
                uid := _new_uid(), _at(1), _at(1, 11), rrule="FREQ=WEEKLY", partstat="ACCEPTED",
            ),
            _vevent(
                uid, _at(15, 12), _at(15, 13), recurrence_id=_at(15), summary="Moved",
            ),
        ))
        open_series = _run(client, _store, migrated_db, person, "Work", _calendar_text(
            _vevent(other := _new_uid(), _at(1), _at(1, 11), rrule="FREQ=WEEKLY"),
            _vevent(other, _at(1), _at(1, 11), recurrence_id=_at(1), partstat="ACCEPTED"),
        ))
        _as(client, person)

        by_object = {item["object_id"]: item for item in _listed(client)["items"]}

        assert by_object[str(accepted_series)]["recurrence_id"] == _at(15).strftime(_STAMP)
        assert by_object[str(accepted_series)]["summary"] == "Moved"
        assert by_object[str(open_series)]["recurrence_id"] == _at(8).strftime(_STAMP)

    def test_an_invitation_whose_attendee_line_is_folded_inside_the_address_waits(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """Servers store what they serve folded at 75 octets (RFC 5545), so the
        line naming the person's address can break in the middle of it."""
        person = _run(client, _person, migrated_db)
        _run(client, _calendar, migrated_db, person, "Work")
        folded = _vevent(_new_uid(), _at(2), _at(2, 11), partstat=None).replace(
            "END:VEVENT",
            "ATTENDEE;PARTSTAT=NEEDS-ACTION;ROLE=REQ-PARTICIPANT;RSVP=TRUE:mailto:sam@exa\r\n"
            " mple.com\r\nEND:VEVENT",
        )
        waiting = _run(client, _store, migrated_db, person, "Work", _calendar_text(folded))
        _as(client, person)

        assert [item["object_id"] for item in _listed(client)["items"]] == [str(waiting)]

    def test_an_invitation_filed_by_hand_with_a_long_uid_is_no_longer_unfiled(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """Right after an import PostIMAP has not parsed the new row's UID yet,
        so it is found by its text, where a UID past 75 octets is folded."""
        person = _run(client, _person, migrated_db)
        _run(client, _calendar, migrated_db, person, "Work")
        uid = f"{'0' * 80}-{uuid.uuid4().hex}@outlook.example"
        stored = _calendar_text(_vevent(uid, _at(6), _at(6, 11), partstat="ACCEPTED"))
        line = f"UID:{uid}"
        folded = stored.replace(line, f"{line[:75]}\r\n {line[75:]}")
        assert folded != stored
        filed = _run(client, _store, migrated_db, person, "Work", folded)
        _run(
            client, _execute, migrated_db, "UPDATE dav_objects SET uid = NULL WHERE id = :id",
            {"id": filed},
        )
        _message, key = _run(client, _mail, migrated_db, person, _calendar_text(
            _vevent(uid, _at(6), _at(6, 11)), method="REQUEST",
        ))
        _run(client, _intake, migrated_db, person, key, uid, method="REQUEST", status="unlinked")
        _as(client, person)

        assert _listed(client)["items"] == []

    def test_only_what_happens_in_the_next_twelve_months_waits(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        person = _run(client, _person, migrated_db)
        _run(client, _calendar, migrated_db, person, "Work")
        inside = _run(client, _store, migrated_db, person, "Work", _calendar_text(
            _vevent(_new_uid(), _at(330), _at(330, 11)),
        ))
        for days in (-1, 400):
            _run(client, _store, migrated_db, person, "Work", _calendar_text(
                _vevent(_new_uid(), _at(days), _at(days, 11)),
            ))
        _run(client, _store, migrated_db, person, "Work", _calendar_text(
            _vevent(_new_uid(), _at(400), _at(400, 11), rrule="FREQ=WEEKLY"),
        ))
        _as(client, person)

        assert [item["object_id"] for item in _listed(client)["items"]] == [str(inside)]

    def test_a_calendar_without_a_linked_address_or_read_only_lists_nothing(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        person = _run(client, _person, migrated_db)
        _run(client, _calendar, migrated_db, person, "Unlinked", linked=False)
        _run(client, _calendar, migrated_db, person, "Shared", read_only=True)
        _run(client, _calendar, migrated_db, person, "Work")
        for calendar in ("Unlinked", "Shared"):
            _run(client, _store, migrated_db, person, calendar, _calendar_text(
                _vevent(_new_uid(), _at(2), _at(2, 11)),
            ))
        answerable = _run(client, _store, migrated_db, person, "Work", _calendar_text(
            _vevent(_new_uid(), _at(2), _at(2, 11)),
        ))
        _as(client, person)

        assert [item["object_id"] for item in _listed(client)["items"]] == [str(answerable)]

    def test_changes_and_invitations_in_no_calendar_wait_with_what_they_propose(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        person = _run(client, _person, migrated_db)
        _run(client, _calendar, migrated_db, person, "Work")
        moved_uid, cancelled_uid, stale_uid, new_uid = (_new_uid() for _ in range(4))
        moved = _run(client, _store, migrated_db, person, "Work", _calendar_text(
            _vevent(moved_uid, _at(3), _at(3, 11), partstat="ACCEPTED"),
        ))
        cancelled = _run(client, _store, migrated_db, person, "Work", _calendar_text(
            _vevent(cancelled_uid, _at(4), _at(4, 11), partstat="ACCEPTED"),
        ))
        stale = _run(client, _store, migrated_db, person, "Work", _calendar_text(
            _vevent(stale_uid, _at(5), _at(5, 11), partstat="ACCEPTED", sequence=4),
        ))
        _message, moved_key = _run(client, _mail, migrated_db, person, _calendar_text(
            _vevent(moved_uid, _at(3, 14), _at(3, 15), sequence=1), method="REQUEST",
        ))
        _run(
            client,
            _intake, migrated_db, person, moved_key, moved_uid,
            method="REQUEST", status="pending_review", object_id=moved, sequence=1,
        )
        _message, cancel_key = _run(client, _mail, migrated_db, person, _calendar_text(
            _vevent(cancelled_uid, _at(4), _at(4, 11), partstat=None, sequence=1),
            method="CANCEL",
        ))
        _run(
            client,
            _intake, migrated_db, person, cancel_key, cancelled_uid,
            method="CANCEL", status="pending_review", object_id=cancelled, sequence=1,
        )
        _message, stale_key = _run(client, _mail, migrated_db, person, _calendar_text(
            _vevent(stale_uid, _at(5, 14), _at(5, 15), sequence=2), method="REQUEST",
        ))
        _run(
            client,
            _intake, migrated_db, person, stale_key, stale_uid,
            method="REQUEST", status="pending_review", object_id=stale, sequence=2,
        )
        new_message, new_key = _run(client, _mail, migrated_db, person, _calendar_text(
            _vevent(new_uid, _at(6), _at(6, 11)), method="REQUEST",
        ))
        _run(
            client,
            _intake, migrated_db, person, new_key, new_uid, method="REQUEST", status="unlinked",
        )
        _as(client, person)

        items = {item["uid"]: item for item in _listed(client)["items"]}

        assert set(items) == {moved_uid, cancelled_uid, new_uid}
        change = items[moved_uid]
        assert (change["kind"], change["method"], change["object_id"]) == (
            "pending_review", "REQUEST", str(moved),
        )
        assert datetime.fromisoformat(change["start"]) == _at(3, 14)
        assert datetime.fromisoformat(change["old_start"]) == _at(3)
        assert change["from_addr"] == "anna@example.com"
        assert change["item"] == f"mail:{person.account_id}:{moved_key}"
        cancellation = items[cancelled_uid]
        assert (cancellation["kind"], cancellation["method"]) == ("pending_review", "CANCEL")
        assert cancellation["overlaps"] == []
        unfiled = items[new_uid]
        assert (unfiled["kind"], unfiled["status"], unfiled["message_id"]) == (
            "unfiled", "unlinked", str(new_message),
        )
        assert unfiled["object_id"] is None


class TestHeldChanges:
    """An organizer's change or cancellation held for the person stands for
    the invitation it changes: listed and counted once, as the held change,
    and the old state cannot be answered until it is applied."""

    @staticmethod
    def _held(
        client: TestClient, db: DatabaseConnection, person: Person, uid: str,
        object_id: uuid.UUID, method: str, start: datetime, *,
        recurrence_id: datetime | None = None, folder: str = "inbox",
    ) -> None:
        """A change (moved four hours on) or cancellation of the event at
        `start`, mailed with SEQUENCE 1 and held for review."""
        moved = timedelta(hours=4) if method == "REQUEST" else timedelta()
        _message, key = _run(client, _mail, db, person, _calendar_text(
            _vevent(
                uid, start + moved, start + moved + timedelta(hours=1), sequence=1,
                partstat=None if method == "CANCEL" else "NEEDS-ACTION",
                recurrence_id=recurrence_id,
            ),
            method=method,
        ), folder=folder)
        _run(
            client, _intake, db, person, key, uid, method=method, status="pending_review",
            object_id=object_id, sequence=1,
            recurrence_id=recurrence_id.strftime(_STAMP) if recurrence_id else None,
        )

    def _seed(
        self, client: TestClient, db: DatabaseConnection,
    ) -> tuple[Person, dict[str, tuple[str, uuid.UUID]]]:
        """Invitations not answered yet: one cancelled and one changed by
        mail, one cancelled by a mail that came in as spam, a weekly series
        whose occurrence in a week is cancelled, and one nothing happened
        to. Each name -> (uid, object id)."""
        person = _run(client, _person, db)
        _run(client, _calendar, db, person, "Work")
        events: dict[str, tuple[str, uuid.UUID]] = {}
        for name, days in (("cancelled", 2), ("changed", 3), ("spam", 4), ("untouched", 5)):
            uid = _new_uid()
            events[name] = (uid, _run(client, _store, db, person, "Work", _calendar_text(
                _vevent(uid, _at(days), _at(days, 11)),
            )))
        uid = _new_uid()
        events["series"] = (uid, _run(client, _store, db, person, "Work", _calendar_text(
            _vevent(uid, _at(-13), _at(-13, 11), rrule="FREQ=WEEKLY"),
        )))
        self._held(client, db, person, *events["cancelled"], "CANCEL", _at(2))
        self._held(client, db, person, *events["changed"], "REQUEST", _at(3))
        self._held(client, db, person, *events["spam"], "CANCEL", _at(4), folder="junk")
        self._held(
            client, db, person, *events["series"], "CANCEL", _at(8), recurrence_id=_at(8),
        )
        return person, events

    def test_a_held_change_or_cancellation_is_listed_and_counted_once_as_itself(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        person, events = self._seed(client, migrated_db)
        _as(client, person)

        body = _listed(client)

        kinds: dict[str, list[tuple[str, str | None]]] = {}
        for item in body["items"]:
            kinds.setdefault(item["uid"], []).append((item["kind"], item["recurrence_id"]))
        uid = {name: event[0] for name, event in events.items()}
        assert kinds[uid["cancelled"]] == [("pending_review", None)]
        assert kinds[uid["changed"]] == [("pending_review", None)]
        # A cancellation from spam holds nothing: the invitation still waits.
        assert sorted(kinds[uid["spam"]]) == [("needs_answer", None), ("pending_review", None)]
        # Another occurrence's cancellation leaves the series' next one waiting.
        assert sorted(kinds[uid["series"]]) == [
            ("needs_answer", _at(1).strftime(_STAMP)), ("pending_review", _at(8).strftime(_STAMP)),
        ]
        assert kinds[uid["untouched"]] == [("needs_answer", None)]
        assert body["count"] == 6
        assert client.get("/calendar/invitations/count").json() == {"count": 6}

    def test_an_answer_to_what_a_held_mail_changes_is_refused_and_writes_nothing(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        person, events = self._seed(client, migrated_db)
        _as(client, person)

        def answer(name: str, recurrence_id: datetime | None = None) -> Any:
            return client.post(f"/calendar/events/{events[name][1]}/respond", json={
                "identity_id": str(person.identity_id), "partstat": "accepted",
                "send_reply": False,
                "recurrence_id": recurrence_id.strftime(_STAMP) if recurrence_id else None,
            })

        cancelled = answer("cancelled")
        changed = answer("changed")
        cancelled_occurrence = answer("series", _at(8))
        whole_series = answer("series")
        untouched = answer("untouched")

        assert (cancelled.status_code, changed.status_code) == (409, 409)
        assert "cancelled" in cancelled.json()["detail"]
        assert "changed" in changed.json()["detail"]
        assert cancelled_occurrence.status_code == 409, cancelled_occurrence.text
        assert whole_series.status_code == 200, whole_series.text
        assert untouched.status_code == 200, untouched.text
        stored = client.get(f"/calendar/events/{events['cancelled'][1]}")
        assert stored.json()["partstat"] == "needs-action"


class TestWhatIsRead:
    """Every count reads the invitation mails that may still wait, so a mail
    whose own event has ended stops being read: an invitation in no calendar
    never expires otherwise, and the count would read every one ever received."""

    @staticmethod
    def _unfiled(
        client: TestClient, db: DatabaseConnection, person: Person, event: str, *,
        ends_at: datetime | None,
    ) -> tuple[str, uuid.UUID, uuid.UUID]:
        """An invitation in no calendar received two years ago: (uid, message
        id, intake row id). `event` is a VEVENT for the uid, `{uid}` in it."""
        uid = _new_uid()
        message, key = _run(
            client, _mail, db, person, _calendar_text(event.format(uid=uid), method="REQUEST"),
        )
        intake = _run(
            client, _intake, db, person, key, uid, method="REQUEST", status="unlinked",
            ends_at=ends_at, received=datetime.now(UTC) - timedelta(days=730),
        )
        return uid, message, intake

    @staticmethod
    async def _ends_at(db: DatabaseConnection, intake_id: uuid.UUID) -> datetime | None:
        async with db.session() as session:
            value: datetime | None = await session.scalar(
                text("SELECT ends_at FROM calendar_intake WHERE id = :id"), {"id": intake_id},
            )
        return value

    def _seed(
        self, client: TestClient, db: DatabaseConnection,
    ) -> tuple[Person, dict[str, tuple[str, uuid.UUID, uuid.UUID]]]:
        person = _run(client, _person, db)
        _run(client, _calendar, db, person, "Work")
        mails = {
            "ended": self._unfiled(
                client, db, person, _vevent("{uid}", _at(-30), _at(-30, 11)),
                ends_at=_at(-30, 11),
            ),
            "ended, from before its end was recorded": self._unfiled(
                client, db, person, _vevent("{uid}", _at(-20), _at(-20, 11)), ends_at=None,
            ),
            "ahead": self._unfiled(
                client, db, person, _vevent("{uid}", _at(40), _at(40, 11)),
                ends_at=_at(40, 11),
            ),
            "a series still running": self._unfiled(
                client, db, person,
                _vevent("{uid}", _at(-700), _at(-700, 11), rrule="FREQ=WEEKLY"), ends_at=None,
            ),
        }
        return person, mails

    def test_a_mail_whose_event_ended_is_not_read_and_one_whose_event_is_ahead_waits(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        person, mails = self._seed(client, migrated_db)
        _as(client, person)
        read: list[uuid.UUID] = []
        original = CalendarIntakeHandler.find_calendar_attachments

        async def recording(
            handler: CalendarIntakeHandler, message_ids: list[uuid.UUID],
        ) -> dict[uuid.UUID, str]:
            read.extend(message_ids)
            return await original(handler, message_ids)

        with patch.object(CalendarIntakeHandler, "find_calendar_attachments", recording):
            first = _listed(client)
            first_read = set(read)
            read.clear()
            second = _listed(client)

        waiting = {mails["ahead"][0], mails["a series still running"][0]}
        for body in (first, second):
            assert {item["uid"] for item in body["items"]} == waiting
            assert body["count"] == len(body["items"])
        assert client.get("/calendar/invitations/count").json()["count"] == len(waiting)
        message = {what: mail[1] for what, mail in mails.items()}
        assert message["ended"] not in first_read
        assert message["ended, from before its end was recorded"] in first_read
        assert set(read) == {message["ahead"], message["a series still running"]}
        _, _, legacy = mails["ended, from before its end was recorded"]
        assert _run(client, self._ends_at, migrated_db, legacy) == _at(-20, 11)
        _, _, series = mails["a series still running"]
        assert _run(client, self._ends_at, migrated_db, series) is None

    def test_a_failed_record_of_when_a_mail_ends_leaves_the_list_as_it_is(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        person, mails = self._seed(client, migrated_db)
        _as(client, person)

        with patch.object(
            CalendarIntakeRepository, "record_ends_at", side_effect=RuntimeError("database gone"),
        ):
            body = _listed(client)

        assert {item["uid"] for item in body["items"]} == {
            mails["ahead"][0], mails["a series still running"][0],
        }
        _, _, legacy = mails["ended, from before its end was recorded"]
        assert _run(client, self._ends_at, migrated_db, legacy) is None


class TestNotNow:
    def test_not_now_holds_for_the_person_comes_back_and_is_announced(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        person = _run(client, _person, migrated_db)
        _run(client, _calendar, migrated_db, person, "Work")
        first = _run(client, _store, migrated_db, person, "Work", _calendar_text(
            _vevent(_new_uid(), _at(2), _at(2, 11)),
        ))
        _run(client, _store, migrated_db, person, "Work", _calendar_text(
            _vevent(_new_uid(), _at(3), _at(3, 11)),
        ))
        ring = EventRing()
        init_event_ring(ring)
        _as(client, person)
        try:
            aside = client.post(
                "/calendar/invitations/set-aside",
                json={"items": [f"event:{first}"], "set_aside": True},
            )
            listed = _listed(client)
            counted = client.get("/calendar/invitations/count")
            back = client.post(
                "/calendar/invitations/set-aside",
                json={"items": [f"event:{first}"], "set_aside": False},
            )
            announced = _run(client, ring.replay_from, 0, [str(person.user_id)])
        finally:
            init_event_ring(None)  # type: ignore[arg-type]

        assert aside.status_code == 200, aside.text
        assert aside.json() == {"count": 1}
        flagged = {i["object_id"]: i["set_aside"] for i in listed["items"]}
        assert flagged[str(first)] is True and list(flagged.values()).count(False) == 1
        assert listed["count"] == 1
        assert counted.json() == {"count": 1}
        assert back.json() == {"count": 2}
        assert [(e["event_type"], e["data"]) for e in announced] == [
            ("calendar.invitations", {"count": 1}), ("calendar.invitations", {"count": 2}),
        ]

    def test_an_invitation_whose_mail_came_in_as_spam_is_listed_and_not_counted(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        person = _run(client, _person, migrated_db)
        _run(client, _calendar, migrated_db, person, "Work")
        uid = _new_uid()
        invitation = _calendar_text(_vevent(uid, _at(2), _at(2, 11)))
        object_id = _run(client, _store, migrated_db, person, "Work", invitation)
        message_id, msg_key = _run(
            client,
            _mail, migrated_db, person, invitation, folder="junk",
        )
        _run(
            client,
            _intake, migrated_db, person, msg_key, uid,
            method="REQUEST", status="imported", object_id=object_id,
        )
        _as(client, person)

        body = _listed(client)

        [item] = body["items"]
        assert (item["object_id"], item["message_id"], item["from_spam"]) == (
            str(object_id), str(message_id), True,
        )
        assert body["count"] == 0
        assert client.get("/calendar/invitations/count").json() == {"count": 0}

    def test_another_persons_invitations_never_reach_the_list_or_not_now(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        mine = _run(client, _person, migrated_db)
        theirs = _run(client, _person, migrated_db)
        for person in (mine, theirs):
            _run(client, _calendar, migrated_db, person, "Work")
        their_event = _run(client, _store, migrated_db, theirs, "Work", _calendar_text(
            _vevent(_new_uid(), _at(2), _at(2, 11)),
        ))
        mail_uid = _new_uid()
        _message, their_key = _run(client, _mail, migrated_db, theirs, _calendar_text(
            _vevent(mail_uid, _at(3), _at(3, 11)), method="REQUEST",
        ))
        _run(
            client,
            _intake, migrated_db, theirs, their_key, mail_uid,
            method="REQUEST", status="unlinked",
        )
        _as(client, theirs)
        assert len(_listed(client)["items"]) == 2

        _as(client, mine)
        listed = _listed(client)
        refused = [
            client.post(
                "/calendar/invitations/set-aside", json={"items": [item], "set_aside": True},
            ).status_code
            for item in (f"event:{their_event}", f"mail:{theirs.account_id}:{their_key}")
        ]

        assert listed == {"items": [], "count": 0}
        assert refused == [403, 403]


class TestOverlaps:
    def test_an_open_answer_shows_what_it_overlaps_wherever_it_is_decided(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        person = _run(client, _person, migrated_db)
        _run(client, _calendar, migrated_db, person, "Work")
        _run(client, _calendar, migrated_db, person, "Personal", linked=False)
        _run(client, _calendar, migrated_db, person, "Hidden", linked=False, visible=False)
        start, end = _at(2), _at(2, 11)
        invitation = _run(client, _store, migrated_db, person, "Work", _calendar_text(
            _vevent(_new_uid(), start, end),
        ))
        half_past = timedelta(minutes=30)
        dentist = _run(client, _store, migrated_db, person, "Personal", _calendar_text(
            _vevent(_new_uid(), start + half_past, end + half_past, partstat=None,
                    summary="Dentist"),
        ))
        _run(client, _store, migrated_db, person, "Hidden", _calendar_text(
            _vevent(_new_uid(), start, end, partstat=None, summary="Hidden"),
        ))
        _run(client, _store, migrated_db, person, "Personal", _calendar_text(
            _vevent(_new_uid(), start, end, partstat=None, summary="Free",
                    extra="TRANSP:TRANSPARENT"),
        ))
        unfiled_message, _key = _run(
            client,
            _mail, migrated_db, person,
            _calendar_text(_vevent(_new_uid(), start, end, summary="Offsite"), method="REQUEST"),
        )
        _as(client, person)

        items = {i["summary"]: i for i in _listed(client)["items"]}
        day = client.get("/calendar/events", params={
            "start": start.date().isoformat(),
            "end": (start + timedelta(days=1)).date().isoformat(),
        })
        instances = {e["summary"]: e for e in day.json()["events"]}
        single = client.get(f"/calendar/events/{invitation}")
        per_mail = client.get(f"/calendar/invitations/{unfiled_message}")

        expected = [(
            str(dentist), None, "Dentist", start + half_past, end + half_past,
            str(person.calendars["Personal"]),
        )]
        assert _read(items["Kickoff"]["overlaps"]) == expected
        assert _read(instances["Kickoff"]["overlaps"]) == expected
        assert instances["Dentist"]["overlaps"] is None
        assert _read(single.json()["overlaps"]) == expected
        assert per_mail.status_code == 200, per_mail.text
        assert {o["summary"] for o in per_mail.json()["overlaps"]} == {"Dentist", "Kickoff"}


def _read(found: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    """Overlaps as comparable tuples, times parsed."""
    return [
        (
            o["object_id"], o["recurrence_id"], o["summary"],
            datetime.fromisoformat(o["start"]), datetime.fromisoformat(o["end"]),
            o["calendar_id"],
        )
        for o in found
    ]
