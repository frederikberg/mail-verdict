"""The calendar tools name the strictest kind that applies (guests make an
event scheduling, a delete is a delete), say old and new for an edit, refuse
what is read-only or not the caller's, and take back only an event that is
still as it was created."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

import mail_verdict.database  # noqa: F401 -- the auth/database import cycle resolves from this side
from mail_verdict.api.schemas import EventAttendeeOut, EventInstanceOut
from mail_verdict.assistant.tools import calendar
from mail_verdict.assistant.tools.common import NOT_FOUND, ToolRefusal, refusing, when_text
from mail_verdict.auth.scope import ScopeDenied
from tests.helpers.assistant_tools import context

CAL = uuid.uuid4()
SHARED = uuid.uuid4()
READ_ONLY = uuid.uuid4()
IDENTITY = uuid.uuid4()


def instance(**kwargs: Any) -> EventInstanceOut:
    values: dict[str, Any] = {
        "object_id": uuid.uuid4(), "recurrence_id": None, "calendar_id": CAL, "uid": "u1",
        "summary": "Dentist", "dtstart": datetime(2026, 12, 17, 13, 0, tzinfo=timezone.utc),
        "dtend": datetime(2026, 12, 17, 14, 0, tzinfo=timezone.utc), "tz": "Europe/Berlin",
        "all_day": False, "location": None, "description": None, "status": "confirmed",
        "sequence": 0, "rrule": None, "organizer": None, "attendees": [], "partstat": None,
        "is_recurring": False, "is_exception": False, "pending": False, "sync_error": None,
        "own_reply": None, "source_message_id": None, "read_only": False, "reminders": [],
        "transparency": "opaque",
    }
    return EventInstanceOut(**{**values, **kwargs})


def calendars() -> dict[uuid.UUID, Any]:
    def make(name: str, **kwargs: Any) -> Any:
        values = {
            "display_name": name, "read_only": False, "holds_events": True,
            "identity_id": IDENTITY, "color": "#3b82f6", "color_override": None,
        }
        return SimpleNamespace(**{**values, **kwargs})

    return {
        CAL: make("Personal"), SHARED: make("Family", identity_id=None),
        READ_ONLY: make("Holidays", read_only=True),
    }


@pytest.fixture()
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"event": instance(), "calls": []}

    async def cals(ctx: Any) -> dict[uuid.UUID, Any]:
        return calendars()

    async def event(ctx: Any, event_id: str, recurrence_id: str | None = None) -> Any:
        return state["event"]

    async def create(request: Any, scope: Any) -> Any:
        state["calls"].append(("create", request))
        made = instance(
            calendar_id=request.calendar_id, summary=request.summary,
            attendees=[guest(a.email) for a in request.attendees or []],
        )
        state["event"] = made  # what a later read finds
        return made

    async def delete(event_id: Any, request: Any, scope: Any) -> None:
        state["calls"].append(("delete", event_id))

    async def organiser(ctx: Any, event: Any) -> bool:
        return True

    monkeypatch.setattr(calendar, "_calendars", cals)
    monkeypatch.setattr(calendar, "_event", event)
    monkeypatch.setattr(calendar, "create_event", create)
    monkeypatch.setattr(calendar, "delete_event", delete)
    monkeypatch.setattr(calendar, "_is_organiser", organiser)
    return state


def create_args(**kwargs: Any) -> calendar.CreateEventArgs:
    values: dict[str, Any] = {
        "calendar_id": str(CAL), "summary": "Dentist", "start": "2026-12-17T14:00:00",
    }
    return calendar.CreateEventArgs(**{**values, **kwargs})


def guest(email: str) -> EventAttendeeOut:
    return EventAttendeeOut(email=email, cn=None, partstat="needs-action", role="req-participant")


@pytest.mark.asyncio
async def test_an_event_without_guests_is_a_plain_create_and_the_sentence_gives_the_local_time(
    world: dict[str, Any],
) -> None:
    plan = await calendar._plan_create(context(), create_args())
    assert plan.kind == "event.create"
    assert plan.warnings == []
    assert plan.changes[0].sentence == "Add “Dentist” on Thu 17 Dec 2026, 14:00-15:00 to Personal"


@pytest.mark.asyncio
async def test_an_event_with_guests_is_scheduling_and_says_who_is_mailed(
    world: dict[str, Any],
) -> None:
    plan = await calendar._plan_create(context(), create_args(guests=["anna@example.org"]))
    assert plan.kind == "event.scheduling"
    assert [w.code for w in plan.warnings] == ["guests_notified"]
    assert "anna@example.org" in plan.warnings[0].text


@pytest.mark.asyncio
async def test_an_invitation_shows_the_location_description_and_repeat_its_guests_get(
    world: dict[str, Any],
) -> None:
    plan = await calendar._plan_create(context(), create_args(
        guests=["anna@example.org"], location="Pontstraße 12", description="Bring the forms",
        rrule="FREQ=WEEKLY;COUNT=6",
    ))
    shown = {c.label: c.after for c in plan.changes[0].changes}
    assert shown == {
        "Location": "Pontstraße 12", "Description": "Bring the forms",
        "Repeats": "FREQ=WEEKLY;COUNT=6",
    }

    world["event"] = instance(attendees=[guest("anna@example.org")])
    update = await calendar._plan_update(context(), calendar.UpdateEventArgs(
        event_id=str(uuid.uuid4()), description="Bring the forms", rrule="FREQ=WEEKLY;COUNT=6",
    ))
    assert {c.label: c.after for c in update.changes[0].changes} == {
        "Description": "Bring the forms", "Repeats": "FREQ=WEEKLY;COUNT=6",
    }


@pytest.mark.asyncio
async def test_creating_where_nothing_can_be_written_or_invited_is_refused(
    world: dict[str, Any],
) -> None:
    with pytest.raises(ToolRefusal, match="cannot be written to"):
        await calendar._plan_create(context(), create_args(calendar_id=str(READ_ONLY)))
    with pytest.raises(ToolRefusal, match="no sending address"):
        await calendar._plan_create(
            context(), create_args(calendar_id=str(SHARED), guests=["anna@example.org"]),
        )
    with pytest.raises(ToolRefusal, match=NOT_FOUND):
        await calendar._plan_create(context(), create_args(calendar_id=str(uuid.uuid4())))


@pytest.mark.asyncio
async def test_a_foreign_event_reads_as_one_that_does_not_exist() -> None:
    with pytest.raises(ToolRefusal) as refused, refusing():
        raise ScopeDenied()
    assert str(refused.value) == NOT_FOUND
    with pytest.raises(ToolRefusal) as missing, refusing():
        raise HTTPException(status_code=404, detail="Event not found")
    assert str(missing.value) == NOT_FOUND


@pytest.mark.asyncio
async def test_a_delete_is_a_delete_and_a_delete_with_guests_is_scheduling(
    world: dict[str, Any],
) -> None:
    args = calendar.DeleteEventArgs(event_id=str(uuid.uuid4()))
    plain = await calendar._plan_delete(context(), args)
    assert plain.kind == "event.delete"
    assert plain.changes[0].sentence == "Delete “Dentist” (Thu 17 Dec 2026, 14:00-15:00)"

    world["event"] = instance(attendees=[guest("anna@example.org")])
    with_guests = await calendar._plan_delete(context(), args)
    assert with_guests.kind == "event.scheduling"
    assert with_guests.warnings[0].level == "danger"


@pytest.mark.asyncio
async def test_an_edit_shows_only_what_changes_old_and_new(world: dict[str, Any]) -> None:
    args = calendar.UpdateEventArgs(
        event_id=str(uuid.uuid4()), start="2026-12-18T10:00:00", location="Main St",
        summary="Dentist",
    )
    plan = await calendar._plan_update(context(), args)
    assert plan.kind == "event.update"
    changes = {c.label: (c.before, c.after) for c in plan.changes[0].changes}
    assert set(changes) == {"Time", "Location"}
    assert changes["Time"] == (
        "Thu 17 Dec 2026, 14:00-15:00", "Fri 18 Dec 2026, 10:00-11:00",
    )
    assert changes["Location"] == (None, "Main St")

    world["event"] = instance(attendees=[guest("anna@example.org")])
    assert (await calendar._plan_update(context(), args)).kind == "event.scheduling"


@pytest.mark.asyncio
async def test_an_edit_does_nothing_when_the_event_changed_after_it_was_shown(
    world: dict[str, Any],
) -> None:
    args = calendar.UpdateEventArgs(event_id=str(uuid.uuid4()), location="Main St")
    plan = await calendar._plan_update(context(), args)
    world["event"] = instance(sequence=1, object_id=world["event"].object_id)
    result = await calendar._run_update(context(), args, plan.guard)
    assert result.is_error is True
    assert "changed meanwhile" in (result.receipts[0].error or "")
    assert [c for c, _ in world["calls"]] == []


@pytest.mark.asyncio
async def test_a_created_event_can_be_taken_back_only_while_unchanged_and_without_guests(
    world: dict[str, Any],
) -> None:
    created = await calendar._run_create(context(), create_args(), None)
    undo = created.receipts[0].undo
    assert undo is not None

    made = world["event"]
    world["event"] = made.model_copy(update={"sequence": made.sequence + 1})
    assert await calendar._undo_create(context(), undo) is False
    assert [c for c, _ in world["calls"]] == ["create"]

    world["event"] = made
    assert await calendar._undo_create(context(), undo) is True
    assert [c for c, _ in world["calls"]] == ["create", "delete"]

    invited = await calendar._run_create(context(), create_args(guests=["anna@example.org"]), None)
    assert invited.receipts[0].undo is None


def test_an_all_day_span_ends_on_its_last_day_not_the_day_after() -> None:
    start = datetime(2026, 10, 17, tzinfo=timezone.utc)
    end = datetime(2026, 10, 19, tzinfo=timezone.utc)
    assert when_text(start, end, True, None) == "Sat 17 to Sun 18 Oct 2026"
    assert when_text(start, datetime(2026, 10, 18, tzinfo=timezone.utc), True, None) == (
        "Sat 17 Oct 2026"
    )
