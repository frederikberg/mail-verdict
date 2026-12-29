"""
Calendar reminders as alerts: a row for every reminder of the next 48 hours,
kept equal to what the calendar says, and its push at the reminder's time.

Rows follow the calendar. A person's wanted set is every reminder id
(calendar/reminders.py) of an occurrence the events API marks `reminds`,
read through the events API itself (api/calendar_events.py's list_events,
under the person's scope), so the expansion, the predicate and the zone of
an all-day event are the API's own. sync_user brings the person's reminder
rows to that set:

- an id firing between WANTED_SINCE ago and WANTED_AHEAD ahead without a row
  gets one: kind `reminder`, deliver_at its firing time, dedupe_key
  `reminder:<reminder id>`. A reminder added more than a minute after its
  time is never inserted, so it never fires late;
- an undelivered row whose id no occurrence carries any more is deleted;
  a delivered one is dismissed, which withdraws its banner on every device
  (the alert id and the reminder id ride in later pushes' `resolved`);
- a delivered row is dismissed once its event is over: at the event's end,
  and never sooner than RESOLVE_AFTER_FIRING after it fired.

The id carries the firing time, so a moved event reminds again at its new
time, also after the old time fired; declined and accepted again, the rows
go and come back the same way. A listing the events API had to cut short
(`truncated`) inserts but removes nothing. Rows are written only for a
person with a device that takes reminders (push_subscriptions.
reminders_enabled), since nothing else receives them; rows already there
keep following the calendar either way.

ReminderProducer runs sync_user for a person when an event, a calendar or an
account of theirs changes on the DAV side (server.py's PostIMAP events), when
one of their devices turns reminders on or reports a new zone (api/alerts.py),
when a change or cancellation of an event of theirs arrives by mail to be
confirmed (calendar/intake.py), and for everyone on a sweep (config
alerts.reminder_sweep_interval_seconds), which also notices what changes
without an event of its own: a calendar's reminder switch, a spam verdict, a
held cancellation's mail deleted, the end of an event. Each pass runs under
_PRODUCER_LOCK_KEY. When a change touches an event with a reminder row, or a
pending reminder goes, the person's phones get the silent wake
(relay.schedule_read_sync) that makes them rebuild their own copies. The same
passes settle the person's invitation alerts (alerts/calendar_invitations.py
settle_user), which follow the calendar the same way.

The delivery timer (_DELIVERY_LOCK_KEY, config
alerts.reminder_delivery_interval_seconds) claims rows whose deliver_at has
come (idx_alerts_due, FOR UPDATE SKIP LOCKED), reads the occurrence again
through the events API and hands the row to the existing delivery
(alerts/dispatch.py) with the event's keys and the push's life
(push_ttl_seconds). A row whose occurrence no longer carries its id, no
longer reminds, or whose push would no longer be alive (a server that was
down over its time) is deleted unsent.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from mail_verdict.alerts import calendar_invitations
from mail_verdict.alerts.calendar_text import person_zone, span_text
from mail_verdict.alerts.dispatch import deliver_alert
from mail_verdict.alerts.resolve import announce_alerts_dismissed
from mail_verdict.auth.scope import Scope
from mail_verdict.background.people import opened
from mail_verdict.database.models import Alert, DavAccountOwner
from mail_verdict.database.repository import REMINDER_DEDUPE_PREFIX, PushSubscriptionRepository
from mail_verdict.push.relay import get_relay_client_if_ready
from mail_verdict.push.send import PushContent
from mail_verdict.queue.notify import ReconciliationTimer
from mail_verdict.seal.keys import unlocked

if TYPE_CHECKING:
    from mail_verdict.api.event_ring import EventRing
    from mail_verdict.api.schemas import EventInstanceOut, EventReminder
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.push.vapid import VapidKeyRepository

logger = logging.getLogger(__name__)

KIND = "reminder"

# The reminders a phone also keeps its own copy of are those of the next 48
# hours; a reminder whose time passed more than a minute ago is not sent.
WANTED_AHEAD = timedelta(hours=48)
WANTED_SINCE = timedelta(seconds=60)

# A delivered reminder stays live at least this long after it fired, so the
# banner of a reminder at an event's end (or of an event without length) is
# not withdrawn the moment it shows. The same as a push's shortest life.
RESOLVE_AFTER_FIRING = timedelta(seconds=300)

# A reminder's push lives until five minutes after the event's start, never
# less than _TTL_MIN nor more than _TTL_MAX; an all-day event's, _TTL_MAX.
_TTL_AFTER_START = timedelta(seconds=300)
_TTL_MIN_SECONDS = 300
_TTL_MAX_SECONDS = 3600

# Events are read from a little before today: a delivered row is found
# while its event lasts, and a reminder up to this long after an event's
# start still fires.
_READ_BEFORE = timedelta(days=2)

# Distinct from every other advisory lock in the package (test_lock_keys).
_PRODUCER_LOCK_KEY = 761_036_500
_DELIVERY_LOCK_KEY = 761_036_600

_DELIVERY_BATCH = 50
# A burst of DAV events (a sync writing many objects) folds into one pass.
_SETTLE_SECONDS = 1.0
# Another replica holds the producer's lock: try again after this long.
_LOCKED_RETRY_SECONDS = 5.0

# A meeting link longer than this is left out of the push, which has to fit
# the relay's blob size beside the rest.
_MAX_LINK_CHARS = 1000
_MAX_PLACE_CHARS = 200

# Ends the words of a reminder whose event the organizer changed by a mail
# the person has not confirmed: the time and place shown are the old ones.
HELD_CHANGE_NOTE = "the organizer changed this, not applied yet"

_URL_PATTERN = re.compile(r"\bhttps?://[^\s<>\"]+", re.IGNORECASE)
_URL_TRAILING = re.compile(r"[.,;:!?)\]'}]+$")
# The video-meeting services the web's event page offers a Join button for
# (ui/src/lib/links.ts, MEETING_HOSTS).
_MEETING_HOSTS = (
    re.compile(r"(^|\.)meet\.google\.com$"),
    re.compile(r"(^|\.)zoom\.us$"),
    re.compile(r"(^|\.)teams\.(microsoft|live)\.com$"),
    re.compile(r"(^|\.)webex\.com$"),
    re.compile(r"(^|\.)meet\.jit\.si$"),
    re.compile(r"(^|\.)whereby\.com$"),
)



# ---------------------------------------------------------------- the pure rules


@dataclass(frozen=True)
class Wanted:
    """One firing the calendar currently gives a person.

    Attributes:
        reminder_id: Its id (calendar/reminders.py)
        fires_at: When it fires, in UTC
        instance: The occurrence, as the events API lists it
        resolves_at: When its delivered row is dismissed
    """

    reminder_id: str
    fires_at: datetime
    instance: EventInstanceOut
    resolves_at: datetime


@dataclass(frozen=True)
class OpenRow:
    """A reminder row nobody has dismissed yet."""

    id: uuid.UUID
    reminder_id: str
    delivered: bool


@dataclass
class Plan:
    """What sync_user writes: rows to insert, delete and dismiss."""

    insert: list[Wanted] = field(default_factory=list)
    delete: list[uuid.UUID] = field(default_factory=list)
    dismiss: list[uuid.UUID] = field(default_factory=list)


def event_ends_at(instance: EventInstanceOut, zone: tzinfo) -> datetime:
    """When an occurrence is over for the person, in UTC: a timed one at its
    end, an all-day one at midnight after its last day in `zone`."""
    if not instance.all_day:
        return instance.dtend.astimezone(UTC)
    day = instance.dtend.astimezone(UTC).date()
    return datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(UTC)


def wanted_firings(events: Iterable[EventInstanceOut], zone: tzinfo) -> dict[str, Wanted]:
    """Every firing of every occurrence that reminds, whenever it fires.

    Args:
        events: Occurrences as the events API lists them
        zone: The person's zone, the one the API placed all-day times in
    """
    wanted: dict[str, Wanted] = {}
    for instance in events:
        if not instance.reminds:
            continue
        ends_at = event_ends_at(instance, zone)
        for reminder in instance.reminders:
            if reminder.id is None or reminder.fires_at is None:
                continue
            fires_at = reminder.fires_at.astimezone(UTC)
            wanted.setdefault(reminder.id, Wanted(
                reminder_id=reminder.id, fires_at=fires_at, instance=instance,
                resolves_at=max(ends_at, fires_at + RESOLVE_AFTER_FIRING),
            ))
    return wanted


def plan_rows(
    wanted: Mapping[str, Wanted], rows: Iterable[OpenRow], now: datetime, *,
    complete: bool, may_insert: bool,
) -> Plan:
    """
    The writes that bring a person's open reminder rows to what the
    calendar wants (module docstring).

    Args:
        wanted: wanted_firings() of the person's events
        rows: Their reminder rows not yet dismissed
        now: The current time
        complete: Whether `wanted` holds every event (a listing cut short
            must not remove a row whose event it merely did not reach)
        may_insert: Whether new rows are written at all
    """
    plan = Plan()
    open_ids = set()
    for row in rows:
        open_ids.add(row.reminder_id)
        current = wanted.get(row.reminder_id)
        if current is None:
            if complete:
                (plan.dismiss if row.delivered else plan.delete).append(row.id)
        elif row.delivered and now >= current.resolves_at:
            plan.dismiss.append(row.id)
    if may_insert:
        plan.insert = [
            w for w in wanted.values()
            if w.reminder_id not in open_ids
            and now - WANTED_SINCE <= w.fires_at <= now + WANTED_AHEAD
        ]
    return plan


def push_ttl_seconds(*, start: datetime, all_day: bool, now: datetime) -> int:
    """How long a reminder's push may wait for its device: until five
    minutes after the event's start, at least five minutes and at most an
    hour; an all-day event's, an hour."""
    if all_day:
        return _TTL_MAX_SECONDS
    remaining = (start + _TTL_AFTER_START - now).total_seconds()
    return int(min(max(remaining, _TTL_MIN_SECONDS), _TTL_MAX_SECONDS))


def push_still_alive(*, fires_at: datetime, start: datetime, all_day: bool, now: datetime) -> bool:
    """Whether the push sent at a reminder's time would still be alive now:
    what decides if a row found overdue is sent late or not at all."""
    life = push_ttl_seconds(start=start, all_day=all_day, now=fires_at)
    return now < fires_at + timedelta(seconds=life)


def meeting_link(*texts: str | None) -> str | None:
    """The first video-meeting link in the given texts (the web's
    findMeetingLink), or None."""
    for text in texts:
        if not text:
            continue
        for match in _URL_PATTERN.finditer(text):
            url = _URL_TRAILING.sub("", match.group(0))
            try:
                host = (urlsplit(url).hostname or "").lower()
            except ValueError:
                continue
            if any(pattern.search(host) for pattern in _MEETING_HOSTS):
                return url
    return None


def when_text(instance: EventInstanceOut, zone: tzinfo, now: datetime) -> str:
    """When an occurrence takes place (alerts/calendar_text.py), in `zone`."""
    return span_text(instance.dtstart, instance.dtend, instance.all_day, zone, now)


def fallback_text(instance: EventInstanceOut, zone: tzinfo, now: datetime) -> tuple[str, str]:
    """The title and body a push carries for a phone that cannot open it:
    the event's title, then when and where it is, and that the organizer
    changed it when that change is held for the person to confirm."""
    body = when_text(instance, zone, now)
    if instance.location:
        body = f"{body} · {instance.location}"
    if instance.held_change == "change":
        body = f"{body} · {HELD_CHANGE_NOTE}"
    return instance.summary or "(no title)", body


def reminder_url(instance: EventInstanceOut, zone: tzinfo) -> str:
    """Where the alert opens on the web: the day of the occurrence."""
    if instance.all_day:
        day = instance.dtstart.astimezone(UTC).date()
    else:
        day = instance.dtstart.astimezone(zone).date()
    return f"/calendar?view=day&date={day.isoformat()}"


def push_fields(instance: EventInstanceOut, reminder: EventReminder) -> dict[str, Any]:
    """The keys a reminder's push carries beside every alert's: the
    occurrence and the firing, times as the events API writes them, and
    `held_change` ("change") only for an occurrence whose change by the
    organizer waits for the person's confirmation."""
    listed = instance.model_dump(mode="json", include={"dtstart", "dtend"})
    link = meeting_link(instance.url, instance.location, instance.description)
    place = instance.location
    if place is not None and len(place) > _MAX_PLACE_CHARS:
        place = place[: _MAX_PLACE_CHARS - 1] + "…"
    held = {"held_change": instance.held_change} if instance.held_change is not None else {}
    return {
        "object_id": str(instance.object_id),
        "recurrence_id": instance.recurrence_id,
        "uid": instance.uid,
        "reminder_id": reminder.id,
        "fires_at": reminder.model_dump(mode="json", include={"fires_at"})["fires_at"],
        "start": listed["dtstart"],
        "end": listed["dtend"],
        "all_day": instance.all_day,
        "place": place,
        "link": link if link is not None and len(link) <= _MAX_LINK_CHARS else None,
        **held,
    }


# ---------------------------------------------------------------- the database side


def _events_window(now: datetime, lead_days: int) -> tuple[date, date]:
    """The days the events API is asked for: from a little before today up
    to the last day a reminder of the next 48 hours can belong to."""
    first = (now - _READ_BEFORE).date()
    last = (now + WANTED_AHEAD + timedelta(days=lead_days)).date()
    return first, last + timedelta(days=1)


@dataclass
class SyncResult:
    """What one sync_user pass wrote."""

    inserted: list[uuid.UUID] = field(default_factory=list)
    deleted: list[uuid.UUID] = field(default_factory=list)
    dismissed: list[uuid.UUID] = field(default_factory=list)
    # Whether a change named by the caller touched one of the person's
    # reminders (a row before or after this pass, or one now wanted).
    touched_changed: bool = False


async def sync_user(
    db: DatabaseConnection, user_id: uuid.UUID, now: datetime, *,
    lead_days: int, event_ring: EventRing | None = None,
    changed_objects: frozenset[uuid.UUID] = frozenset(),
) -> SyncResult | None:
    """
    Bring one person's reminder rows to what their calendars say, announce
    the dismissals and wake their phones when a change touched a reminder.

    Args:
        db: Database connection
        user_id: The person
        now: The current time
        lead_days: config alerts.reminder_lead_days
        event_ring: Where open pages hear of dismissals; None skips them
        changed_objects: Events whose change caused this pass

    Returns:
        What was written, or None when the events could not be read (the
        rows are then left as they are)
    """
    # Imported here: the events API imports the alerts package's neighbours.
    from mail_verdict.api.calendar_events import list_events

    scope = await Scope.for_user(db, user_id)
    first, end = _events_window(now, lead_days)
    try:
        listed = await list_events(None, None, None, scope, start=first, end=end)
    except HTTPException as exc:
        logger.warning(
            "Reminders not brought up to date: events unreadable",
            extra={"user_id": str(user_id), "status": exc.status_code},
        )
        return None
    zone = await person_zone(db, user_id)
    wanted = wanted_firings(listed.events, zone)
    may_insert = user_id in await PushSubscriptionRepository(db).reminder_user_ids()

    result = SyncResult()
    async with db.session() as session:
        rows = (
            await session.execute(
                select(Alert.id, Alert.dedupe_key, Alert.delivered_at, Alert.object_id)
                .where(
                    Alert.kind == KIND, Alert.user_id == user_id, Alert.dismissed_at.is_(None),
                )
                .with_for_update()
            )
        ).all()
        open_rows = [
            OpenRow(
                id=row.id, reminder_id=row.dedupe_key.removeprefix(REMINDER_DEDUPE_PREFIX),
                delivered=row.delivered_at is not None,
            )
            for row in rows
        ]
        plan = plan_rows(
            wanted, open_rows, now, complete=not listed.truncated, may_insert=may_insert,
        )
        for item in plan.insert:
            title, body = fallback_text(item.instance, zone, now)
            inserted = await session.scalar(
                pg_insert(Alert)
                .values(
                    kind=KIND, deliver_at=item.fires_at, title=title, body=body,
                    url=reminder_url(item.instance, zone),
                    dedupe_key=REMINDER_DEDUPE_PREFIX + item.reminder_id,
                    object_id=item.instance.object_id,
                    recurrence_id=item.instance.recurrence_id, user_id=user_id,
                )
                .on_conflict_do_nothing(index_elements=["dedupe_key"])
                .returning(Alert.id)
            )
            if inserted is not None:
                result.inserted.append(inserted)
        if plan.delete:
            await session.execute(delete(Alert).where(Alert.id.in_(plan.delete)))
            result.deleted = list(plan.delete)
        if plan.dismiss:
            await session.execute(
                update(Alert).where(Alert.id.in_(plan.dismiss)).values(dismissed_at=now)
            )
            result.dismissed = list(plan.dismiss)
        await session.commit()

    in_window = {
        w.instance.object_id for w in wanted.values()
        if now - WANTED_SINCE <= w.fires_at <= now + WANTED_AHEAD
    }
    touched = {row.object_id for row in rows} | in_window
    result.touched_changed = bool(changed_objects & touched)

    if result.dismissed:
        # Also schedules the silent wake.
        await announce_alerts_dismissed(db, event_ring, result.dismissed)
    if result.deleted or result.touched_changed:
        relay = get_relay_client_if_ready()
        if relay is not None:
            relay.schedule_read_sync(db, str(user_id))
    if result.inserted or result.deleted or result.dismissed:
        logger.info(
            "Reminder alerts brought up to date",
            extra={
                "user_id": str(user_id), "inserted": len(result.inserted),
                "deleted": len(result.deleted), "dismissed": len(result.dismissed),
            },
        )
    return result


async def _current_firing(
    db: DatabaseConnection, row: Alert,
) -> tuple[EventInstanceOut, EventReminder] | None:
    """The occurrence a reminder row names, read again, and its reminder
    with the row's id -- None when the occurrence is gone, no longer
    reminds or no longer fires at that time."""
    from mail_verdict.api.calendar_events import get_event

    if row.user_id is None or row.object_id is None:
        return None
    reminder_id = row.dedupe_key.removeprefix(REMINDER_DEDUPE_PREFIX)
    scope = await Scope.for_user(db, row.user_id)
    try:
        instance = await get_event(row.object_id, row.recurrence_id, scope, tz=None)
    except HTTPException:
        return None
    if not instance.reminds:
        return None
    reminder = next((r for r in instance.reminders if r.id == reminder_id), None)
    return None if reminder is None else (instance, reminder)


async def deliver_due_once(
    db: DatabaseConnection, event_ring: EventRing | None,
    vapid_repo: VapidKeyRepository | None, now: datetime,
) -> list[uuid.UUID]:
    """One pass of the delivery timer, over everybody who is unlocked and has
    a reminder due. Returns the ids of the rows delivered."""
    async with db.session() as session:
        people = (await session.scalars(
            select(Alert.user_id).where(
                Alert.kind == KIND, Alert.delivered_at.is_(None), Alert.dismissed_at.is_(None),
                Alert.deliver_at <= now, Alert.user_id.in_(unlocked().ready_people()),
            ).distinct()
        )).all()
    delivered: list[uuid.UUID] = []
    for user_id in people:
        assert user_id is not None
        try:
            async with opened(db, user_id):
                delivered += await _deliver_due_of(db, event_ring, vapid_repo, now, user_id)
        except Exception:
            logger.exception(
                "Delivering a person's reminders failed", extra={"user_id": str(user_id)},
            )
    return delivered


async def _deliver_due_of(
    db: DatabaseConnection, event_ring: EventRing | None,
    vapid_repo: VapidKeyRepository | None, now: datetime, user_id: uuid.UUID,
) -> list[uuid.UUID]:
    """
    One person's part of the pass, with their content open: every reminder row whose time has come
    is checked against its occurrence once more and delivered, or deleted
    unsent (module docstring).

    Returns:
        The ids of the rows delivered
    """
    delivered: list[tuple[Alert, PushContent]] = []
    dropped: list[uuid.UUID] = []
    async with db.session() as session:
        due = (
            await session.execute(
                select(Alert)
                .where(
                    Alert.kind == KIND, Alert.delivered_at.is_(None),
                    Alert.dismissed_at.is_(None), Alert.deliver_at <= now,
                    Alert.user_id == user_id,
                )
                .order_by(Alert.deliver_at)
                .limit(_DELIVERY_BATCH)
                .with_for_update(skip_locked=True)
            )
        ).scalars().all()
        for row in due:
            current = await _current_firing(db, row)
            if current is None:
                dropped.append(row.id)
                continue
            instance, reminder = current
            assert reminder.fires_at is not None
            start = instance.dtstart.astimezone(UTC)
            if not push_still_alive(
                fires_at=reminder.fires_at, start=start, all_day=instance.all_day, now=now,
            ):
                dropped.append(row.id)
                continue
            assert row.user_id is not None
            zone = await person_zone(db, row.user_id)
            row.title, row.body = fallback_text(instance, zone, now)
            row.url = reminder_url(instance, zone)
            row.delivered_at = now
            delivered.append((row, PushContent(
                fields=push_fields(instance, reminder),
                ttl_seconds=push_ttl_seconds(start=start, all_day=instance.all_day, now=now),
            )))
        if dropped:
            await session.execute(delete(Alert).where(Alert.id.in_(dropped)))
        await session.commit()

    for alert, content in delivered:
        await deliver_alert(db, event_ring, vapid_repo, alert, content)
    if delivered or dropped:
        logger.info(
            "Reminder delivery pass", extra={"delivered": len(delivered), "dropped": len(dropped)},
        )
    return [alert.id for alert, _ in delivered]


def build_reminder_delivery_timer(
    db: DatabaseConnection, event_ring: EventRing | None,
    vapid_repo: VapidKeyRepository | None, interval_seconds: float,
) -> ReconciliationTimer:
    """The advisory-locked periodic pass that delivers due reminders."""

    async def _callback() -> None:
        await deliver_due_once(db, event_ring, vapid_repo, datetime.now(UTC))

    return ReconciliationTimer(db, _DELIVERY_LOCK_KEY, _callback, interval_seconds)


class ReminderProducer:
    """Runs sync_user for whoever needs it: a person named by a change at
    once (folded over _SETTLE_SECONDS), and everyone on the sweep. Each pass
    also settles the invitation alerts (alerts/calendar_invitations.py) of
    the people it was named, and on the sweep of everyone with one open."""

    def __init__(
        self, db: DatabaseConnection, event_ring: EventRing | None, *,
        sweep_interval_seconds: float, lead_days: int,
    ) -> None:
        self._db = db
        self._event_ring = event_ring
        self._sweep_interval = sweep_interval_seconds
        self._lead_days = lead_days
        self._dirty: dict[uuid.UUID, set[uuid.UUID]] = {}
        self._sweep_due = True
        # Wakes the loop for a change, and for somebody whose keys arrive.
        self._arrivals = unlocked().arrivals()
        self._task: asyncio.Task[None] | None = None
        self._lock = ReconciliationTimer(db, _PRODUCER_LOCK_KEY, self._pass, sweep_interval_seconds)

    def note_user(self, user_id: uuid.UUID, object_id: uuid.UUID | None = None) -> None:
        """Bring this person's reminders up to date soon; `object_id` is the
        event whose change asks for it."""
        objects = self._dirty.setdefault(user_id, set())
        if object_id is not None:
            objects.add(object_id)
        self._arrivals.nudge()

    async def note_dav_account(
        self, dav_account_id: uuid.UUID, object_id: uuid.UUID | None = None,
    ) -> None:
        """note_user() for whoever owns a DAV account; nobody for one
        without an owner."""
        async with self._db.session() as session:
            owner = await session.scalar(
                select(DavAccountOwner.user_id).where(
                    DavAccountOwner.dav_account_id == dav_account_id,
                )
            )
        if owner is not None:
            self.note_user(owner, object_id)

    def request_sweep(self) -> None:
        """Bring everyone's reminders up to date soon -- after a gap in
        which changes may have gone unheard."""
        self._sweep_due = True
        self._arrivals.nudge()

    async def run_once(self) -> bool:
        """One pass now, under the producer's lock: the people noted so far,
        and everyone when a sweep is due. False when another replica held
        the lock; nothing noted is lost then."""
        return await self._lock.run_once()

    async def _pass(self) -> None:
        now = datetime.now(UTC)
        dirty, self._dirty = self._dirty, {}
        sweep, self._sweep_due = self._sweep_due, False
        people = {user: frozenset(objects) for user, objects in dirty.items()}
        invited = set(dirty)
        if sweep:
            for user in await self._sweep_people():
                people.setdefault(user, frozenset())
            invited |= await calendar_invitations.people_with_open_alerts(self._db)
        # Somebody locked is brought up to date the moment their keys arrive.
        here = set(unlocked().ready_people())
        for user, objects in people.items():
            if user not in here:
                continue
            try:
                async with opened(self._db, user):
                    await sync_user(
                        self._db, user, now, lead_days=self._lead_days,
                        event_ring=self._event_ring, changed_objects=objects,
                    )
            except Exception:
                logger.exception("Reminder alerts of a person failed", extra={"user_id": str(user)})
        for user in invited & here:
            try:
                async with opened(self._db, user):
                    await calendar_invitations.settle_user(
                        self._db, user, event_ring=self._event_ring,
                    )
            except Exception:
                logger.exception(
                    "Invitation alerts of a person failed", extra={"user_id": str(user)},
                )

    async def _sweep_people(self) -> set[uuid.UUID]:
        """Everyone with a device that takes reminders, and everyone with a
        reminder row still open."""
        async with self._db.session() as session:
            with_rows = {
                user_id for user_id in (await session.execute(
                    select(Alert.user_id)
                    .where(Alert.kind == KIND, Alert.dismissed_at.is_(None))
                    .distinct()
                )).scalars().all()
                if user_id is not None
            }
        return with_rows | await PushSubscriptionRepository(self._db).reminder_user_ids()

    async def start(self) -> None:
        """Start the loop; the first pass is a sweep."""
        self._task = asyncio.create_task(self._loop(), name="reminder-producer")

    async def stop(self) -> None:
        """Stop the loop."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        next_sweep = time.monotonic()
        while True:
            arrived = await self._arrivals.wait(max(0.0, next_sweep - time.monotonic()))
            for user in arrived:
                self._dirty.setdefault(user, set())
            if self._dirty:
                await asyncio.sleep(_SETTLE_SECONDS)
            if time.monotonic() >= next_sweep:
                self._sweep_due = True
            sweep = self._sweep_due
            try:
                ran = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Reminder producer pass raised")
                ran = True
            if not ran:
                # Another replica's pass; what this one was asked to do is
                # still noted, so try again shortly.
                await asyncio.sleep(_LOCKED_RETRY_SECONDS)
                self._arrivals.nudge()
                continue
            if sweep:
                next_sweep = time.monotonic() + self._sweep_interval


_producer: ReminderProducer | None = None


def init_reminder_producer(producer: ReminderProducer) -> None:
    """Make the process's producer reachable from the routes that notify it."""
    global _producer
    _producer = producer


def get_reminder_producer_if_ready() -> ReminderProducer | None:
    """The process's producer, or None outside a running server."""
    return _producer


def reset_reminder_producer() -> None:
    """Forget the process's producer."""
    global _producer
    _producer = None
