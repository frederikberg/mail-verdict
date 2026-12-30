"""
Calendar UI actions against a real Radicale server -- the event editor's own
edit path, which the API and e2e layers do not exercise since neither drives
the actual form. Every action here goes through a control a person clicks,
and the assertion that an edit landed reads the real server back through
api_client, never a mock.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin

import httpx
import pytest
from playwright.sync_api import Browser, Page, expect

from tests.e2e.helpers import (
    unique_email,
    wait_for,
    wait_for_dav_account_active,
    wait_for_dav_collection,
    wait_for_event_synced,
    wait_for_mailpit_message,
)
from tests.setup.dav_helpers import create_calendar, discover, put_object
from tests.ui.helpers import (
    center_in_grid_viewport,
    drag_by_pixels,
    event_chip,
    event_occurrence_chip,
    stored,
    wait_for_account_active,
)

from tests.setup.containers import (  # isort: skip
    DOVECOT_ALIAS,
    DOVECOT_IMAP_PORT,
    DOVECOT_PASSWORD,
    MAILPIT_ALIAS,
    MAILPIT_SMTP_PORT,
    RADICALE_ALIAS,
    RADICALE_PORT,
)

# Mirrors HOUR_HEIGHT in ui/src/components/calendar/time-grid.tsx -- the
# pixel math for a pointer drag in the time grid has no other source of
# truth to read it from.
_HOUR_HEIGHT_PX = 56


def _three_consecutive_weeks() -> tuple[datetime, datetime, datetime]:
    """Three Mondays (midnight UTC), far enough out to be clear of any
    other test's own events: the first two share a calendar month, and
    the third crosses into the next one -- covering both shapes
    useEventsForRange has to get right stepping through them."""
    now = datetime.now(timezone.utc)
    monday = (now - timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0,
    )
    week1 = monday + timedelta(weeks=30)
    while True:
        week2 = week1 + timedelta(weeks=1)
        week3 = week2 + timedelta(weeks=1)
        if (
            (week1.year, week1.month) == (week2.year, week2.month)
            and (week2.year, week2.month) != (week3.year, week3.month)
        ):
            return week1, week2, week3
        week1 += timedelta(weeks=1)


def _two_consecutive_days() -> tuple[datetime, datetime]:
    """Two adjacent days sharing a calendar month, far enough out to be
    clear of any other test's own events. Unlike the week view, a single
    day's own range can never touch two month chunks at once, so the
    deps-array-length failure mode does not apply here -- what a day-view
    Next has to get right is the other one: recomputing at all when the
    month chunk's own data hasn't changed underneath it, only the day
    being filtered to has."""
    day1 = (datetime.now(timezone.utc) + timedelta(weeks=45)).replace(
        hour=0, minute=0, second=0, microsecond=0,
    )
    while True:
        day2 = day1 + timedelta(days=1)
        if (day1.year, day1.month) == (day2.year, day2.month):
            return day1, day2
        day1 += timedelta(days=1)


# A page load plus the first event fetch is a waterfall of requests behind a
# few hundred KB of script, and on a busy host it takes tens of seconds; the
# tests that open the calendar from cold wait this long for what they need
# (the event's chip), not for the load event.
_BOOT_MS = 120_000


def _weekday(event: dict[str, Any]) -> str:
    """The day the repeat presets are named for."""
    return datetime.fromisoformat(event["dtstart"]).strftime("%A")


def _agenda_event_times(days_ahead: int) -> dict[str, str]:
    """dtstart and dtend of a one-hour event at 10:00 UTC `days_ahead` days
    from today: always inside the Agenda's window, which starts today, and
    clear of the events other tests put on today itself."""
    start = datetime.now(timezone.utc).replace(
        hour=10, minute=0, second=0, microsecond=0,
    ) + timedelta(days=days_ahead)
    return {"dtstart": start.isoformat(), "dtend": (start + timedelta(hours=1)).isoformat()}


def _a_summer_day() -> datetime:
    """The next 10 July: Berlin is two hours ahead of UTC then."""
    now = datetime.now(timezone.utc)
    return now.replace(year=now.year + (now.month >= 7), month=7, day=10)


def _a_day(days_ahead: int) -> datetime:
    """10:00 UTC on a day of this month, `days_ahead` from today or, late in the
    month, as many before it: always inside the month the month view opens on."""
    start = datetime.now(timezone.utc).replace(hour=10, minute=0, second=0, microsecond=0)
    ahead = start + timedelta(days=days_ahead)
    return ahead if ahead.month == start.month else start - timedelta(days=days_ahead)


def _put_hour_event(
    dav_client: httpx.Client, calendar_url: str, dtstart: datetime, label: str,
) -> str:
    """PUTs a one-hour VEVENT directly on the DAV server and returns its
    (unique) summary."""
    uid = str(uuid.uuid4())
    summary = f"{label} {uuid.uuid4()}"
    dtend = dtstart + timedelta(hours=1)
    now = datetime.now(timezone.utc)
    fmt = "%Y%m%dT%H%M%SZ"
    ics = (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//mail-verdict-test//EN\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        f"DTSTAMP:{now.strftime(fmt)}\r\n"
        f"DTSTART:{dtstart.strftime(fmt)}\r\n"
        f"DTEND:{dtend.strftime(fmt)}\r\n"
        f"SUMMARY:{summary}\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    put_object(dav_client, f"{calendar_url}{uid}.ics", ics, "text/calendar; charset=utf-8")
    return summary


def _recipients(message: dict[str, Any]) -> set[str]:
    """The lower-cased To addresses of a Mailpit message summary."""
    return {to["Address"].lower() for to in message["To"]}


def _mailpit_subjects(mailpit_http_url: str) -> list[str]:
    resp = httpx.get(f"{mailpit_http_url}/api/v1/messages", params={"limit": 1000}, timeout=5.0)
    assert resp.status_code == 200, resp.text
    return [m["Subject"] for m in resp.json()["messages"]]


def _wait_for_summary_in_month(
    api_client: httpx.Client, calendar_collection: dict[str, Any], month: str, summary: str,
) -> dict[str, Any]:
    def _check() -> dict[str, Any] | None:
        listed = api_client.get(
            "/api/calendar/events", params={"month": month, "calendars": calendar_collection["id"]},
        ).json()["events"]
        return next((e for e in listed if e["summary"] == summary), None)

    return wait_for(_check, description=f"Event {summary!r} synced")


@pytest.fixture(scope="module")
def radicale_base_url(radicale_endpoint: tuple[str, int]) -> str:
    host, port = radicale_endpoint
    return f"http://{host}:{port}/"


@pytest.fixture(scope="module")
def ui_calendar_owner(radicale_base_url: str) -> str:
    """A calendar on the real Radicale server, owned by a fresh principal --
    the dav_account below points at it. Returns the username."""
    username = f"cal-{uuid.uuid4().hex[:8]}"
    with httpx.Client(auth=(username, "unused"), timeout=10.0) as client:
        principal = discover(client, radicale_base_url)
        create_calendar(client, principal, "work", "Work")
    return username


@pytest.fixture(scope="module")
def dav_account(api_client: httpx.Client, ui_calendar_owner: str) -> dict[str, Any]:
    resp = api_client.post(
        "/api/dav-accounts",
        json={
            "name": f"Radicale-{uuid.uuid4().hex[:8]}",
            "discovery_url": f"http://{RADICALE_ALIAS}:{RADICALE_PORT}/",
            "username": ui_calendar_owner,
            "password": "unused",
        },
    )
    assert resp.status_code == 201, resp.text
    account = resp.json()
    wait_for_dav_account_active(api_client, account["id"])
    return account


@pytest.fixture(scope="module")
def calendar_collection(api_client: httpx.Client, dav_account: dict[str, Any]) -> dict[str, Any]:
    return wait_for_dav_collection(api_client, dav_account["id"], "Work")



@pytest.fixture(scope="module")
def organizer_identity(
    api_client: httpx.Client,
    dovecot_endpoint: tuple[str, int, int],
    calendar_collection: dict[str, Any],
) -> dict[str, Any]:
    """A real mail identity, linked to the shared calendar as its
    organiser -- an event created there with attendees is organised under
    this identity's own address, and deleting or editing it goes out over
    this identity's outbox."""
    _host, _imap_port, _lmtp_port = dovecot_endpoint
    email = unique_email("organizer")

    resp = api_client.post(
        "/api/accounts",
        json={
            "name": email,
            "imap_host": DOVECOT_ALIAS,
            "imap_port": DOVECOT_IMAP_PORT,
            "imap_user": email,
            "imap_password": DOVECOT_PASSWORD,
            "smtp_host": MAILPIT_ALIAS,
            "smtp_port": MAILPIT_SMTP_PORT,
            "smtp_user": email,
            "smtp_password": "unused",  # Mailpit accepts any SMTP AUTH credentials
        },
    )
    assert resp.status_code == 201, resp.text
    account = resp.json()
    wait_for_account_active(api_client, account["id"])

    resp = api_client.post("/api/identities", json={"account_id": account["id"], "address": email})
    assert resp.status_code == 201, resp.text
    identity = resp.json()

    resp = api_client.patch(
        f"/api/calendars/{calendar_collection['id']}", json={"identity_id": identity["id"]},
    )
    assert resp.status_code == 200, resp.text

    identity["email"] = email
    return identity


class TestCalendarUi:
    """Shares one DAV account and its one synced calendar."""

    def test_renaming_an_event_from_the_editor_succeeds(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: the editor always sent an attendees
        array on every update, and the backend refuses any attendees value
        outright -- so this rename returned 422 before the editor stopped
        sending the field it cannot change anyway. Named to avoid the word
        "edit" in the event summary, which would otherwise collide with the
        Edit button's own accessible name under substring matching."""
        original_summary = f"Standup {uuid.uuid4()}"
        resp = api_client.post(
            "/api/calendar/events",
            json={
                "calendar_id": calendar_collection["id"],
                "summary": original_summary,
                **_agenda_event_times(4),
            },
        )
        assert resp.status_code == 201, resp.text
        created = wait_for_event_synced(api_client, resp.json()["object_id"])

        new_summary = f"Renamed {uuid.uuid4()}"

        page.goto(f"{app_server}/calendar")
        page.get_by_role("tab", name="Agenda").click()
        chip = event_chip(page, created["object_id"])
        expect(chip).to_be_visible(timeout=15_000)
        chip.click()

        page.get_by_role("button", name="Edit", exact=True).click()
        title_input = page.get_by_label("Title")
        expect(title_input).to_be_visible(timeout=15_000)
        title_input.fill(new_summary)
        page.get_by_role("button", name="Save", exact=True).click()

        expect(page.get_by_text("Event updated")).to_be_visible(timeout=10_000)

        def _renamed() -> dict[str, Any] | None:
            detail = api_client.get(f"/api/calendar/events/{created['object_id']}").json()
            return detail if detail["summary"] == new_summary else None

        wait_for(_renamed, description="Renamed event synced back")

    def test_a_click_on_a_grid_chip_does_not_write(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: the drag hook committed a move on
        every pointerdown/pointerup pair, with no check that the release
        landed anywhere other than where the press started -- so a plain
        click in the day/week grid bumped the event's sequence and
        truncated its stored seconds, and would mail an "Updated:" notice
        to every guest of an organized event on every click."""
        summary = f"Grid click test {uuid.uuid4()}"
        dtstart = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
        resp = api_client.post(
            "/api/calendar/events",
            json={
                "calendar_id": calendar_collection["id"],
                "summary": summary,
                "dtstart": dtstart.isoformat(),
                "dtend": (dtstart + timedelta(hours=1)).isoformat(),
            },
        )
        assert resp.status_code == 201, resp.text
        created = wait_for_event_synced(api_client, resp.json()["object_id"])

        page.goto(f"{app_server}/calendar")
        chip = event_chip(page, created["object_id"])
        expect(chip).to_be_visible(timeout=15_000)
        chip.click()

        # A click still does something the user expects: it opens the
        # popover for the event that was clicked. Scoped to a paragraph --
        # the chip itself is a <span> carrying this same text.
        expect(page.get_by_role("paragraph").filter(has_text=summary)).to_be_visible(timeout=10_000)
        # ... and does not do the thing it must not: no toast, no write.
        page.wait_for_timeout(1_500)
        expect(page.get_by_text("Event moved")).not_to_be_visible()

        after = api_client.get(f"/api/calendar/events/{created['object_id']}").json()
        assert after["sequence"] == created["sequence"]
        assert after["dtstart"] == created["dtstart"]

    def test_dragging_one_occurrence_of_a_series_asks_which_scope(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: dragging one occurrence rewrote the
        whole series' DTSTART with no scope prompt -- every occurrence
        jumped to the dragged time and the one that was actually dragged
        disappeared from where it started."""
        summary = f"Grid series drag test {uuid.uuid4()}"
        dtstart = datetime.now(timezone.utc).replace(hour=9, minute=0, second=0, microsecond=0)
        # Three weeks of days, so the series is listed whole whichever
        # month its later occurrences fall in.
        days = {
            "start": dtstart.strftime("%Y-%m-%d"),
            "end": (dtstart + timedelta(days=21)).strftime("%Y-%m-%d"),
        }
        resp = api_client.post(
            "/api/calendar/events",
            json={
                "calendar_id": calendar_collection["id"],
                "summary": summary,
                "dtstart": dtstart.isoformat(),
                "dtend": (dtstart + timedelta(minutes=30)).isoformat(),
                "rrule": "FREQ=WEEKLY;COUNT=3",
            },
        )
        assert resp.status_code == 201, resp.text
        object_id = resp.json()["object_id"]
        wait_for_event_synced(api_client, object_id)

        def _three_occurrences() -> list[dict[str, Any]] | None:
            listed = api_client.get(
                "/api/calendar/events",
                params={**days, "calendars": calendar_collection["id"]},
            )
            assert listed.status_code == 200, listed.text
            matches = [e for e in listed.json()["events"] if e["summary"] == summary]
            return matches if len(matches) == 3 else None

        occurrences = wait_for(_three_occurrences, description="Three occurrences expanded")
        first, second, third = sorted(occurrences, key=lambda e: e["dtstart"])

        page.goto(f"{app_server}/calendar")
        chip = event_occurrence_chip(page, object_id, first["recurrence_id"])
        expect(chip).to_be_visible(timeout=15_000)
        center_in_grid_viewport(page, chip)
        box = chip.bounding_box()
        assert box is not None, "occurrence chip has no bounding box after centering it"
        start_x = box["x"] + box["width"] / 2
        start_y = box["y"] + box["height"] / 2

        drag_by_pixels(page, start_x, start_y, start_x, start_y + 3 * _HOUR_HEIGHT_PX)

        expect(page.get_by_text("Change recurring event")).to_be_visible(timeout=10_000)
        page.get_by_role("button", name=re.compile(r"^Only this event")).click()
        expect(page.get_by_text("Event moved")).to_be_visible(timeout=10_000)

        def _dragged_occurrence_moved() -> dict[str, Any] | None:
            listed = api_client.get(
                "/api/calendar/events",
                params={**days, "calendars": calendar_collection["id"]},
            ).json()["events"]
            current = next(
                (e for e in listed if e["object_id"] == object_id
                 and e["recurrence_id"] == first["recurrence_id"]),
                None,
            )
            return current if current and current["dtstart"] != first["dtstart"] else None

        moved = wait_for(_dragged_occurrence_moved, description="Dragged occurrence moved")
        assert moved["is_exception"] is True

        final = api_client.get(
            "/api/calendar/events", params={**days, "calendars": calendar_collection["id"]},
        ).json()["events"]
        remaining = {e["recurrence_id"]: e["dtstart"] for e in final if e["object_id"] == object_id}
        # The occurrence that was not touched must read exactly as the
        # series originally produced it -- proof the master's own DTSTART
        # and RRULE were left alone, not silently shifted along with the
        # one occurrence that was dragged.
        assert remaining[second["recurrence_id"]] == second["dtstart"]
        assert remaining[third["recurrence_id"]] == third["dtstart"]

    def test_create_by_drag_on_empty_grid_space_opens_the_editor(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: the grid surface compared the
        pointerdown target against its own div by strict identity, so a
        press on one of its hour-line children -- everywhere but the
        surface's own four edges -- never started a create-drag at all.
        And had it fired, it created an untitled event with no editor to
        fill in before it reached the server."""
        page.goto(f"{app_server}/calendar")
        # A week far enough out that no other test's events share it.
        next_button = page.get_by_role("button", name="Next", exact=True)
        for _ in range(4):
            next_button.click()

        page.evaluate(
            "document.querySelector('[data-testid=\"time-grid-scroll\"]').scrollTop = 0"
        )
        column = page.locator("[data-grid-surface]").first
        expect(column).to_be_visible(timeout=10_000)
        date_str = column.get_attribute("data-date")
        assert date_str is not None
        month = date_str[:7]

        before = api_client.get(
            "/api/calendar/events", params={"month": month, "calendars": calendar_collection["id"]},
        ).json()["events"]

        box = column.bounding_box()
        assert box is not None
        x = box["x"] + box["width"] / 2
        # 03:00 -- clear of the default 08:00 scroll-to-hour on a week that
        # isn't today's, comfortably inside the viewport once scrolled to 0.
        start_y = box["y"] + 3 * _HOUR_HEIGHT_PX
        drag_by_pixels(page, x, start_y, x, start_y + _HOUR_HEIGHT_PX / 2)

        # Nothing is created until Save -- the editor opens instead.
        title_input = page.get_by_label("Title")
        expect(title_input).to_be_visible(timeout=10_000)
        mid = api_client.get(
            "/api/calendar/events", params={"month": month, "calendars": calendar_collection["id"]},
        ).json()["events"]
        assert len(mid) == len(before)

        summary = f"Grid create-by-drag test {uuid.uuid4()}"
        title_input.fill(summary)
        page.get_by_role("button", name="Save", exact=True).click()
        expect(page.get_by_text("Event created")).to_be_visible(timeout=10_000)

        def _created() -> dict[str, Any] | None:
            listed = api_client.get(
                "/api/calendar/events",
                params={"month": month, "calendars": calendar_collection["id"]},
            ).json()["events"]
            return next((e for e in listed if e["summary"] == summary), None)

        wait_for(_created, description="Event created via the drag-opened editor")

    def test_create_by_drag_prefills_the_dragged_range_not_a_rounded_hour(
        self, page: Page, app_server: str, calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: the grid computed the real dragged
        start and length, then discarded both and passed only the bare date
        onward -- so the editor's default range rounded unconditionally to
        the next full hour with a fixed one-hour length regardless of what
        was actually dragged. A drag from 3am to 5am must open the editor
        at 3am to 5am, not 4am to 5am."""
        page.goto(f"{app_server}/calendar")
        next_button = page.get_by_role("button", name="Next", exact=True)
        for _ in range(5):
            next_button.click()

        page.evaluate(
            "document.querySelector('[data-testid=\"time-grid-scroll\"]').scrollTop = 0"
        )
        column = page.locator("[data-grid-surface]").first
        expect(column).to_be_visible(timeout=10_000)
        date_str = column.get_attribute("data-date")
        assert date_str is not None

        box = column.bounding_box()
        assert box is not None
        x = box["x"] + box["width"] / 2
        start_y = box["y"] + 3 * _HOUR_HEIGHT_PX
        drag_by_pixels(page, x, start_y, x, start_y + 2 * _HOUR_HEIGHT_PX)

        title_input = page.get_by_label("Title")
        expect(title_input).to_be_visible(timeout=10_000)

        starts_input = page.get_by_label("Starts", exact=True)
        ends_input = page.get_by_label("Ends", exact=True)
        expected_date = datetime.strptime(date_str, "%Y-%m-%d").strftime("%d.%m.%Y")
        assert starts_input.input_value() == f"{expected_date} 03:00"
        assert ends_input.input_value() == f"{expected_date} 05:00"

    def test_new_event_from_the_toolbar_defaults_to_the_next_full_hour(
        self, page: Page, app_server: str, calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: the toolbar's New event (no drag,
        so no dragged range) rounded to the next full hour *of the anchor
        date itself* -- which the URL sync sets at local midnight -- so
        it opened at 01:00 on whatever day the calendar was showing,
        rather than the next full hour from the actual current time."""
        page.goto(f"{app_server}/calendar")
        expect(page.get_by_role("checkbox", name="Work")).to_be_visible(timeout=15_000)

        now_hour = page.evaluate("new Date().getHours()")
        page.get_by_role("button", name="New event", exact=True).click()

        starts_input = page.get_by_label("Starts", exact=True)
        expect(starts_input).to_be_visible(timeout=10_000)
        value = starts_input.input_value()

        expected_hour = (now_hour + 1) % 24
        # A run straddling the hour boundary between reading now_hour and
        # the editor opening can legitimately land one hour later still.
        assert value.endswith(f"{expected_hour:02d}:00") or value.endswith(
            f"{(expected_hour + 1) % 24:02d}:00"
        ), f"expected the next full hour from ~{now_hour}:00, got {value!r}"

    def test_creating_a_timed_event_binds_the_browsers_own_timezone(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: the editor never sent `tz` on
        create, so a timed event lost its named zone regardless of what
        the API itself could do with one -- the API's own binding
        behaviour for a given zone (kept wall-clock reading, moved
        instant) is proven directly in
        TestCreateWithTimezone in the pg layer; this only has to show the
        editor actually sends the field at all. Pinning the browser to a
        specific zone via `browser_context_args`/the marker was tried and
        dropped: this app's SSR renders with the server's own (host) zone,
        so a client pinned to a different one hydrates mismatched
        (React error #418) and the toolbar's click handlers go missing --
        a real bug, but not one this row owns. Reading the browser's own
        zone back keeps the assertion meaningful without touching it."""
        summary = f"DST check {uuid.uuid4()}"
        day = _a_summer_day()

        page.goto(f"{app_server}/calendar")
        browser_tz = page.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")
        # The editor seeds its Calendar field from useCalendars() at the
        # moment it mounts and never re-reads it once that query resolves
        # later -- opening it before the sidebar's own calendar list has
        # loaded leaves Save permanently disabled.
        expect(page.get_by_role("checkbox", name="Work")).to_be_visible(timeout=15_000)

        page.get_by_role("button", name="New event").click()
        title_input = page.get_by_label("Title")
        expect(title_input).to_be_visible(timeout=15_000)
        title_input.fill(summary)

        starts_input = page.get_by_label("Starts", exact=True)
        ends_input = page.get_by_label("Ends", exact=True)
        starts_input.fill(f"{day:%d.%m.%Y} 10:00")
        starts_input.press("Enter")
        ends_input.fill(f"{day:%d.%m.%Y} 11:00")
        ends_input.press("Enter")

        page.get_by_role("button", name="Save", exact=True).click()
        expect(page.get_by_text("Event created")).to_be_visible(timeout=10_000)

        def _created() -> dict[str, Any] | None:
            listed = api_client.get("/api/calendar/events", params={"month": f"{day:%Y-%m}"}).json()
            return next((e for e in listed["events"] if e["summary"] == summary), None)

        event = wait_for(_created, description="Created event synced back")
        assert event["tz"] == browser_tz

    def test_a_timed_event_is_stored_at_the_wall_clock_that_was_entered(
        self,
        browser: Browser,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: the editor converted its input to a
        UTC instant *and* sent the browser's zone alongside it, and the API
        keeps the reading it is given and binds it to that zone -- so the
        UTC reading was stamped Europe/Berlin and every event created in
        the interface landed one whole offset early. Editing was correct,
        because no zone is sent on an edit, so only creating was wrong.

        The zone has to be pinned and has to be a non-UTC one: on a UTC
        browser the two readings are the same number and the defect is
        invisible, which is how it survived the pass that introduced it.
        The test above proves the zone travels at all; this one proves
        what it is bound to."""
        summary = f"Wall clock {uuid.uuid4()}"
        day = _a_summer_day()
        context = browser.new_context(timezone_id="Europe/Berlin")
        page = context.new_page()
        try:
            page.goto(f"{app_server}/calendar")
            # Same race as the test above: the Calendar field is seeded
            # from useCalendars() once, at mount.
            expect(page.get_by_role("checkbox", name="Work")).to_be_visible(timeout=15_000)

            page.get_by_role("button", name="New event", exact=True).click()
            title_input = page.get_by_label("Title")
            expect(title_input).to_be_visible(timeout=15_000)
            title_input.fill(summary)

            starts_input = page.get_by_label("Starts", exact=True)
            ends_input = page.get_by_label("Ends", exact=True)
            starts_input.fill(f"{day:%d.%m.%Y} 10:00")
            starts_input.press("Enter")
            ends_input.fill(f"{day:%d.%m.%Y} 11:00")
            ends_input.press("Enter")

            page.get_by_role("button", name="Save", exact=True).click()
            expect(page.get_by_text("Event created")).to_be_visible(timeout=10_000)
        finally:
            context.close()

        def _created() -> dict[str, Any] | None:
            listed = api_client.get("/api/calendar/events", params={"month": f"{day:%Y-%m}"}).json()
            return next((e for e in listed["events"] if e["summary"] == summary), None)

        event = wait_for(_created, description="Created event synced back")
        assert event["tz"] == "Europe/Berlin"
        stored = datetime.fromisoformat(event["dtstart"])
        assert (stored.hour, stored.minute) == (10, 0), (
            f"entered 10:00 in Europe/Berlin, stored {event['dtstart']}"
        )
        assert stored.utcoffset() == timedelta(hours=2)

    def test_an_inverted_range_disables_save_with_a_reason_shown(
        self, page: Page, app_server: str, calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: nothing in the editor checked
        Ends against Starts at all, so an event entered backwards saved
        anyway -- the toast said "Event created" and the object landed on
        the server with dtend before dtstart, unreachable to any range
        query from that point on (an inverted event overlaps nothing a
        query asks for). The server now refuses it too, but a silently
        disabled Save with no reason shown is its own complaint."""
        page.goto(f"{app_server}/calendar")
        expect(page.get_by_role("checkbox", name="Work")).to_be_visible(timeout=15_000)

        page.get_by_role("button", name="New event", exact=True).click()
        title_input = page.get_by_label("Title")
        expect(title_input).to_be_visible(timeout=15_000)
        title_input.fill(f"Backwards {uuid.uuid4()}")

        starts_input = page.get_by_label("Starts", exact=True)
        ends_input = page.get_by_label("Ends", exact=True)
        starts_input.fill("10.09.2026 10:00")
        starts_input.press("Enter")
        ends_input.fill("10.09.2026 09:00")
        ends_input.press("Enter")

        expect(page.get_by_text("Ends must be after Starts.")).to_be_visible(timeout=10_000)
        expect(page.get_by_role("button", name="Save", exact=True)).to_be_disabled()

        # Fixing it re-enables Save -- this isn't a stuck, permanently
        # disabled control once tripped once.
        ends_input.fill("10.09.2026 11:00")
        ends_input.press("Enter")
        expect(page.get_by_text("Ends must be after Starts.")).to_have_count(0)
        expect(page.get_by_role("button", name="Save", exact=True)).to_be_enabled()

    def test_the_date_popover_does_not_hide_the_rest_of_the_form(
        self, page: Page, app_server: str, calendar_collection: dict[str, Any],
    ) -> None:
        """date-time-field.tsx uses a plain Popover, never a Combobox or
        Autocomplete -- a popup whose input sits outside it computes a
        modal focus manager that aria-hides the entire rest of the page
        while open, which a Combobox-based picker would have inherited
        silently. Opening the picker must leave a field below it
        reachable by role, the regression test the design for this
        control names explicitly."""
        page.goto(f"{app_server}/calendar")
        expect(page.get_by_role("checkbox", name="Work")).to_be_visible(timeout=15_000)

        page.get_by_role("button", name="New event", exact=True).click()
        expect(page.get_by_label("Title")).to_be_visible(timeout=15_000)

        page.get_by_role("button", name="Choose a date").first.click()
        expect(page.get_by_label("Guests")).to_be_visible(timeout=10_000)

    def test_typing_unparseable_text_into_starts_disables_save_without_crashing(
        self, page: Page, app_server: str, calendar_collection: dict[str, Any],
    ) -> None:
        """date-time-field.tsx parses on blur/Enter, never inside a state
        updater, and never throws: unparseable text keeps the text on
        screen, shown with a hint, and disables Save -- it must never
        silently clear itself or revert to the previous value, both of
        which would hide the mistake. This replaces a test that exercised
        the native datetime-local control's own segment navigation, which
        no longer exists now that the field is a single text input."""
        page.goto(f"{app_server}/calendar")
        expect(page.get_by_role("checkbox", name="Work")).to_be_visible(timeout=15_000)

        page.get_by_role("button", name="New event", exact=True).click()
        expect(page.get_by_label("Title")).to_be_visible(timeout=15_000)

        starts_input = page.get_by_label("Starts", exact=True)
        starts_input.fill("not a date")
        starts_input.press("Tab")

        expect(page.get_by_text("Something went wrong")).to_have_count(0)
        expect(page.get_by_label("Title")).to_be_visible()
        expect(starts_input).to_have_value("not a date")
        expect(page.get_by_text("Not a date and time this understands.")).to_be_visible(
            timeout=10_000,
        )
        expect(page.get_by_role("button", name="Save", exact=True)).to_be_disabled()

    def test_escaping_a_dirty_event_editor_prompts_instead_of_discarding_silently(
        self, page: Page, app_server: str, calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: Escape closed the editor and threw
        away whatever had been typed, with no warning at all -- the
        composer got exactly this prompt this run, the event editor did
        not."""
        page.goto(f"{app_server}/calendar")
        expect(page.get_by_role("checkbox", name="Work")).to_be_visible(timeout=15_000)

        page.get_by_role("button", name="New event", exact=True).click()
        title_input = page.get_by_label("Title")
        expect(title_input).to_be_visible(timeout=15_000)
        title_input.fill("Unsaved event title.")

        page.keyboard.press("Escape")
        confirm = page.get_by_role("dialog", name="Discard this event?")
        expect(confirm).to_be_visible(timeout=10_000)

        confirm.get_by_role("button", name="Cancel", exact=True).click()
        expect(confirm).not_to_be_visible()
        # The editor's own content survived underneath -- Escape did not
        # silently discard it, the actual failure being guarded.
        expect(page.get_by_label("Title")).to_have_value("Unsaved event title.")

    def test_a_popover_whose_event_cannot_be_loaded_says_so(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: the popover treated "not loaded
        yet" and "did not load" as one state, so a failed detail fetch
        left it spinning forever. A spinner that never stops reads as a
        hang rather than as an error, which is how a broken fetch stays
        unnoticed until someone times how long they have been waiting."""
        summary = f"Fetch failure {uuid.uuid4()}"
        created = api_client.post(
            "/api/calendar/events",
            json={
                "calendar_id": calendar_collection["id"], "summary": summary,
                "dtstart": _a_day(3).isoformat(),
                "dtend": (_a_day(3) + timedelta(hours=1)).isoformat(),
            },
        )
        assert created.status_code == 201, created.text
        object_id = created.json()["object_id"]

        # The detail route only -- the month list has no path segment
        # after "events", so it still answers normally and the chip
        # renders.
        page.route(
            "**/api/calendar/events/*",
            lambda route: route.fulfill(
                status=503, content_type="application/json",
                body='{"detail": "Calendar server unavailable"}',
            ),
        )
        page.goto(f"{app_server}/calendar")
        page.get_by_role("tab", name="Month", exact=True).click()

        chip = event_chip(page, object_id)
        expect(chip).to_be_visible(timeout=15_000)
        chip.click()

        expect(page.get_by_text("This event could not be loaded", exact=False)).to_be_visible(
            timeout=10_000
        )
        expect(page.get_by_text("Calendar server unavailable", exact=False)).to_be_visible()

    def test_creating_an_all_day_event_stores_the_exclusive_end(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: the editor sent the same day for
        both ends of an all-day event and the API stored it verbatim, so
        DTSTART == DTEND -- a zero-length event RFC 5545 forbids (DTEND is
        exclusive), and one a UTC or western browser's month/week views
        hid entirely (endCol < startCol). Runs on this suite's own host
        clock, which is UTC -- the zone the bug was invisible in."""
        summary = f"All day test {uuid.uuid4()}"

        page.goto(f"{app_server}/calendar")
        # Same race as the timed-create test above: the Calendar field is
        # seeded from useCalendars() once, at mount.
        expect(page.get_by_role("checkbox", name="Work")).to_be_visible(timeout=15_000)

        page.get_by_role("button", name="New event").click()
        title_input = page.get_by_label("Title")
        expect(title_input).to_be_visible(timeout=15_000)
        title_input.fill(summary)

        page.get_by_role("switch", name="All day").click()

        starts_input = page.get_by_label("Starts", exact=True)
        ends_input = page.get_by_label("Ends", exact=True)
        expect(starts_input).to_be_visible()
        # date-time-field.tsx resyncs its own displayed text from the
        # parent's new value/mode props through its own effect, a render
        # after the switch -- read once that has settled rather than
        # immediately after the click.
        wait_for(
            lambda: True if starts_input.input_value() == ends_input.input_value() else None,
            timeout_s=5.0, description="all-day Starts/Ends show the same day",
        )
        start_value = starts_input.input_value()
        end_value = ends_input.input_value()
        assert start_value == end_value, (
            "the all-day fields must show the same day the timed default was "
            "showing, not a UTC day one off from a near-midnight local instant"
        )

        page.get_by_role("button", name="Save", exact=True).click()
        expect(page.get_by_text("Event created")).to_be_visible(timeout=10_000)

        month = datetime.now(timezone.utc).strftime("%Y-%m")

        def _created() -> dict[str, Any] | None:
            listed = api_client.get(
                "/api/calendar/events",
                params={"month": month, "calendars": calendar_collection["id"]},
            ).json()
            return next((e for e in listed["events"] if e["summary"] == summary), None)

        event = wait_for(_created, description="Created all-day event synced back")
        assert event["all_day"] is True
        dtstart = datetime.fromisoformat(event["dtstart"])
        dtend = datetime.fromisoformat(event["dtend"])
        assert dtend == dtstart + timedelta(days=1), (
            f"DTEND must be exactly one day after DTSTART (RFC 5545's exclusive "
            f"end), not the same instant -- got dtstart={dtstart!r} dtend={dtend!r}"
        )

        chip = event_chip(page, event["object_id"])
        expect(chip).to_be_visible(timeout=10_000)  # the week view's all-day tray

        page.get_by_role("tab", name="Month", exact=True).click()
        expect(chip).to_be_visible(timeout=10_000)  # a bar in the month grid

    def test_toggling_show_as_busy_round_trips_through_the_server(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """free/busy (TRANSP) end to end: switching it off on create, then
        confirming the reopened editor shows it off too -- not just that
        the server accepted the write."""
        summary = f"Busy toggle test {uuid.uuid4()}"
        page.goto(f"{app_server}/calendar")
        expect(page.get_by_role("checkbox", name="Work")).to_be_visible(timeout=15_000)

        page.get_by_role("button", name="New event", exact=True).click()
        title_input = page.get_by_label("Title")
        expect(title_input).to_be_visible(timeout=15_000)
        title_input.fill(summary)

        page.get_by_role("switch", name="Show as busy").click()
        page.get_by_role("button", name="Save", exact=True).click()
        expect(page.get_by_text("Event created")).to_be_visible(timeout=10_000)

        def _created() -> dict[str, Any] | None:
            listed = api_client.get(
                "/api/calendar/events",
                params={
                    "month": f"{datetime.now(timezone.utc):%Y-%m}",
                    "calendars": calendar_collection["id"],
                },
            ).json()["events"]
            return next((e for e in listed if e["summary"] == summary), None)

        event = wait_for(_created, description="Created event synced back")
        assert event["transparency"] == "transparent"

        chip = event_chip(page, event["object_id"])
        expect(chip).to_be_visible(timeout=15_000)
        chip.click()
        page.get_by_role("button", name="Edit", exact=True).click()
        sheet = page.locator('[data-slot="sheet-content"]')
        expect(sheet).to_be_visible(timeout=15_000)
        expect(sheet.get_by_role("switch", name="Show as busy")).not_to_be_checked()

    def test_add_reminder_does_not_duplicate_the_pre_filled_default(
        self, page: Page, app_server: str, calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: a create form pre-fills one
        reminder from the (global, absent a calendar-specific override)
        15-minutes-before default, and Add reminder always inserted a
        second, hardcoded 15-minutes-before entry regardless of what was
        already there -- so the very first press duplicated it."""
        page.goto(f"{app_server}/calendar")
        expect(page.get_by_role("checkbox", name="Work")).to_be_visible(timeout=15_000)

        page.get_by_role("button", name="New event", exact=True).click()
        title_input = page.get_by_label("Title")
        expect(title_input).to_be_visible(timeout=15_000)

        reminder_triggers = page.locator('[data-slot="select-trigger"]').filter(
            has_text=re.compile(r"before|At time of event")
        )
        expect(reminder_triggers).to_have_count(1, timeout=10_000)

        page.get_by_role("button", name="Add reminder", exact=True).click()

        expect(reminder_triggers).to_have_count(2, timeout=10_000)
        labels = reminder_triggers.all_inner_texts()
        assert labels[0] != labels[1], f"both reminders read the same: {labels!r}"

    def test_an_absolute_reminder_from_another_client_shows_its_real_time_and_survives_a_save(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        radicale_base_url: str,
        ui_calendar_owner: str,
        dav_account: dict[str, Any],
        calendar_collection: dict[str, Any],
    ) -> None:
        """A TRIGGER;VALUE=DATE-TIME alarm -- written by another CalDAV
        client, since this application's own editor has no control that
        creates one -- has to render as its own instant rather than "At
        time of event" (offset_minutes read as 0), and must not be
        silently rewritten into a relative one just because an unrelated
        field on the same event was edited and saved."""
        uid = str(uuid.uuid4())
        summary = f"Absolute reminder test {uuid.uuid4()}"
        # Today, not a fixed date -- the calendar view opens on the
        # current week, and an event outside it never mounts a chip at
        # all, no different from one that doesn't exist.
        now = datetime.now(timezone.utc)
        dtstart = now.replace(hour=8, minute=0, second=0, microsecond=0)
        dtend = dtstart + timedelta(hours=1)
        alarm_at = dtstart - timedelta(hours=1)
        fmt = "%Y%m%dT%H%M%SZ"
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "PRODID:-//mail-verdict-test//EN\r\n"
            "BEGIN:VEVENT\r\n"
            f"UID:{uid}\r\n"
            f"DTSTAMP:{now.strftime(fmt)}\r\n"
            f"DTSTART:{dtstart.strftime(fmt)}\r\n"
            f"DTEND:{dtend.strftime(fmt)}\r\n"
            f"SUMMARY:{summary}\r\n"
            "BEGIN:VALARM\r\n"
            "ACTION:DISPLAY\r\n"
            "DESCRIPTION:Reminder\r\n"
            f"TRIGGER;VALUE=DATE-TIME:{alarm_at.strftime(fmt)}\r\n"
            "END:VALARM\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        with httpx.Client(auth=(ui_calendar_owner, "unused"), timeout=10.0) as dav_client:
            principal = discover(dav_client, radicale_base_url)
            calendar_url = urljoin(principal.calendar_home, "work/")
            put_object(dav_client, f"{calendar_url}{uid}.ics", ics, "text/calendar; charset=utf-8")

        sync_resp = api_client.post(f"/api/dav-accounts/{dav_account['id']}/sync")
        assert sync_resp.status_code == 200, sync_resp.text

        def _synced() -> dict[str, Any] | None:
            listed = api_client.get(
                "/api/calendar/events",
                params={"month": now.strftime("%Y-%m"), "calendars": calendar_collection["id"]},
            ).json()["events"]
            return next((e for e in listed if e["summary"] == summary), None)

        event = wait_for(_synced, description="Absolute-reminder event synced")
        assert event["reminders"][0]["offset_minutes"] is None
        assert event["reminders"][0]["at"].startswith(alarm_at.strftime("%Y-%m-%dT%H:%M:%S"))

        page.goto(f"{app_server}/calendar")
        expect(page.get_by_role("checkbox", name="Work")).to_be_visible(timeout=15_000)

        chip = event_chip(page, event["object_id"])
        expect(chip).to_be_visible(timeout=15_000)
        chip.click()
        page.get_by_role("button", name="Edit", exact=True).click()
        sheet = page.locator('[data-slot="sheet-content"]')
        expect(sheet).to_be_visible(timeout=15_000)

        expect(sheet.get_by_text("At time of event")).to_have_count(0)
        expect(sheet.get_by_text(re.compile(r"^At .*2026"))).to_be_visible(timeout=10_000)

        title_input = sheet.get_by_label("Title")
        title_input.fill(f"{summary} edited")
        sheet.get_by_role("button", name="Save", exact=True).click()
        expect(page.get_by_text("Event updated")).to_be_visible(timeout=10_000)

        updated = wait_for_event_synced(api_client, event["object_id"])
        assert updated["reminders"][0]["offset_minutes"] is None
        assert updated["reminders"][0]["at"].startswith(alarm_at.strftime("%Y-%m-%dT%H:%M:%S"))

    def test_a_multi_day_all_day_event_does_not_gain_a_day_in_a_non_utc_browser(
        self,
        browser: Browser,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: an all-day dtstart/dtend is stored
        as literal UTC midnight (RFC 5545 VALUE=DATE carries no zone at
        all), and the month view read it back through the instant rather
        than through its own UTC date components. In Europe/Berlin the
        exclusive end (2026-09-21T00:00:00Z, midnight two hours into the
        21st local) then fell on the 21st rather than the 20th, so the
        event's own week row drew Fri-Sun correctly *and* the following
        week's row drew a second, spurious one-day bar on the Monday --
        two DOM chips sharing one object id where there must be one. The
        suite's own host clock is UTC, where the same instant never
        crosses midnight and the bug is invisible; Europe/Berlin is what
        makes it visible."""
        summary = f"Multi-day trip {uuid.uuid4()}"
        created = api_client.post(
            "/api/calendar/events",
            json={
                "calendar_id": calendar_collection["id"], "summary": summary,
                "dtstart": "2026-09-18T00:00:00+00:00", "dtend": "2026-09-21T00:00:00+00:00",
                "all_day": True,
            },
        )
        assert created.status_code == 201, created.text
        object_id = created.json()["object_id"]

        context = browser.new_context(timezone_id="Europe/Berlin")
        page = context.new_page()
        try:
            page.goto(f"{app_server}/calendar?view=month&date=2026-09-18")
            chip = event_chip(page, object_id)
            expect(chip.first).to_be_visible(timeout=15_000)
            expect(chip).to_have_count(1)
        finally:
            context.close()

    def test_deleting_an_organised_event_with_guests_names_the_guest_count(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        mailpit_http_url: str,
        calendar_collection: dict[str, Any],
        organizer_identity: dict[str, Any],
    ) -> None:
        """The regression this guards: "am I the organiser" was implemented
        as "the event has no organiser", true only for a purely local
        event -- so this event, organised by the calendar's own linked
        identity, showed the generic "cannot be undone" warning while
        still silently mailing a cancellation to its guest. The dialog
        should name the guest count instead."""
        summary = f"Organised {uuid.uuid4()}"
        resp = api_client.post(
            "/api/calendar/events",
            json={
                "calendar_id": calendar_collection["id"],
                "summary": summary,
                **_agenda_event_times(1),
                "attendees": [{"email": "guest@example.com"}],
            },
        )
        assert resp.status_code == 201, resp.text
        created = wait_for_event_synced(api_client, resp.json()["object_id"])
        assert created["organizer"] is not None
        assert created["organizer"]["email"].lower() == organizer_identity["email"].lower()

        page.goto(f"{app_server}/calendar")
        page.get_by_role("tab", name="Agenda", exact=True).click()
        chip = event_chip(page, created["object_id"])
        expect(chip).to_be_visible(timeout=15_000)
        chip.click()

        page.get_by_role("button", name="Delete", exact=True).click()
        dialog = page.get_by_test_id("event-change-dialog")
        cancellation = dialog.get_by_text("guest@example.com gets a cancellation", exact=True)
        expect(cancellation).to_be_visible(timeout=10_000)
        dialog.get_by_role("button", name="Delete and mail 1 guest", exact=True).click()

        expect(chip).to_be_hidden(timeout=10_000)
        message = wait_for_mailpit_message(mailpit_http_url, f"Cancelled: {summary}")
        assert _recipients(message) == {"guest@example.com"}

    def test_choosing_a_dropdown_option_in_the_editor_leaves_it_open(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: the popover dismissed itself on any
        press outside its own DOM subtree, exempting only the Sheet and
        dialog popups by name -- and a Select renders its options into a
        portal of its own, which matched neither. So choosing a calendar or
        a repeat unmounted the popover and the editor it renders with it,
        before Save could be reached at all."""
        summary = f"Dropdown reach {uuid.uuid4()}"
        resp = api_client.post(
            "/api/calendar/events",
            json={
                "calendar_id": calendar_collection["id"],
                "summary": summary,
                **_agenda_event_times(2),
            },
        )
        assert resp.status_code == 201, resp.text
        created = wait_for_event_synced(api_client, resp.json()["object_id"])

        page.goto(f"{app_server}/calendar")
        page.get_by_role("tab", name="Agenda", exact=True).click()
        chip = event_chip(page, created["object_id"])
        expect(chip).to_be_visible(timeout=15_000)
        chip.click()
        page.get_by_role("button", name="Edit", exact=True).click()

        sheet = page.locator('[data-slot="sheet-content"]')
        expect(sheet).to_be_visible(timeout=15_000)
        # Calendar first, Repeats second -- the editor's own field order.
        calendar_select, repeat_select = sheet.locator('[data-slot="select-trigger"]').all()

        calendar_select.click()
        page.get_by_role("option", name="Work", exact=True).click()
        expect(sheet).to_be_visible()

        repeat_select.click()
        page.get_by_role("option", name=f"Every week on {_weekday(created)}", exact=True).click()
        expect(sheet).to_be_visible()

        page.get_by_role("button", name="Save", exact=True).click()
        expect(page.get_by_text("Event updated")).to_be_visible(timeout=10_000)

        def _repeats_weekly() -> dict[str, Any] | None:
            detail = api_client.get(f"/api/calendar/events/{created['object_id']}").json()
            return detail if (detail["rrule"] or "").startswith("FREQ=WEEKLY") else None

        wait_for(_repeats_weekly, description="Repeat chosen through the editor saved")

    def test_the_editors_calendar_and_repeat_controls_show_labels(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: both controls rendered the raw value
        behind them -- the calendar's uuid and the event's own RRULE text --
        because the underlying control only resolves a label itself when it
        is given an item list, which nothing in this application passes."""
        summary = f"Label check {uuid.uuid4()}"
        resp = api_client.post(
            "/api/calendar/events",
            json={
                "calendar_id": calendar_collection["id"],
                "summary": summary,
                **_agenda_event_times(3),
                "rrule": "FREQ=WEEKLY;COUNT=2",
            },
        )
        assert resp.status_code == 201, resp.text
        object_id = resp.json()["object_id"]
        created = wait_for_event_synced(api_client, object_id)

        page.goto(f"{app_server}/calendar")
        page.get_by_role("tab", name="Agenda", exact=True).click()
        chip = event_chip(page, created["object_id"]).first
        expect(chip).to_be_visible(timeout=15_000)
        chip.click()
        page.get_by_role("button", name="Edit", exact=True).click()

        sheet = page.locator('[data-slot="sheet-content"]')
        expect(sheet).to_be_visible(timeout=15_000)
        expect(sheet.get_by_text("Work", exact=True)).to_be_visible(timeout=10_000)
        expect(
            sheet.get_by_text(f"Every week on {_weekday(created)}, 2 times", exact=True),
        ).to_be_visible(timeout=10_000)
        expect(sheet.get_by_text(calendar_collection["id"], exact=False)).to_have_count(0)
        expect(sheet.get_by_text("FREQ=", exact=False)).to_have_count(0)

    def test_editing_an_organised_event_names_the_guests_it_will_mail(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
        organizer_identity: dict[str, Any],
    ) -> None:
        """The regression this guards: the editor asked whether the event
        had an organiser at all rather than whether that organiser is the
        viewer, so an event organised by the calendar's own identity got
        the generic warning on delete -- and saving an edit mailed every
        guest an update with no prompt whatsoever."""
        summary = f"Organised in the sheet {uuid.uuid4()}"
        resp = api_client.post(
            "/api/calendar/events",
            json={
                "calendar_id": calendar_collection["id"],
                "summary": summary,
                **_agenda_event_times(4),
                "attendees": [{"email": "guest@example.com"}],
            },
        )
        assert resp.status_code == 201, resp.text
        created = wait_for_event_synced(api_client, resp.json()["object_id"])
        assert created["organizer"] is not None

        page.goto(f"{app_server}/calendar")
        page.get_by_role("tab", name="Agenda", exact=True).click()
        chip = event_chip(page, created["object_id"])
        expect(chip).to_be_visible(timeout=15_000)
        chip.click()
        page.get_by_role("button", name="Edit", exact=True).click()

        sheet = page.locator('[data-slot="sheet-content"]')
        expect(sheet).to_be_visible(timeout=15_000)

        # Delete first, then back out of it -- the confirmation has to name
        # the guest the cancellation actually goes to.
        sheet.get_by_role("button", name="Delete", exact=True).click()
        dialog = page.get_by_test_id("event-change-dialog")
        cancellation = dialog.get_by_text("guest@example.com gets a cancellation", exact=True)
        expect(cancellation).to_be_visible(timeout=10_000)
        dialog.get_by_role("button", name="Cancel", exact=True).click()

        title_input = page.get_by_label("Title")
        title_input.fill(f"{summary} revised")
        page.get_by_role("button", name="Save", exact=True).click()
        expect(dialog.get_by_text("guest@example.com gets an update", exact=True)).to_be_visible(
            timeout=10_000,
        )
        dialog.get_by_role("button", name="Save and mail 1 guest", exact=True).click()
        # The toast reports the server's answer, naming who it mailed.
        expect(page.get_by_text("Event updated. Update sent to guest@example.com.")).to_be_visible(
            timeout=10_000,
        )

    def test_a_grid_drag_does_not_open_the_popover_it_would_fill_with_stale_values(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: beginning a move captures the pointer
        on the chip, and a captured pointer retargets the click the browser
        derives from that press-and-release back to the capturing element
        wherever the pointer physically ends up. So every drag also fired the
        chip's own click handler, opening the popover on values the move had
        just replaced."""
        summary = f"Grid drag popover {uuid.uuid4()}"
        dtstart = datetime.now(timezone.utc).replace(hour=8, minute=0, second=0, microsecond=0)
        resp = api_client.post(
            "/api/calendar/events",
            json={
                "calendar_id": calendar_collection["id"],
                "summary": summary,
                "dtstart": dtstart.isoformat(),
                "dtend": (dtstart + timedelta(minutes=30)).isoformat(),
            },
        )
        assert resp.status_code == 201, resp.text
        created = wait_for_event_synced(api_client, resp.json()["object_id"])

        page.goto(f"{app_server}/calendar")
        chip = event_chip(page, created["object_id"])
        expect(chip).to_be_visible(timeout=15_000)
        center_in_grid_viewport(page, chip)
        box = chip.bounding_box()
        assert box is not None, "chip has no bounding box after centering it"
        start_x = box["x"] + box["width"] / 2
        start_y = box["y"] + box["height"] / 2

        drag_by_pixels(page, start_x, start_y, start_x, start_y + 2 * _HOUR_HEIGHT_PX)

        expect(page.get_by_text("Event moved")).to_be_visible(timeout=10_000)
        # The popover is what a click opens, and a drag is not a click.
        expect(page.get_by_role("button", name="Edit", exact=True)).to_have_count(0)

    def test_new_event_opened_before_the_calendars_arrive_can_still_be_saved(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: the editor read its default calendar
        out of a query in a state initialiser and in an effect keyed on the
        sheet opening, neither of which runs again when that query resolves
        afterwards. Opening New event first left the calendar empty and Save
        disabled for good, with nothing said about why.

        The calendars response is held open in the page rather than raced
        against: holding it is the same condition a slow network produces,
        and it is the only way to be sure the editor really did open first."""
        # Holds the first calendar list request until the test releases it.
        page.add_init_script(
            """
            (() => {
              const original = window.fetch;
              window.__releaseCalendars = null;
              window.fetch = function (input, init) {
                const target = typeof input === "string" ? input : input.url;
                if (/\\/api\\/calendars(\\?|$)/.test(target) && !window.__releaseCalendars) {
                  return new Promise((resolve, reject) => {
                    window.__releaseCalendars = () =>
                      original(input, init).then(resolve, reject);
                  });
                }
                return original(input, init);
              };
            })();
            """
        )

        summary = f"Late calendars {uuid.uuid4()}"
        page.goto(f"{app_server}/calendar")
        page.get_by_role("button", name="New event", exact=True).click()

        title_input = page.get_by_label("Title")
        expect(title_input).to_be_visible(timeout=15_000)
        title_input.fill(summary)

        sheet = page.locator('[data-slot="sheet-content"]')
        save = sheet.get_by_role("button", name="Save", exact=True)
        expect(save).to_be_disabled()
        assert page.evaluate("() => !!window.__releaseCalendars"), (
            "the calendar list was never requested -- nothing was held back"
        )

        page.evaluate("() => window.__releaseCalendars()")

        expect(save).to_be_enabled(timeout=15_000)
        save.click()
        expect(page.get_by_text("Event created")).to_be_visible(timeout=10_000)

    def test_a_browser_in_another_timezone_hydrates_without_error(
        self, browser: Browser, app_server: str,
    ) -> None:
        """The regression this guards: every page is prerendered to static
        HTML at build time, so the calendar's anchor date, today's column
        and the current-time line were all baked from the build machine's
        own clock. A browser on a different day hydrated against markup for
        another one, React reported the mismatch and rebuilt the tree.

        Two zones 25 hours apart are never on the same date as each other,
        so whatever zone the build ran in, at least one of them differs from
        it -- the check does not depend on where this runs."""
        for timezone_id in ("Pacific/Kiritimati", "Pacific/Midway"):
            context = browser.new_context(timezone_id=timezone_id)
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            try:
                page.goto(f"{app_server}/calendar")
                expect(page.get_by_test_id("calendar-toolbar-title")).to_be_visible(
                    timeout=15_000
                )
                # Handlers survive: the toolbar still responds to a click.
                page.get_by_role("button", name="New event", exact=True).click()
                expect(page.get_by_label("Title")).to_be_visible(timeout=15_000)
            finally:
                context.close()
            assert errors == [], f"{timezone_id}: {errors}"

    def test_manage_calendars_selects_show_labels_not_raw_ids(
        self,
        page: Page,
        app_server: str,
        dav_account: dict[str, Any],
        calendar_collection: dict[str, Any],
        organizer_identity: dict[str, Any],
    ) -> None:
        """The regression this guards: every Select in this dialog rendered
        its raw stored value -- a UUID for the server, the internal enum
        member for the invitations intake -- instead of a label a person
        can read. Identity and invitation intake are no longer edited
        here at all; the dialog points at the Settings page, which is the
        surface that validates them."""
        page.goto(f"{app_server}/calendar")
        page.get_by_role("button", name="Manage calendars", exact=True).click()

        dialog = page.get_by_role("dialog")
        expect(dialog).to_be_visible(timeout=15_000)
        expect(dialog.get_by_text(calendar_collection["display_name"], exact=True)).to_be_visible(
            timeout=10_000
        )
        expect(dialog.get_by_role("link", name="Settings", exact=True)).to_be_visible(
            timeout=10_000
        )

        expect(dialog.get_by_text(calendar_collection["id"], exact=False)).to_have_count(0)
        expect(dialog.get_by_text(organizer_identity["id"], exact=False)).to_have_count(0)
        expect(dialog.get_by_text(dav_account["id"], exact=False)).to_have_count(0)
        expect(dialog.get_by_text("none", exact=True)).to_have_count(0)

    def test_the_manage_dialog_keeps_to_do_lists_behind_a_disclosure(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        radicale_base_url: str,
        ui_calendar_owner: str,
        dav_account: dict[str, Any],
        calendar_collection: dict[str, Any],
    ) -> None:
        """A server that keeps its task lists alongside its calendars can
        send many more of the former, and every one of them used to sit in
        this list ahead of the calendars a person came here to manage.
        They stay reachable -- this dialog is where one is switched on."""
        slug = f"errands-{uuid.uuid4().hex[:8]}"
        list_name = f"Errands {uuid.uuid4().hex[:8]}"
        with httpx.Client(auth=(ui_calendar_owner, "unused"), timeout=10.0) as dav_client:
            principal = discover(dav_client, radicale_base_url)
            create_calendar(dav_client, principal, slug, list_name, components=["VTODO"])
        wait_for_dav_collection(api_client, dav_account["id"], list_name, timeout_s=60.0)
        listed = api_client.get("/api/calendars")
        assert listed.status_code == 200, listed.text
        task_list = next(c for c in listed.json() if c["display_name"] == list_name)
        assert task_list["holds_events"] is False, task_list

        page.goto(f"{app_server}/calendar")
        page.get_by_role("button", name="Manage calendars", exact=True).click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_be_visible(timeout=15_000)

        # The disclosure appearing is what proves the calendars query has
        # resolved -- it is rendered from the same list the rows are, so a
        # check for the task list's absence below cannot run early.
        disclosure = dialog.get_by_role("button", name=re.compile("to-do lists"))
        expect(disclosure).to_be_visible(timeout=15_000)
        expect(dialog.get_by_text(calendar_collection["display_name"], exact=True)).to_be_visible(
            timeout=10_000
        )
        expect(dialog.get_by_text(list_name, exact=True)).not_to_be_visible(timeout=5_000)

        disclosure.click()
        expect(dialog.get_by_text(list_name, exact=True)).to_be_visible(timeout=10_000)
        expect(
            dialog.get_by_role("switch", name=f"Show {list_name} in the sidebar", exact=True)
        ).to_be_visible(timeout=10_000)

    def test_a_calendar_with_no_server_colour_gets_a_distinguishable_stable_one(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        radicale_base_url: str,
        ui_calendar_owner: str,
        dav_account: dict[str, Any],
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: a CalDAV collection with no
        calendar-color property (a freshly created one commonly has none,
        and MKCALENDAR in this suite's own fixtures never sets one)
        resolved to an empty string everywhere a colour was read -- a
        transparent chip fill, a sidebar checkbox identical to every
        other uncoloured one, and a multi-day bar with no fill to tell it
        apart from a single-day chip. The server colour must be the
        default, not the only source."""
        slug = f"personal-{uuid.uuid4().hex[:8]}"
        with httpx.Client(auth=(ui_calendar_owner, "unused"), timeout=10.0) as dav_client:
            principal = discover(dav_client, radicale_base_url)
            create_calendar(dav_client, principal, slug, "Personal")
        # A longer allowance than wait_for_dav_collection's own default: unlike
        # every other caller of it (always a fixture, running before the rest
        # of the module's setup contends for the same host), this one
        # discovers a brand-new collection mid-suite, on top of whatever the
        # module's other tests are already doing.
        personal_collection = wait_for_dav_collection(
            api_client, dav_account["id"], "Personal", timeout_s=60.0,
        )

        calendars = api_client.get("/api/calendars").json()
        personal = next(c for c in calendars if c["id"] == str(personal_collection["id"]))
        assert personal["color"] == "", (
            "fixture drifted: this collection now carries a server colour"
        )

        page.goto(f"{app_server}/calendar")
        work_checkbox = page.get_by_role("checkbox", name="Work")
        personal_checkbox = page.get_by_role("checkbox", name="Personal")
        expect(work_checkbox).to_be_visible(timeout=15_000)
        expect(personal_checkbox).to_be_visible(timeout=15_000)

        no_color = {"", "transparent", "rgba(0, 0, 0, 0)"}
        work_border = work_checkbox.evaluate("(el) => el.style.borderColor")
        personal_border = personal_checkbox.evaluate("(el) => el.style.borderColor")
        assert work_border not in no_color, (
            f"a calendar with no server colour must still render a distinguishable one, "
            f"got {work_border!r}"
        )
        assert personal_border not in no_color
        assert work_border != personal_border, (
            "two calendars that both lack a server colour must not collide on the same one"
        )

        page.reload()
        expect(work_checkbox).to_be_visible(timeout=15_000)
        assert work_checkbox.evaluate("(el) => el.style.borderColor") == work_border, (
            "the same calendar must keep the same colour across a reload"
        )

    def test_unchecking_a_calendar_hides_its_events_immediately(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: the checkbox wrote is_visible and
        nothing told the separately-cached events query to refetch under
        the new visibility, so the calendar's events kept rendering
        exactly as before -- the toggle looked entirely inert. Restores
        visibility at the end so later tests sharing this module's
        calendar still see it."""
        summary = f"Visibility toggle test {uuid.uuid4()}"
        resp = api_client.post(
            "/api/calendar/events",
            json={
                "calendar_id": calendar_collection["id"], "summary": summary,
                "dtstart": _a_day(2).isoformat(),
                "dtend": (_a_day(2) + timedelta(hours=1)).isoformat(),
            },
        )
        assert resp.status_code == 201, resp.text
        created = wait_for_event_synced(api_client, resp.json()["object_id"])

        try:
            page.goto(f"{app_server}/calendar")
            page.get_by_role("tab", name="Month", exact=True).click()
            chip = event_chip(page, created["object_id"])
            expect(chip).to_be_visible(timeout=15_000)

            checkbox = page.get_by_role("checkbox", name="Work", exact=True)
            checkbox.click()
            # not_to_be_visible, never pytest.raises around to_be_visible:
            # the chip is on screen when this runs, so to_be_visible
            # returns at once and the raises block sees nothing raised --
            # a pass that means "it had already gone" and a failure that
            # means "it had not gone yet", both racing the refetch rather
            # than waiting for it.
            expect(chip).not_to_be_visible(timeout=20_000)

            checkbox.click()
            expect(chip).to_be_visible(timeout=10_000)
        finally:
            api_client.patch(
                f"/api/calendars/{calendar_collection['id']}", json={"is_visible": True},
            )

    def test_disabling_a_calendar_in_the_manage_dialog_hides_it_everywhere(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        dav_account: dict[str, Any],
    ) -> None:
        """The regression this guards: there was only one visibility level
        -- a calendar could be toggled per-view or not at all, with no way
        to declutter it out of the sidebar and the event editor's Calendar
        picker entirely. A calendar created just for this test, so the
        module's shared "Work" calendar is never touched."""
        name = f"Disable test {uuid.uuid4().hex[:8]}"
        created = api_client.post(
            "/api/calendars", json={"dav_account_id": dav_account["id"], "display_name": name},
        )
        assert created.status_code == 201, created.text

        page.goto(f"{app_server}/calendar")
        checkbox = page.get_by_role("checkbox", name=name, exact=True)
        expect(checkbox).to_be_visible(timeout=15_000)

        page.get_by_role("button", name="Manage calendars", exact=True).click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_be_visible(timeout=15_000)
        dialog.get_by_role("switch", name=f"Show {name} in the sidebar", exact=True).click()
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden(timeout=10_000)

        expect(checkbox).not_to_be_visible(timeout=8_000)

        # The same calendars query backs the event editor's own Calendar
        # picker -- the sidebar checkbox already having loaded (above) is
        # what proves that query has resolved before the dropdown opens.
        page.get_by_role("button", name="New event", exact=True).click()
        sheet = page.locator('[data-slot="sheet-content"]')
        expect(sheet).to_be_visible(timeout=15_000)
        sheet.locator('[data-slot="select-trigger"]').first.click()
        expect(page.get_by_role("option", name=name, exact=True)).to_have_count(0)

    def test_a_new_event_defaults_to_the_calendar_last_created_in(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        dav_account: dict[str, Any],
    ) -> None:
        """The regression this guards: a new event's Calendar field always
        preselected settings.calendar.default_calendar_id (or the first
        writable calendar), never wherever the person actually created
        their last one -- tracked separately in browser storage rather
        than overloading that Settings-page default, which means
        something else. Persisted across a reload, since it lives in
        localStorage rather than component state."""
        name = f"Last used test {uuid.uuid4().hex[:8]}"
        created = api_client.post(
            "/api/calendars", json={"dav_account_id": dav_account["id"], "display_name": name},
        )
        assert created.status_code == 201, created.text

        page.goto(f"{app_server}/calendar")
        expect(page.get_by_role("checkbox", name=name, exact=True)).to_be_visible(timeout=15_000)

        page.get_by_role("button", name="New event", exact=True).click()
        title_input = page.get_by_label("Title")
        expect(title_input).to_be_visible(timeout=15_000)
        title_input.fill(f"In the last-used calendar {uuid.uuid4()}")

        sheet = page.locator('[data-slot="sheet-content"]')
        sheet.locator('[data-slot="select-trigger"]').first.click()
        page.get_by_role("option", name=name, exact=True).click()

        page.get_by_role("button", name="Save", exact=True).click()
        expect(page.get_by_text("Event created")).to_be_visible(timeout=10_000)

        page.reload()
        expect(page.get_by_role("checkbox", name=name, exact=True)).to_be_visible(timeout=15_000)
        page.get_by_role("button", name="New event", exact=True).click()
        expect(page.get_by_label("Title")).to_be_visible(timeout=15_000)
        reopened_trigger = page.locator('[data-slot="sheet-content"]').locator(
            '[data-slot="select-trigger"]',
        ).first
        expect(reopened_trigger).to_contain_text(name)

    def test_clicking_a_yearly_all_day_event_shows_its_popover_promptly(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: a birthday-shaped occurrence (an
        all-day yearly series, fetched by its own recurrence-id the way a
        month-view click always does) opened an empty popover with a
        spinner that never resolved. The actual cause was never anything
        specific to this shape of event -- it was the same shared-event-
        loop stall the month view's own perf fix (elsewhere in this
        codebase) already resolves, so this proves the popover survives
        that fix rather than adding a second one."""
        summary = f"Birthday-shaped {uuid.uuid4()}"
        resp = api_client.post(
            "/api/calendar/events",
            json={
                "calendar_id": calendar_collection["id"], "summary": summary,
                "dtstart": f"{_a_day(5):%Y-%m-%d}T00:00:00Z",
                "dtend": f"{_a_day(5) + timedelta(days=1):%Y-%m-%d}T00:00:00Z",
                "all_day": True, "rrule": "FREQ=YEARLY",
            },
        )
        assert resp.status_code == 201, resp.text
        object_id = resp.json()["object_id"]
        wait_for_event_synced(api_client, object_id)

        page.goto(f"{app_server}/calendar")
        # Month, not Agenda -- the agenda list virtualizes its rows and this
        # date can land outside the initial render margin once enough other
        # tests' events occupy the nearer ones; the month grid renders the
        # whole month regardless.
        page.get_by_role("tab", name="Month", exact=True).click()
        chip = event_chip(page, object_id)
        expect(chip).to_be_visible(timeout=15_000)
        chip.click()

        expect(page.get_by_role("paragraph").filter(has_text=summary)).to_be_visible(timeout=10_000)
        expect(page.get_by_text("This event could not be loaded", exact=False)).to_have_count(0)

    def test_a_forced_create_failure_leaves_the_editor_open_with_data_intact(
        self, page: Page, app_server: str, calendar_collection: dict[str, Any],
    ) -> None:
        """A save that cannot reach the server must say so rather than
        spin forever, and must leave whatever was typed in place -- the
        request is intercepted rather than driven through a genuine
        server error so the failure mode is exact and repeatable."""
        page.route(
            "**/api/calendar/events",
            lambda route: route.fulfill(
                status=503, content_type="application/json",
                body='{"detail": "Calendar server unavailable"}',
            ) if route.request.method == "POST" else route.continue_(),
        )
        page.goto(f"{app_server}/calendar")
        expect(page.get_by_role("checkbox", name="Work")).to_be_visible(timeout=15_000)

        summary = f"Forced failure {uuid.uuid4()}"
        page.get_by_role("button", name="New event", exact=True).click()
        title_input = page.get_by_label("Title")
        expect(title_input).to_be_visible(timeout=15_000)
        title_input.fill(summary)

        save = page.get_by_role("button", name="Save", exact=True)
        save.click()

        expect(
            page.get_by_text("Could not create event", exact=False)
        ).to_be_visible(timeout=10_000)
        # The spinner an in-flight mutation shows must be gone once it has
        # settled, whatever the outcome -- and the entered data survives.
        expect(save.locator(".animate-spin")).to_have_count(0)
        expect(title_input).to_have_value(summary)
        expect(title_input).to_be_visible()

    def test_today_after_navigating_away_agrees_across_toolbar_grid_and_mini_month(
        self, page: Page, app_server: str,
    ) -> None:
        """The regression this guards: the month scroller's own scroll
        listener wrote the Monday of whatever week was passing under the
        top of the viewport into calendarDateAtom while Today's
        programmatic smooth-scroll was still animating, so Today could
        land on a different week's Monday instead of today's own weekday
        -- and the toolbar and the grid's own header, each computing the
        current month separately, could disagree about which month that
        even was. The mini-month, seeded once from the anchor, never
        followed navigation at all."""
        page.goto(f"{app_server}/calendar")

        page.get_by_role("tab", name="Day", exact=True).click()
        today_title = page.get_by_test_id("calendar-toolbar-title").text_content()
        assert today_title

        page.get_by_role("tab", name="Month", exact=True).click()
        initial_month = page.get_by_test_id("calendar-toolbar-title").text_content()
        assert initial_month

        for _ in range(3):
            page.get_by_role("button", name="Next", exact=True).click()
        page.get_by_role("button", name="Today", exact=True).click()

        toolbar_title = page.get_by_test_id("calendar-toolbar-title")
        expect(toolbar_title).to_have_text(initial_month, timeout=10_000)
        expect(page.get_by_test_id("month-grid-title")).to_have_text(initial_month, timeout=10_000)
        expect(page.get_by_test_id("mini-month-title")).to_have_text(initial_month, timeout=10_000)

        page.get_by_role("tab", name="Day", exact=True).click()
        expect(toolbar_title).to_have_text(today_title, timeout=10_000)

    def test_week_view_next_and_previous_show_the_correct_events_across_a_month_boundary(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        radicale_base_url: str,
        ui_calendar_owner: str,
        dav_account: dict[str, Any],
        calendar_collection: dict[str, Any],
    ) -> None:
        """The regression this guards: useEventsForRange memoised on the
        month chunks' own data references with fromMs/toMs left out of its
        deps entirely, and passed a derived array as the useMemo deps
        array itself -- whose length varies with how many months a range
        touches. Stepping Next/Previous through the week view therefore
        either kept rendering the PREVIOUS week's events (fromMs/toMs not
        a dep, so an unchanged month's data never triggers a recompute) or
        never recomputed past a month boundary at all (a variable-length
        deps array, compared by common prefix in production). Three
        consecutive weeks -- the first two sharing a month, the third
        crossing into the next one -- exercise both failure modes."""
        week1, week2, week3 = _three_consecutive_weeks()
        dtstart_a = week1 + timedelta(days=1, hours=10)
        dtstart_b = week2 + timedelta(days=1, hours=10)
        dtstart_c = week3 + timedelta(days=1, hours=10)

        with httpx.Client(auth=(ui_calendar_owner, "unused"), timeout=10.0) as dav_client:
            principal = discover(dav_client, radicale_base_url)
            calendar_url = urljoin(principal.calendar_home, "work/")
            summary_a = _put_hour_event(dav_client, calendar_url, dtstart_a, "Week nav A")
            summary_b = _put_hour_event(dav_client, calendar_url, dtstart_b, "Week nav B")
            summary_c = _put_hour_event(dav_client, calendar_url, dtstart_c, "Week nav C")

        sync_resp = api_client.post(f"/api/dav-accounts/{dav_account['id']}/sync")
        assert sync_resp.status_code == 200, sync_resp.text

        event_a = _wait_for_summary_in_month(
            api_client, calendar_collection, dtstart_a.strftime("%Y-%m"), summary_a,
        )
        event_b = _wait_for_summary_in_month(
            api_client, calendar_collection, dtstart_b.strftime("%Y-%m"), summary_b,
        )
        event_c = _wait_for_summary_in_month(
            api_client, calendar_collection, dtstart_c.strftime("%Y-%m"), summary_c,
        )

        chip_a = event_chip(page, event_a["object_id"])
        chip_b = event_chip(page, event_b["object_id"])
        chip_c = event_chip(page, event_c["object_id"])

        page.goto(f"{app_server}/calendar?view=week&date={week1.strftime('%Y-%m-%d')}")
        expect(chip_a).to_be_visible(timeout=15_000)

        next_button = page.get_by_role("button", name="Next", exact=True)
        prev_button = page.get_by_role("button", name="Previous", exact=True)

        next_button.click()
        expect(chip_b).to_be_visible(timeout=15_000)
        expect(chip_a).not_to_be_visible(timeout=10_000)

        next_button.click()  # crosses into the next calendar month
        expect(chip_c).to_be_visible(timeout=15_000)
        expect(chip_b).not_to_be_visible(timeout=10_000)

        prev_button.click()  # back across the same month boundary
        expect(chip_b).to_be_visible(timeout=15_000)
        expect(chip_c).not_to_be_visible(timeout=10_000)

        prev_button.click()
        expect(chip_a).to_be_visible(timeout=15_000)
        expect(chip_b).not_to_be_visible(timeout=10_000)

    def test_day_view_next_and_previous_show_the_correct_events(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        radicale_base_url: str,
        ui_calendar_owner: str,
        dav_account: dict[str, Any],
        calendar_collection: dict[str, Any],
    ) -> None:
        """Same regression as the week-view test above, exercised in the
        day view instead -- dayCount=1 reads from the same
        useEventsForRange hook, on a range one day wide. See
        _two_consecutive_days's own docstring for why this one stays
        within a single month rather than crossing a boundary."""
        day1, day2 = _two_consecutive_days()
        dtstart_1 = day1 + timedelta(hours=10)
        dtstart_2 = day2 + timedelta(hours=10)

        with httpx.Client(auth=(ui_calendar_owner, "unused"), timeout=10.0) as dav_client:
            principal = discover(dav_client, radicale_base_url)
            calendar_url = urljoin(principal.calendar_home, "work/")
            summary_1 = _put_hour_event(dav_client, calendar_url, dtstart_1, "Day nav 1")
            summary_2 = _put_hour_event(dav_client, calendar_url, dtstart_2, "Day nav 2")

        sync_resp = api_client.post(f"/api/dav-accounts/{dav_account['id']}/sync")
        assert sync_resp.status_code == 200, sync_resp.text

        event_1 = _wait_for_summary_in_month(
            api_client, calendar_collection, dtstart_1.strftime("%Y-%m"), summary_1,
        )
        event_2 = _wait_for_summary_in_month(
            api_client, calendar_collection, dtstart_2.strftime("%Y-%m"), summary_2,
        )

        chip_1 = event_chip(page, event_1["object_id"])
        chip_2 = event_chip(page, event_2["object_id"])

        page.goto(f"{app_server}/calendar?view=day&date={day1.strftime('%Y-%m-%d')}")
        expect(chip_1).to_be_visible(timeout=15_000)

        next_button = page.get_by_role("button", name="Next", exact=True)
        prev_button = page.get_by_role("button", name="Previous", exact=True)

        next_button.click()  # crosses the month boundary
        expect(chip_2).to_be_visible(timeout=15_000)
        expect(chip_1).not_to_be_visible(timeout=10_000)

        prev_button.click()
        expect(chip_1).to_be_visible(timeout=15_000)
        expect(chip_2).not_to_be_visible(timeout=10_000)

    # --- Mail to guests only when asked; Undo of a move -----------------

    def _open_editor(self, page: Page, app_server: str, object_id: str) -> Any:
        page.goto(f"{app_server}/calendar", wait_until="domcontentloaded", timeout=_BOOT_MS)
        page.get_by_role("tab", name="Agenda", exact=True).click()
        chip = event_chip(page, object_id)
        expect(chip).to_be_visible(timeout=_BOOT_MS)
        chip.click()
        page.get_by_role("button", name="Edit", exact=True).click()
        sheet = page.locator('[data-slot="sheet-content"]')
        expect(sheet).to_be_visible(timeout=15_000)
        return sheet

    def _organised_event(
        self,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
        summary: str,
        guests: list[str],
        days_ahead: int,
    ) -> dict[str, Any]:
        """An event the calendar's identity organizes, created without
        mailing anyone, so the only mail a test sees is what it causes."""
        resp = api_client.post(
            "/api/calendar/events",
            json={
                "calendar_id": calendar_collection["id"],
                "summary": summary,
                **_agenda_event_times(days_ahead),
                "attendees": [{"email": g} for g in guests],
                "notify": False,
            },
        )
        assert resp.status_code == 201, resp.text
        created = wait_for_event_synced(api_client, resp.json()["object_id"])
        assert created["organizer"] is not None
        return created

    def test_changing_the_guest_list_mails_each_guest_what_concerns_them(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        mailpit_http_url: str,
        calendar_collection: dict[str, Any],
        organizer_identity: dict[str, Any],
    ) -> None:
        """Guests of an existing event the person organizes can be added
        and removed in the editor; saving with mail invites the added,
        cancels for the removed and updates the one who stays -- each
        mail to exactly its own guest."""
        tag = uuid.uuid4().hex[:8]
        stays, leaves, joins = (f"{who}-{tag}@example.com" for who in ("stays", "leaves", "joins"))
        summary = f"Guest list {tag}"
        created = self._organised_event(
            api_client, calendar_collection, summary, [stays, leaves], 5
        )

        sheet = self._open_editor(page, app_server, created["object_id"])
        guests = sheet.get_by_label("Guests")
        expect(guests).to_be_enabled()
        guests.fill(f"{stays}, {joins}")
        sheet.get_by_role("button", name="Save", exact=True).click()

        dialog = page.get_by_test_id("event-change-dialog")
        expect(dialog.get_by_text(f"{joins} gets an invitation", exact=True)).to_be_visible(
            timeout=10_000
        )
        expect(dialog.get_by_text(f"{leaves} gets a cancellation", exact=True)).to_be_visible()
        expect(dialog.get_by_text(f"{stays} gets an update", exact=True)).to_be_visible()
        dialog.get_by_role("button", name="Save and mail 3 guests", exact=True).click()
        expect(page.get_by_text(re.compile(r"^Event updated\. Mailed 3 guests"))).to_be_visible(
            timeout=10_000
        )

        assert _recipients(
            wait_for_mailpit_message(mailpit_http_url, f"Invitation: {summary}")
        ) == {joins}
        assert _recipients(wait_for_mailpit_message(mailpit_http_url, f"Cancelled: {summary}")) == {
            leaves
        }
        assert _recipients(wait_for_mailpit_message(mailpit_http_url, f"Updated: {summary}")) == {
            stays
        }

        after = api_client.get(f"/api/calendar/events/{created['object_id']}").json()
        assert {a["email"].lower() for a in after["attendees"]} == {stays, joins}

    def test_a_change_saved_without_mailing_mails_nobody(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        mailpit_http_url: str,
        calendar_collection: dict[str, Any],
        organizer_identity: dict[str, Any],
    ) -> None:
        """Turning "Tell the guest by mail" off saves the change and sends
        nothing. The same change saved with mail afterwards arrives, so the
        missing first mail is silence, not a slow outbox."""
        tag = uuid.uuid4().hex[:8]
        guest = f"quiet-{tag}@example.com"
        created = self._organised_event(api_client, calendar_collection, f"Quiet {tag}", [guest], 6)

        silent_title = f"Quiet {tag} moved room"
        sheet = self._open_editor(page, app_server, created["object_id"])
        sheet.get_by_label("Title").fill(silent_title)
        sheet.get_by_role("button", name="Save", exact=True).click()
        dialog = page.get_by_test_id("event-change-dialog")
        dialog.get_by_role("switch", name="Tell the guest by mail").click()
        dialog.get_by_role("button", name="Save without mailing", exact=True).click()
        # The answer mailed nobody, so the toast names nobody.
        expect(page.get_by_text("Event updated", exact=True)).to_be_visible(timeout=10_000)
        wait_for(
            lambda: (
                api_client.get(f"/api/calendar/events/{created['object_id']}").json()["summary"]
                == silent_title
                or None
            ),
            description="Silent rename saved",
        )

        told_title = f"Quiet {tag} told"
        sheet = self._open_editor(page, app_server, created["object_id"])
        sheet.get_by_label("Title").fill(told_title)
        sheet.get_by_role("button", name="Save", exact=True).click()
        page.get_by_test_id("event-change-dialog").get_by_role(
            "button",
            name="Save and mail 1 guest",
            exact=True,
        ).click()
        assert _recipients(
            wait_for_mailpit_message(mailpit_http_url, f"Updated: {told_title}")
        ) == {guest}
        assert f"Updated: {silent_title}" not in _mailpit_subjects(mailpit_http_url)

    def test_deleting_without_mailing_sends_no_cancellation(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        mailpit_http_url: str,
        calendar_collection: dict[str, Any],
        organizer_identity: dict[str, Any],
    ) -> None:
        tag = uuid.uuid4().hex[:8]
        guest = f"kept-out-{tag}@example.com"
        quiet = self._organised_event(
            api_client, calendar_collection, f"Quiet delete {tag}", [guest], 7
        )
        told = self._organised_event(
            api_client, calendar_collection, f"Told delete {tag}", [guest], 7
        )

        for event, mail in ((quiet, False), (told, True)):
            # Opened on the Agenda by address: a switch of view by its tab
            # aborts the request the first view started.
            page.goto(
                f"{app_server}/calendar?view=agenda",
                wait_until="domcontentloaded",
                timeout=_BOOT_MS,
            )
            chip = event_chip(page, event["object_id"])
            expect(chip).to_be_visible(timeout=_BOOT_MS)
            chip.click()
            page.get_by_role("button", name="Delete", exact=True).click()
            dialog = page.get_by_test_id("event-change-dialog")
            if not mail:
                dialog.get_by_role("switch", name="Tell the guest by mail").click()
                dialog.get_by_role("button", name="Delete without mailing", exact=True).click()
                expect(page.get_by_text("Event deleted. Guests were not mailed.")).to_be_visible(
                    timeout=10_000
                )
            else:
                dialog.get_by_role("button", name="Delete and mail 1 guest", exact=True).click()
            expect(chip).to_be_hidden(timeout=_BOOT_MS)

        assert _recipients(
            wait_for_mailpit_message(mailpit_http_url, f"Cancelled: Told delete {tag}")
        ) == {guest}
        assert f"Cancelled: Quiet delete {tag}" not in _mailpit_subjects(mailpit_http_url)

    def _series_today(
        self,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
        hour: int,
        label: str,
    ) -> tuple[str, dict[str, Any], str]:
        """A weekly series of three starting today at `hour`, returning its
        object id, its first occurrence and its summary."""
        summary = f"{label} {uuid.uuid4()}"
        dtstart = datetime.now(timezone.utc).replace(hour=hour, minute=0, second=0, microsecond=0)
        month = dtstart.strftime("%Y-%m")
        resp = api_client.post(
            "/api/calendar/events",
            json={
                "calendar_id": calendar_collection["id"],
                "summary": summary,
                "dtstart": dtstart.isoformat(),
                "dtend": (dtstart + timedelta(minutes=30)).isoformat(),
                "rrule": "FREQ=WEEKLY;COUNT=3",
            },
        )
        assert resp.status_code == 201, resp.text
        object_id = resp.json()["object_id"]
        wait_for_event_synced(api_client, object_id)
        first = wait_for(
            lambda: next(
                (
                    e
                    for e in api_client.get(
                        "/api/calendar/events",
                        params={"month": month, "calendars": calendar_collection["id"]},
                    ).json()["events"]
                    if e["object_id"] == object_id
                    and e["dtstart"].startswith(dtstart.strftime("%Y-%m-%d"))
                ),
                None,
            ),
            description="First occurrence listed",
        )
        return object_id, first, summary

    def _drag_down_two_hours(self, page: Page, chip: Any) -> None:
        expect(chip).to_be_visible(timeout=15_000)
        center_in_grid_viewport(page, chip)
        box = chip.bounding_box()
        assert box is not None
        x = box["x"] + box["width"] / 2
        y = box["y"] + box["height"] / 2
        drag_by_pixels(page, x, y, x, y + 2 * _HOUR_HEIGHT_PX)

    def _occurrence(
        self,
        api_client: httpx.Client,
        object_id: str,
        recurrence_id: str,
    ) -> dict[str, Any]:
        resp = api_client.get(
            f"/api/calendar/events/{object_id}", params={"recurrence_id": recurrence_id}
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    def test_undo_of_a_moved_occurrence_puts_it_back_on_its_series(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """An occurrence that followed its series before the move goes back
        by revert: after Undo it is no longer an exception at all, not an
        exception that happens to sit at the old time."""
        object_id, first, _summary = self._series_today(
            api_client, calendar_collection, 14, "Undo revert"
        )

        page.goto(f"{app_server}/calendar")
        self._drag_down_two_hours(
            page, event_occurrence_chip(page, object_id, first["recurrence_id"])
        )
        page.get_by_role("button", name=re.compile(r"^Only this event")).click()
        # The toast shows once the move's answer is in, and its Undo lasts
        # six seconds.
        expect(page.get_by_text("Event moved", exact=True)).to_be_visible(timeout=10_000)
        page.get_by_role("button", name="Undo", exact=True).click()

        def _back() -> dict[str, Any] | None:
            now = self._occurrence(api_client, object_id, first["recurrence_id"])
            return now if not now["is_exception"] and not now["pending"] else None

        back = wait_for(_back, description="Occurrence reverted to its series")
        assert back["dtstart"] == first["dtstart"]

    def test_undo_of_a_moved_exception_keeps_its_earlier_change(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """An occurrence that already differed from its series (renamed
        here) gets only its times back: revert would also drop the
        rename."""
        object_id, first, summary = self._series_today(
            api_client, calendar_collection, 17, "Undo times"
        )
        renamed = f"{summary} renamed"
        resp = api_client.patch(
            f"/api/calendar/events/{object_id}",
            json={"summary": renamed, "scope": "this", "recurrence_id": first["recurrence_id"]},
        )
        assert resp.status_code == 200, resp.text
        wait_for(
            lambda: (lambda o: o if o["is_exception"] and not o["pending"] else None)(
                self._occurrence(api_client, object_id, first["recurrence_id"]),
            ),
            description="Rename stored",
        )

        page.goto(f"{app_server}/calendar")
        self._drag_down_two_hours(
            page, event_occurrence_chip(page, object_id, first["recurrence_id"])
        )
        page.get_by_role("button", name=re.compile(r"^Only this event")).click()
        # The toast shows once the move's answer is in, and its Undo lasts
        # six seconds.
        expect(page.get_by_text("Event moved", exact=True)).to_be_visible(timeout=10_000)
        page.get_by_role("button", name="Undo", exact=True).click()

        def _back() -> dict[str, Any] | None:
            now = self._occurrence(api_client, object_id, first["recurrence_id"])
            return now if now["dtstart"] == first["dtstart"] and not now["pending"] else None

        back = wait_for(_back, description="Earlier times back")
        assert back["is_exception"] is True
        assert back["summary"] == renamed

    def test_a_move_that_mailed_the_guests_offers_no_undo(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        mailpit_http_url: str,
        calendar_collection: dict[str, Any],
        organizer_identity: dict[str, Any],
    ) -> None:
        tag = uuid.uuid4().hex[:8]
        guest = f"moved-{tag}@example.com"
        summary = f"Moved and told {tag}"
        dtstart = datetime.now(timezone.utc).replace(hour=11, minute=0, second=0, microsecond=0)
        resp = api_client.post(
            "/api/calendar/events",
            json={
                "calendar_id": calendar_collection["id"],
                "summary": summary,
                "dtstart": dtstart.isoformat(),
                "dtend": (dtstart + timedelta(minutes=30)).isoformat(),
                "attendees": [{"email": guest}],
                "notify": False,
            },
        )
        assert resp.status_code == 201, resp.text
        created = wait_for_event_synced(api_client, resp.json()["object_id"])

        page.goto(f"{app_server}/calendar")
        self._drag_down_two_hours(page, event_chip(page, created["object_id"]))
        dialog = page.get_by_test_id("event-change-dialog")
        expect(dialog.get_by_text(f"{guest} gets an update", exact=True)).to_be_visible(
            timeout=10_000
        )
        dialog.get_by_role("button", name="Move and mail 1 guest", exact=True).click()

        expect(page.get_by_text(f"Event moved. Update sent to {guest}.")).to_be_visible(
            timeout=10_000
        )
        expect(page.get_by_role("button", name="Undo", exact=True)).to_have_count(0)
        assert _recipients(wait_for_mailpit_message(mailpit_http_url, f"Updated: {summary}")) == {
            guest
        }

    def test_a_calendars_reminders_can_be_switched_off_for_every_device(
        self,
        page: Page,
        app_server: str,
        api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        page.goto(f"{app_server}/calendar")
        page.get_by_role("button", name="Manage calendars", exact=True).click()
        page.get_by_role("button", name="Reminder settings for Work", exact=True).click()
        switch = page.get_by_role("switch", name="Reminders from this calendar")
        expect(switch).to_be_checked(timeout=10_000)
        expect(page.get_by_text("Off: its events never remind you, on any device.")).to_be_visible()
        try:
            switch.click()

            def _off() -> bool | None:
                listed = api_client.get("/api/calendars").json()
                cal = next(c for c in listed if c["id"] == calendar_collection["id"])
                return True if cal["notify_reminders"] is False else None

            wait_for(_off, description="notify_reminders stored off")
        finally:
            api_client.patch(
                f"/api/calendars/{calendar_collection['id']}", json={"notify_reminders": None}
            )


class TestCalendarNavigation:
    """View, date, scroll position and zoom -- none of this needs a
    synced calendar, so it runs against a bare app_server rather than
    sharing TestCalendarUi's DAV fixtures."""

    def test_switching_views_updates_the_url_and_survives_the_back_button(
        self, page: Page, app_server: str,
    ) -> None:
        """The regression this guards: view and date lived in a plain
        in-memory atom with no URL of their own, so a reload always
        landed back on the default view and the browser's back button
        did nothing -- switching from Week into Day left no trace to
        return from."""
        page.goto(f"{app_server}/calendar")
        expect(page).to_have_url(re.compile(r"[?&]view=week(&|$)"))

        page.get_by_role("tab", name="Day", exact=True).click()
        expect(page).to_have_url(re.compile(r"[?&]view=day(&|$)"))
        expect(page.get_by_role("tab", name="Day", exact=True)).to_have_attribute(
            "aria-selected", "true",
        )

        page.go_back()
        expect(page).to_have_url(re.compile(r"[?&]view=week(&|$)"))
        expect(page.get_by_role("tab", name="Week", exact=True)).to_have_attribute(
            "aria-selected", "true",
        )

    def test_a_day_reached_from_the_month_view_can_be_left_by_going_back(
        self, page: Page, app_server: str, api_client: httpx.Client,
        calendar_collection: dict[str, Any],
    ) -> None:
        """The concrete case named for this feature: jumping from the
        month view into a specific day, then going back, must return to
        the month view rather than landing somewhere else entirely.

        Crowds today's own cell with real events first -- every earlier
        test in this module anchors its own events to today too, so by
        the time this runs against the whole file that cell already
        holds several; recreating that here rather than relying on
        incidental leftovers from test order is what actually proves the
        fix rather than merely exercising an accidentally-empty cell."""
        today = datetime.now(timezone.utc).replace(hour=8, minute=0, second=0, microsecond=0)
        for i in range(8):
            resp = api_client.post(
                "/api/calendar/events",
                json={
                    "calendar_id": calendar_collection["id"],
                    "summary": f"Crowd {uuid.uuid4()}",
                    "dtstart": (today + timedelta(hours=i)).isoformat(),
                    "dtend": (today + timedelta(hours=i, minutes=30)).isoformat(),
                },
            )
            assert resp.status_code == 201, resp.text
            wait_for_event_synced(api_client, resp.json()["object_id"])

        page.goto(f"{app_server}/calendar")
        page.get_by_role("tab", name="Month", exact=True).click()
        expect(page).to_have_url(re.compile(r"[?&]view=month(&|$)"))

        # Today's own cell, not just "the first day-cell button": the
        # month grid is a virtualized, continuously scrolling list still
        # settling its render window right after a mount, and .first
        # picks up whatever week currently sits first in DOM order --
        # liable to be unmounted and replaced mid-click. Today's date is
        # always inside the render window the anchor date opens with.
        today_iso = page.evaluate(
            "() => { const d = new Date(); "
            "return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') "
            "+ '-' + String(d.getDate()).padStart(2, '0'); }"
        )
        day_cell = page.locator(f'div[data-date="{today_iso}"]')
        expect(day_cell).to_be_visible(timeout=15_000)
        expect(day_cell.locator('[data-testid="event"]').first).to_be_visible(timeout=15_000)
        # Not a plain .click() -- that lands at the cell's centre, which
        # every earlier test in this module's own day can have crowded
        # with event chips by the time this runs, and each of those stops
        # its own click from ever reaching the cell's onClick at all. The
        # cell's day-number header is a fixed DAY_HEADER_HEIGHT strip at
        # its very top that no event chip or all-day spanning bar is ever
        # laid out over (month-week-row.tsx), so a click anchored there
        # always reaches the cell itself regardless of how many events
        # today holds.
        day_cell.click(position={"x": 8, "y": 8})
        expect(page).to_have_url(re.compile(r"[?&]view=day(&|$)"))

        page.go_back()
        expect(page).to_have_url(re.compile(r"[?&]view=month(&|$)"))

    def test_month_year_picker_jumps_to_a_chosen_month(
        self, page: Page, app_server: str,
    ) -> None:
        """Clicking the header title opens a month grid for the current
        year first; clicking the year switches to a year grid."""
        page.goto(f"{app_server}/calendar")
        page.get_by_role("tab", name="Month", exact=True).click()

        current_year = page.evaluate("new Date().getFullYear()")
        target_year = current_year - 1

        page.get_by_test_id("calendar-toolbar-title").click()
        page.get_by_role("button", name=str(current_year), exact=True).click()
        page.get_by_role("button", name=str(target_year), exact=True).click()
        page.get_by_role("button", name="Mar", exact=True).click()

        expect(page.get_by_test_id("calendar-toolbar-title")).to_have_text(
            f"March {target_year}", timeout=10_000,
        )

    def test_month_year_picker_writes_the_url_through_the_year_grid(
        self, page: Page, app_server: str,
    ) -> None:
        """The regression this guards, its reported shape: jumping
        through the decade/year grid before picking a month left the URL
        holding the *previous* pick rather than the new one, while the
        title (calendarDateAtom, read straight into the toolbar) updated
        at once -- so a reload or the back button lands on the wrong
        month. A plain month pick with the year untouched writes the URL
        fine, which is why that shorter path alone does not catch this."""
        page.goto(f"{app_server}/calendar?view=month&date=2026-09-05")
        expect(page.get_by_test_id("calendar-toolbar-title")).to_have_text(
            "September 2026", timeout=15_000,
        )

        page.get_by_test_id("calendar-toolbar-title").click()
        page.get_by_role("button", name="Mar", exact=True).click()
        expect(page.get_by_test_id("calendar-toolbar-title")).to_have_text(
            "March 2026", timeout=10_000,
        )
        expect(page).to_have_url(re.compile(r"[?&]date=2026-03-01(&|$)"), timeout=10_000)

        page.get_by_test_id("calendar-toolbar-title").click()
        page.get_by_role("button", name="2026", exact=True).click()
        page.get_by_role("button", name="2020", exact=True).click()
        page.get_by_role("button", name="Mar", exact=True).click()

        expect(page.get_by_test_id("calendar-toolbar-title")).to_have_text(
            "March 2020", timeout=10_000,
        )
        expect(page).to_have_url(re.compile(r"[?&]date=2020-03-01(&|$)"), timeout=10_000)

    def test_month_year_picker_writes_the_url_across_a_reload(
        self, page: Page, app_server: str,
    ) -> None:
        """The regression this guards, its reported shape: a picker pick
        made right after a reload left the URL holding the *previous*
        pick, under a title showing the new one -- so the picked month
        never entered history and Back skipped straight past it to
        whatever came before."""
        page.goto(f"{app_server}/calendar?view=month&date=2026-10-23")
        expect(page.get_by_test_id("calendar-toolbar-title")).to_have_text(
            "October 2026", timeout=15_000,
        )

        page.get_by_test_id("calendar-toolbar-title").click()
        page.get_by_role("button", name="Nov", exact=True).click()
        expect(page.get_by_test_id("calendar-toolbar-title")).to_have_text(
            "November 2026", timeout=10_000,
        )
        expect(page).to_have_url(re.compile(r"[?&]date=2026-11-01(&|$)"), timeout=10_000)

        page.reload()
        expect(page.get_by_test_id("calendar-toolbar-title")).to_have_text(
            "November 2026", timeout=15_000,
        )

        page.get_by_test_id("calendar-toolbar-title").click()
        page.get_by_role("button", name="Jan", exact=True).click()
        expect(page.get_by_test_id("calendar-toolbar-title")).to_have_text(
            "January 2026", timeout=10_000,
        )
        expect(page).to_have_url(re.compile(r"[?&]date=2026-01-01(&|$)"), timeout=10_000)

        page.go_back()
        expect(page.get_by_test_id("calendar-toolbar-title")).to_have_text(
            "November 2026", timeout=10_000,
        )

    def test_time_grid_scroll_position_persists_across_view_changes(
        self, page: Page, app_server: str,
    ) -> None:
        """The regression this guards: the day/week grid always scrolled
        to a fixed 08:00 (or an hour before now) on every mount, so
        leaving a view and coming back -- even switching from week to
        day on the same date -- lost exactly where the reader was."""
        page.goto(f"{app_server}/calendar")
        page.get_by_role("tab", name="Day", exact=True).click()
        scroller = page.locator('[data-testid="time-grid-scroll"]')
        expect(scroller).to_be_visible(timeout=15_000)

        scroller.evaluate("(el) => { el.scrollTop = 500; }")
        # Past the debounce that keeps the persisted write off every
        # scroll frame.
        page.wait_for_timeout(600)

        page.get_by_role("tab", name="Month", exact=True).click()
        page.get_by_role("tab", name="Week", exact=True).click()

        restored = page.locator('[data-testid="time-grid-scroll"]')
        expect(restored).to_be_visible(timeout=15_000)
        scroll_top = restored.evaluate("(el) => el.scrollTop")
        assert abs(scroll_top - 500) < 5, f"expected scrollTop near 500, got {scroll_top}"

    def test_ctrl_wheel_zooms_the_time_grid_and_the_zoom_persists(
        self, page: Page, app_server: str,
    ) -> None:
        page.goto(f"{app_server}/calendar")
        page.get_by_role("tab", name="Day", exact=True).click()
        scroller = page.locator('[data-testid="time-grid-scroll"]')
        expect(scroller).to_be_visible(timeout=15_000)

        box = scroller.bounding_box()
        assert box is not None
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.keyboard.down("Control")
        page.mouse.wheel(0, -600)
        page.keyboard.up("Control")
        page.wait_for_timeout(300)

        zoom = stored(page, "mailverdict:calendar-zoom")
        assert zoom is not None, "zoom was never persisted"
        assert zoom > 1.0, f"expected zoom > 1.0 after zooming in, got {zoom}"
