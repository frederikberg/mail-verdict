"""
Calendar event API endpoints -- dav_objects of kind='calendar'.

GET    /api/calendar/events                  -- instances in a month or a range of days, expanded
GET    /api/calendar/events/:id               -- one instance
POST   /api/calendar/events                   -- create
PATCH  /api/calendar/events/:id                -- edit (scope=this|following|all)
DELETE /api/calendar/events/:id                -- delete/cancel
POST   /api/calendar/events/:id/respond        -- RSVP

Requires PostIMAP >= 1.6.0 -- see postimap/contract.py's MIN_DAV_SERVICE_VERSION.

scope="following" (splitting a series into two, RFC 5546's
RANGE=THISANDFUTURE) is not implemented -- rejected with 422 rather than
silently treated as scope="this", per the design's own rule that an
unsupported scope must never be accepted and ignored.

POST /api/calendar/events/:id/occurrences/:rid/revert -- one occurrence back to its series

POST honours tz -- an IANA zone name (e.g. "Europe/Berlin") DTSTART/DTEND
are bound to, so the stored event carries a named-zone TZID rather than
only a fixed UTC offset. PATCH rejects tz outright (422) rather than
accept and silently drop it: re-timezoning an existing event without also
moving dtstart/dtend has no settled meaning here, unlike a fresh create,
where there is no existing wall-clock reading to reconcile against. An
edit keeps whatever zone the event is already bound to and writes its new
instants against that, so a series does not need tz to stay correct
across a daylight-saving change.

Guests are mailed by this application itself (SCHEDULE-AGENT=CLIENT on
every line), and only for an event this calendar's identity organizes:
an invitation on create and to guests added by an edit, an update to the
guests who stay when an edit or a revert changes what they see
(ical.changed_for_guests -- a change of only reminders, Busy/Free or the
calendar mails nobody), a cancellation on delete and to guests removed.
`notify: false` on any of these writes stores the change and mails
nobody. An event held as a guest is never mailed about from here; its
answer goes through respond.

source_message_id names the mail an event came from -- the invitation it
was imported from, or the mail a create named (CalendarIntakeRepository.
source_mails) -- only ever one in the caller's own mail accounts.

Every instance carries each reminder's id and firing time and whether the
occurrence reminds the person at all, from calendar/reminders.py, so a
client never repeats that arithmetic; `held_change` names a change or
cancellation the organizer sent by mail that waits for the person's
confirmation, which reminds() reads too. An all-day occurrence's firing time
depends on the person's zone: the one their devices reported, else the
request's tz, else UTC.

Every write refuses a read-only calendar up front (require_writable), the
target of a move included.

An instance the person has not answered, or answered tentatively, names
what it overlaps (calendar/overlaps.py's rule, gathered by find_overlaps(),
which the invitations list and the per-mail invitation read too).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import concurrent.futures
import json
import logging
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.calendars import require_writable
from mail_verdict.api.deps import current_scope, get_push_subscription_repo
from mail_verdict.api.schemas import (
    EventAttendeeOut,
    EventChangeOut,
    EventChangesResponse,
    EventCreateRequest,
    EventDeleteRequest,
    EventDeleteResponse,
    EventInstanceOut,
    EventListResponse,
    EventMailOut,
    EventOrganizerOut,
    EventOverlapOut,
    EventReminder,
    EventRevertRequest,
    EventSearchHitOut,
    EventSearchMatchOut,
    EventSearchResponse,
    EventUpdateRequest,
    OwnReplyOut,
    RespondRequest,
)
from mail_verdict.api.sync_tokens import (
    CHANGES_OVERLAP,
    MAX_CHANGES,
    mint_sync_token,
    read_sync_token,
)
from mail_verdict.auth.scope import Scope
from mail_verdict.calendar import expansion_cache, ical, overlaps, reminders, search
from mail_verdict.calendar.prefs import calendar_is_enabled, calendar_is_shown, calendar_notifies
from mail_verdict.calendar.repository import (
    CalendarIntakeRepository,
    CalendarPrefsRepository,
    CalendarReplyRepository,
    CollectionRepository,
    DavObjectRepository,
    InvitationSetAsideRepository,
    SearchRow,
    SourceMail,
    WrittenEvent,
    event_item,
    get_identity_in_scope,
)
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import CalendarPrefs, DavCollection, DavObject, Identity, Outbox
from mail_verdict.postimap.actions import (
    create_object,
    delete_object,
    insert_outbox,
    move_object,
    replace_object_data,
)
from mail_verdict.postimap.contract import read_postimap_info, supports_dav
from mail_verdict.seal.keys import writing_key

router = APIRouter(prefix="/calendar/events", tags=["calendar"])

logger = logging.getLogger(__name__)

_UNSUPPORTED_DETAIL = (
    "Calendars and contacts require PostIMAP service_version >= 1.6.0; "
    "the running instance reports {version}."
)


async def _require_support(session: AsyncSession | None = None) -> None:
    db = get_db_connection()
    async with db.session_or(session) as session:
        info = await read_postimap_info(session)
    if info is None or not supports_dav(info):
        raise HTTPException(
            status_code=501,
            detail=_UNSUPPORTED_DETAIL.format(version=info.service_version if info else "unknown"),
        )


def _parse_month(month: str, tz: str | None = None) -> tuple[datetime, datetime]:
    """
    [window_start, window_end) as UTC instants for the calendar month
    named by month -- local-month boundaries when tz is given, UTC-month
    boundaries otherwise (the original, unchanged behaviour).

    Without tz, an event stored close to midnight UTC on the edge of a
    month can sit in the wrong UTC month relative to the local month a
    browser groups its own week rows by: a 00:30 Europe/Berlin event on
    the 1st is 22:30 UTC the previous day, and a browser that only
    fetches the local month containing a given week never asks for the
    UTC month that actually holds it. tz makes the two agree by building
    the window against the same wall-clock reading the browser itself
    groups by, then converting to the UTC instants every query beneath
    this one already expects.

    Raises:
        HTTPException: 400 on a malformed month or an unrecognised tz
    """
    try:
        naive_start = datetime.strptime(month, "%Y-%m")
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"month must be YYYY-MM, got {month!r}",
        ) from exc
    naive_end = (
        naive_start.replace(year=naive_start.year + 1, month=1)
        if naive_start.month == 12
        else naive_start.replace(month=naive_start.month + 1)
    )
    if tz is None:
        return naive_start.replace(tzinfo=timezone.utc), naive_end.replace(tzinfo=timezone.utc)
    try:
        zone = ical.resolve_zone(tz)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    start = naive_start.replace(tzinfo=zone).astimezone(timezone.utc)
    end = naive_end.replace(tzinfo=zone).astimezone(timezone.utc)
    return start, end


# The widest range one list request may ask for -- a little over three
# months, which is what a phone's list and agenda views read at once.
_MAX_RANGE_DAYS = 100

# Hits on one search page: a phone's screen of results, and at most a few
# screens -- every hit on a page is read in full.
OTHER_ACCOUNT = "an event cannot be moved to a calendar of another calendar account"
_DEFAULT_SEARCH_LIMIT = 25
_MAX_SEARCH_LIMIT = 100


def _parse_window(
    month: str | None, start: date | None, end: date | None, tz: str | None,
) -> tuple[datetime, datetime]:
    """
    [window_start, window_end) as UTC instants for either a month or a
    range of days -- `start` the first day listed, `end` the first day not
    listed -- built against local midnights when tz is given, UTC ones
    otherwise, exactly as _parse_month does for a month.

    Raises:
        HTTPException: 400 unless exactly one of month or (start and end)
            is given, end is after start and at most _MAX_RANGE_DAYS later,
            and tz names a real zone
    """
    if month is not None:
        if start is not None or end is not None:
            raise HTTPException(status_code=400, detail="give month or start and end, not both")
        return _parse_month(month, tz)
    if start is None or end is None:
        raise HTTPException(status_code=400, detail="give month, or both start and end")
    if end <= start:
        raise HTTPException(status_code=400, detail="end must be after start")
    if (end - start).days > _MAX_RANGE_DAYS:
        raise HTTPException(
            status_code=400, detail=f"a range is at most {_MAX_RANGE_DAYS} days long",
        )
    zone: tzinfo = timezone.utc
    if tz is not None:
        try:
            zone = ical.resolve_zone(tz)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return (
        datetime(start.year, start.month, start.day, tzinfo=zone).astimezone(timezone.utc),
        datetime(end.year, end.month, end.day, tzinfo=zone).astimezone(timezone.utc),
    )


async def _reminder_zone(scope: Scope, tz: str | None) -> tzinfo:
    """reminders.zone_for() with the zone the caller's devices reported,
    and an unknown tz as the 400 every route reports it as."""
    stored = (
        await get_push_subscription_repo().latest_time_zone(scope.user_id)
        if scope.user_id is not None else None
    )
    try:
        return reminders.zone_for(tz, stored)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def resolve_own_reply(
    reply_repo: CalendarReplyRepository, object_id: uuid.UUID, recurrence_id: str | None,
) -> OwnReplyOut | None:
    """
    The identity's own RSVP reply for this event, if it has replied at
    all -- shared with api/invitations.py's own invitation-detail view,
    which needs the identical answer to the identical question rather
    than a second copy of it.

    outbox_status reads the outbox row's live status while it still
    exists. Once retention has purged that row, "unknown" is reported --
    never "pending", which is the status an active, in-flight send uses
    and would otherwise claim the reply is still sending forever: a row
    genuinely still pending can become "sent" or "failed" on its own, but
    a row that is simply gone never will, so reusing "pending" for it is
    a claim that can never stop being wrong once made.
    """
    reply = await reply_repo.get_latest(object_id, recurrence_id)
    if reply is None:
        return None
    db = get_db_connection()
    async with db.session() as session:
        outbox_result = await session.execute(
            select(Outbox.status, Outbox.error).where(Outbox.id == reply.outbox_id)
        )
        row = outbox_result.one_or_none()
    return OwnReplyOut(
        partstat=reply.partstat,  # type: ignore[arg-type]
        outbox_id=reply.outbox_id,
        outbox_status=row.status if row else "unknown",
        error=row.error if row else None,
        updated_at=reply.created_at,
    )


async def _own_replies_for_month(
    reply_repo: CalendarReplyRepository, session: AsyncSession, object_ids: list[uuid.UUID],
) -> dict[tuple[uuid.UUID, str | None], OwnReplyOut]:
    """
    resolve_own_reply's answer for every (object_id, recurrence_id) a
    month's worth of instances could ask for -- one query for the latest
    calendar_replies row per instance, then one for the outbox rows those
    replies point at, rather than list_events calling resolve_own_reply
    (two queries of its own) once per invited instance in the month.
    Same "unknown" vs. "pending" distinction resolve_own_reply's own
    docstring explains -- a purged outbox row reports "unknown" here too.
    """
    replies = await reply_repo.get_latest_for_objects(object_ids, session)
    if not replies:
        return {}
    outbox_ids = [r.outbox_id for r in replies]
    result = await session.execute(
        select(Outbox.id, Outbox.status, Outbox.error).where(Outbox.id.in_(outbox_ids))
    )
    outbox_by_id = {row.id: row for row in result.all()}
    own_replies: dict[tuple[uuid.UUID, str | None], OwnReplyOut] = {}
    for reply in replies:
        outbox_row = outbox_by_id.get(reply.outbox_id)
        own_replies[(reply.object_id, reply.recurrence_id)] = OwnReplyOut(
            partstat=reply.partstat,  # type: ignore[arg-type]
            outbox_id=reply.outbox_id,
            outbox_status=outbox_row.status if outbox_row else "unknown",
            error=outbox_row.error if outbox_row else None,
            updated_at=reply.created_at,
        )
    return own_replies


def _reminders_in(reminders: list[EventReminder] | None) -> list[ical.Reminder] | None:
    """None means "leave the stored reminders unchanged" (the same rule
    every other optional field on an update follows); the wire schema and
    the domain dataclass otherwise carry identical fields."""
    if reminders is None:
        return None
    return [ical.Reminder(offset_minutes=r.offset_minutes, at=r.at) for r in reminders]


def _link_out(url: str | None) -> str | None:
    """An event's link as the API reports it: only an http or https
    address, so no client opens or renders another scheme a synced or
    invited event carries."""
    if url and url.lower().startswith(("http://", "https://")):
        return url
    return None


async def _source_mail(scope: Scope, object_id: uuid.UUID) -> SourceMail | None:
    """The mail one event came from, for the single-event routes."""
    db = get_db_connection()
    async with db.session() as session:
        sources = await CalendarIntakeRepository(db).source_mails(session, scope, [object_id])
    return sources.get(object_id)


async def _held_mails(scope: Scope, object_id: uuid.UUID) -> list[reminders.HeldMail]:
    """The organizer's mails held for one event, for the single-event routes."""
    db = get_db_connection()
    async with db.session() as session:
        held = await CalendarIntakeRepository(db).held_mails(session, scope, [object_id])
    return held.get(object_id, [])


async def _calendar_of(
    collection_id: uuid.UUID,
) -> tuple[DavCollection | None, CalendarPrefs | None]:
    """One calendar and its prefs, for the single-event routes."""
    db = get_db_connection()
    collection = await CollectionRepository(db).get_by_id(collection_id)
    prefs = await CalendarPrefsRepository(db).get(collection_id)
    return collection, prefs


def _absolute_owners_sync(
    obj: DavObject, instances: list[ical.ParsedEvent], zone: tzinfo, until: datetime,
) -> dict[datetime, str | None] | None:
    """reminders.absolute_owners() for one series, from an expansion that
    starts a day before its earliest absolute reminder and ends at
    `until`; None when none of `instances` is a series occurrence carrying
    an absolute reminder, so there is nothing to work out."""
    ats = [
        r.at.astimezone(timezone.utc)
        for i in instances if i.is_recurring for r in i.reminders if r.at is not None
    ]
    if not ats:
        return None
    since = min(ats) - timedelta(days=1)
    if since >= until:
        return {}
    occurrences = expansion_cache.occurrences_for(obj.id, obj.data, since, until)
    return reminders.absolute_owners(occurrences, zone)


async def _absolute_owners(
    batch: list[tuple[DavObject, list[ical.ParsedEvent]]], zone: tzinfo, until: datetime,
) -> dict[uuid.UUID, dict[datetime, str | None]]:
    """_absolute_owners_sync() for every object of a batch that needs it,
    off the event loop on the expansion pool and under its timeout. An
    object whose expansion fails or runs out of time is left out, so its
    absolute reminders report no firing time rather than a wrong one."""

    def work() -> dict[uuid.UUID, dict[datetime, str | None]]:
        owners: dict[uuid.UUID, dict[datetime, str | None]] = {}
        for obj, instances in batch:
            try:
                found = _absolute_owners_sync(obj, instances, zone, until)
            except Exception:
                logger.warning("Skipping absolute reminders of %s", obj.id, exc_info=True)
                continue
            if found is not None:
                owners[obj.id] = found
        return owners

    if not any(
        r.at is not None for _, instances in batch for i in instances if i.is_recurring
        for r in i.reminders
    ):
        return {}
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(_EXPANSION_EXECUTOR, work), timeout=_EXPANSION_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        logger.warning("Absolute reminders exceeded %.0fs", _EXPANSION_TIMEOUT_SECONDS)
        return {}


async def _to_instance(
    parsed: ical.ParsedEvent, obj: DavObject, *,
    own_identity_email: str | None,
    collection: DavCollection | None, prefs: CalendarPrefs | None,
    sync_error: str | None,
    source: SourceMail | None,
    held: Sequence[reminders.HeldMail],
    zone: tzinfo,
    reply_repo: CalendarReplyRepository,
    own_replies: Mapping[tuple[uuid.UUID, str | None], OwnReplyOut] | None = None,
    absolute_owner: Mapping[datetime, str | None] | None = None,
) -> EventInstanceOut:
    """
    own_replies, when given, is a precomputed (object_id, recurrence_id)
    -> OwnReplyOut mapping covering every instance the caller is about to
    render -- list_events's own way of asking this question once for a
    whole month rather than once per invited instance. None (every other
    caller, rendering a single instance) falls back to resolve_own_reply's
    own per-instance query.

    collection and prefs are the event's calendar, which decides read_only
    and, with the source mail's spam flag and the organizer's mails held for
    the event (`held`, CalendarIntakeRepository.held_mails), whether the
    occurrence reminds; zone and absolute_owner go to reminders.firings().
    """
    own_email = own_identity_email.lower() if own_identity_email else None
    own_attendee = next(
        (a for a in parsed.attendees if own_email and a.email.lower() == own_email), None,
    )
    own_reply = None
    if own_attendee is not None:
        own_reply = (
            own_replies.get((obj.id, parsed.recurrence_id)) if own_replies is not None
            else await resolve_own_reply(reply_repo, obj.id, parsed.recurrence_id)
        )
    own_partstat = own_attendee.partstat if own_attendee else None
    held_change = reminders.held_change(parsed, held)

    return EventInstanceOut(
        object_id=obj.id,
        recurrence_id=parsed.recurrence_id,
        calendar_id=obj.collection_id,
        uid=parsed.uid,
        summary=parsed.summary,
        dtstart=parsed.dtstart,
        dtend=parsed.dtend,
        tz=parsed.tz,
        all_day=parsed.all_day,
        location=parsed.location,
        description=parsed.description,
        status=parsed.status,  # type: ignore[arg-type]
        sequence=parsed.sequence,
        rrule=parsed.rrule,
        organizer=(
            EventOrganizerOut(email=parsed.organizer.email, cn=parsed.organizer.cn)
            if parsed.organizer else None
        ),
        attendees=[
            EventAttendeeOut(email=a.email, cn=a.cn, partstat=a.partstat, role=a.role)  # type: ignore[arg-type]
            for a in parsed.attendees
        ],
        partstat=own_partstat,  # type: ignore[arg-type]
        is_recurring=parsed.is_recurring,
        is_exception=parsed.is_exception,
        pending=obj.etag is None,
        sync_error=sync_error,
        own_reply=own_reply,
        source_message_id=source.message_id if source else None,
        read_only=collection.read_only if collection else False,
        reminders=[
            EventReminder(
                offset_minutes=f.reminder.offset_minutes, at=f.reminder.at,
                id=f.id, fires_at=f.fires_at,
            )
            for f in reminders.firings(obj.id, parsed, zone, absolute_owner)
        ],
        transparency=parsed.transparency,  # type: ignore[arg-type]
        url=_link_out(parsed.url),
        reminds=reminders.reminds(
            parsed, own_partstat=own_partstat,
            invitation_from_spam=source.from_spam if source else False,
            calendar_offered=collection is not None and calendar_is_enabled(collection, prefs),
            calendar_notifies=collection is not None and calendar_notifies(collection, prefs),
            held=held_change,
        ),
        held_change=held_change,
    )


# Expanding recurrence has no await point of its own -- it is icalendar
# parsing plus dateutil's RRULE walk, both plain CPU, and a month view
# can carry one such object per visible calendar. Run the whole batch
# once on a worker thread rather than the request's own coroutine, so it
# cannot hold up every other request sharing this process's one event
# loop while it works. _EXPANSION_BUDGET_SECONDS is checked between
# objects, inside the worker thread: once exceeded, whatever has already
# been expanded is kept and the rest of the batch is simply skipped --
# the same best-effort contract this view already keeps for a parse
# failure, now applied to "ran out of time" rather than discarding
# everything the batch had already produced.
#
# _EXPANSION_TIMEOUT_SECONDS is a second, outer backstop above that --
# for the one object recurring-ical-events itself cannot expand quickly,
# which the per-object check above can only ever see *between* objects.
# A thread has no cooperative way to be interrupted mid-walk, so this
# outer timeout abandons the wait rather than the underlying
# computation, and whatever the thread had already returned is lost with
# it -- the batch comes back empty rather than partial. Kept comfortably
# above the inner budget so the inner, partial-results path is what
# normally fires; this one is the rare, strictly worse fallback.
#
# A thread that outlives its own timeout keeps occupying whatever pool it
# was submitted to until it eventually finishes on its own -- a
# pathological object retried on every request permanently strands one
# more worker. A dedicated, bounded pool contains that to calendar
# expansion alone, rather than eventually starving every unrelated
# asyncio.to_thread() call sharing the loop's own default executor.
_EXPANSION_BUDGET_SECONDS = 10.0
_EXPANSION_TIMEOUT_SECONDS = _EXPANSION_BUDGET_SECONDS + 5.0
_EXPANSION_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="calendar-expand",
)


def _expand_all_sync(
    objects: list[DavObject], window_start: datetime, window_end: datetime, deadline: float,
) -> tuple[dict[uuid.UUID, list[ical.ParsedEvent]], bool]:
    expanded: dict[uuid.UUID, list[ical.ParsedEvent]] = {}
    truncated = False
    for obj in objects:
        if time.monotonic() > deadline:
            truncated = True
            break
        try:
            expanded[obj.id] = expansion_cache.occurrences_for(
                obj.id, obj.data, window_start, window_end,
            )
        except Exception:
            # A single malformed or pathological object (an unparseable
            # body, or one that would expand past the occurrence bound)
            # must never take the whole month view down with it -- catch
            # broadly rather than ValueError alone, since a library-level
            # parse failure is not guaranteed to be one.
            logger.warning(
                "Skipping calendar object %s in month view", obj.id, exc_info=True,
            )
    return expanded, truncated


async def _expand_all(
    objects: list[DavObject], window_start: datetime, window_end: datetime,
) -> tuple[dict[uuid.UUID, list[ical.ParsedEvent]], bool]:
    """Returns (expanded, truncated) -- truncated is True when the batch
    missed its budget, so the caller can tell a person "some events may
    be missing because it ran out of time" apart from "the month view
    came back empty because there is nothing in it", which look
    identical without this. On a budget miss, whatever finished before
    the deadline is still returned rather than discarded."""
    loop = asyncio.get_running_loop()
    deadline = time.monotonic() + _EXPANSION_BUDGET_SECONDS
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(
                _EXPANSION_EXECUTOR, _expand_all_sync, objects, window_start, window_end, deadline,
            ),
            timeout=_EXPANSION_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        logger.warning(
            "Calendar expansion exceeded %.0fs for %d objects; returning none of them",
            _EXPANSION_TIMEOUT_SECONDS, len(objects),
        )
        return {}, True


async def linked_addresses(
    session: AsyncSession, scope: Scope, prefs: Iterable[CalendarPrefs | None],
) -> dict[uuid.UUID, str]:
    """identity id -> address, for every identity these calendars are
    linked to, in one query; an identity of a mail account outside the
    scope is left out."""
    identity_ids = {p.identity_id for p in prefs if p is not None and p.identity_id is not None}
    if not identity_ids:
        return {}
    result = await session.execute(
        select(Identity.id, Identity.email).where(
            Identity.id.in_(identity_ids), scope.account_filter(Identity.account_id),
        )
    )
    return dict(result.tuples().all())


def answer_of(parsed: ical.ParsedEvent, own_email: str | None) -> str | None:
    """The answer of the calendar's own address on this occurrence, None
    when that address is not among its guests."""
    if not own_email:
        return None
    own = own_email.lower()
    return next((a.partstat for a in parsed.attendees if a.email.lower() == own), None)


@dataclass(frozen=True)
class OverlapSpan:
    """The time of one invitation whose overlaps are asked for.

    Attributes:
        start: When its occurrence starts
        end: When it ends
        all_day: Whether it is all-day (which overlaps nothing)
        object_id: Its own event, when it is in a calendar
        uid: Its UID, so a copy of it in another calendar never counts
    """

    start: datetime
    end: datetime
    all_day: bool = False
    object_id: uuid.UUID | None = None
    uid: str | None = None


def utc_day(value: datetime) -> datetime:
    """Midnight UTC of the day an instant falls on."""
    day = value.astimezone(timezone.utc).date()
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def overlap_out(found: list[overlaps.Overlap]) -> list[EventOverlapOut]:
    return [
        EventOverlapOut(
            object_id=o.object_id, recurrence_id=o.recurrence_id, summary=o.summary,
            start=o.start, end=o.end, calendar_id=o.calendar_id,
        )
        for o in found
    ]


async def find_overlaps(
    scope: Scope, spans: Sequence[OverlapSpan],
) -> list[list[overlaps.Overlap]]:
    """
    What each invitation overlaps (calendar/overlaps.py has the rule),
    among the occurrences of the calendars `scope` is shown -- the one
    answer the events API, the invitations list, the per-mail invitation
    and the invitation push all give.

    The shown calendars' events are read and expanded once, over whole UTC
    days covering every span, on the expansion pool and under its budget;
    an object that cannot be expanded in time is left out.

    Args:
        scope: The person; only their calendars count
        spans: The invitations' times

    Returns:
        One list per span, in order: its first overlaps by start
    """
    timed = [s for s in spans if not s.all_day and s.end > s.start]
    if not timed:
        return [[] for _ in spans]
    window_start = utc_day(min(s.start for s in timed))
    window_end = utc_day(max(s.end for s in timed)) + timedelta(days=1)

    db = get_db_connection()
    async with db.session() as session:
        pairs = await CollectionRepository(db).list_by_kind("calendar", scope, session)
        all_prefs = await CalendarPrefsRepository(db).list_owned(scope, session)
        shown = [
            (collection, all_prefs.get(collection.id)) for collection, _ in pairs
            if collection.supports_vevent
            and calendar_is_shown(collection, all_prefs.get(collection.id))
        ]
        emails = await linked_addresses(session, scope, (p for _, p in shown))
        objects = await DavObjectRepository(db).list_in_collections(
            [c.id for c, _ in shown], scope, window_start, window_end, session,
        )
    own_email = {
        c.id: emails.get(p.identity_id) if p is not None and p.identity_id else None
        for c, p in shown
    }
    expanded, _ = await _expand_all(objects, window_start, window_end)
    candidates = [
        overlaps.Candidate(
            object_id=obj.id, uid=parsed.uid, recurrence_id=parsed.recurrence_id,
            summary=parsed.summary, start=parsed.dtstart, end=parsed.dtend,
            calendar_id=obj.collection_id, all_day=parsed.all_day,
            transparency=parsed.transparency, status=parsed.status,
            own_partstat=answer_of(parsed, own_email.get(obj.collection_id)),
        )
        for obj in objects for parsed in expanded.get(obj.id, [])
    ]
    return [
        overlaps.overlapping(
            s.start, s.end, candidates, all_day=s.all_day, object_id=s.object_id, uid=s.uid,
        )
        for s in spans
    ]


def _candidate_of(event: EventInstanceOut) -> overlaps.Candidate:
    """An instance the events API already built, as the overlap rule reads it."""
    return overlaps.Candidate(
        object_id=event.object_id, uid=event.uid, recurrence_id=event.recurrence_id,
        summary=event.summary, start=event.dtstart, end=event.dtend,
        calendar_id=event.calendar_id, all_day=event.all_day,
        transparency=event.transparency, status=event.status, own_partstat=event.partstat,
    )


def _span_of(event: EventInstanceOut) -> OverlapSpan:
    return OverlapSpan(
        start=event.dtstart, end=event.dtend, all_day=event.all_day,
        object_id=event.object_id, uid=event.uid,
    )


async def _with_overlaps(scope: Scope, event: EventInstanceOut) -> EventInstanceOut:
    """One instance with what it overlaps, when the person's answer on it
    is still open."""
    if overlaps.answer_is_open(event.partstat):
        [found] = await find_overlaps(scope, [_span_of(event)])
        event.overlaps = overlap_out(found)
    return event


@router.get("", response_model=EventListResponse)
async def list_events(
    month: str | None = None, calendars: str | None = None, tz: str | None = None,
    scope: Scope = Depends(current_scope),
    *, start: date | None = None, end: date | None = None,
) -> EventListResponse:
    """Every instance (recurring series expanded) in one calendar-month
    window -- or in the days from `start` up to, not including, `end` --
    across every enabled calendar unless `calendars` narrows it.
    A disabled calendar's instances are never returned; a hidden one's
    are -- is_visible is a client-side view concept, filtered by the
    client from each instance's own calendar_id, so toggling it never
    changes what this endpoint returns or invalidates this response's
    cache.

    tz (an IANA zone name, e.g. "Europe/Berlin") builds the window
    against local-month boundaries rather than UTC ones -- see
    _parse_month's own docstring for why that matters. tz must stay the
    last request parameter here, ahead of the caller's scope:
    mcp_tools.py's list_events calls this positionally and a parameter
    inserted earlier silently reassigns calendar_ids onto it instead;
    start and end are keyword-only for the same reason."""
    window_start, window_end = _parse_window(month, start, end, tz)
    zone = await _reminder_zone(scope, tz)

    db = get_db_connection()
    collection_repo = CollectionRepository(db)
    prefs_repo = CalendarPrefsRepository(db)
    object_repo = DavObjectRepository(db)
    reply_repo = CalendarReplyRepository(db)

    # One session for the whole read path -- list_events used to open six
    # of them (one per repository call plus the identity lookup below),
    # which under a burst of concurrent month requests queued the pool
    # against every unrelated subsystem sharing it, including the
    # PostIMAP event listener. Nothing here writes, so one session
    # covers it.
    async with db.session() as session:
        await _require_support(session)
        # Minted before anything is read: a change made while the list is
        # read is reported again by the changes feed, never lost.
        sync_token = mint_sync_token(await _db_now(session), scope)
        pairs = await collection_repo.list_by_kind("calendar", scope, session)
        all_prefs = await prefs_repo.list_owned(scope, session)

        requested_ids = (
            {uuid.UUID(c) for c in calendars.split(",") if c} if calendars else None
        )
        candidates: list[tuple[DavCollection, CalendarPrefs | None]] = []
        for collection, _account in pairs:
            # A to-do-only collection (Nextcloud's task lists are the
            # common case) never has a VEVENT to expand -- excluded
            # unconditionally, even from an explicit `calendars` request,
            # so its objects are never fetched from the DB at all, let
            # alone parsed for nothing.
            if not collection.supports_vevent:
                continue
            if requested_ids is not None and collection.id not in requested_ids:
                continue
            prefs = all_prefs.get(collection.id)
            # is_enabled gates whether the calendar is offered at all
            # (the sidebar list, the event editor's picker) and is
            # resolved by the one function that resolves it everywhere.
            # is_visible is a client-side view concept -- see
            # EventInstanceOut.calendar_id -- filtered by the client
            # instead, so hiding a calendar never invalidates this
            # response's cache. An explicit `calendars` param (opened
            # directly, e.g. from the editor's own calendar field) still
            # bypasses is_enabled the same way it already did.
            if requested_ids is None and not calendar_is_enabled(collection, prefs):
                continue
            candidates.append((collection, prefs))

        # One query for every identity a visible calendar is linked to,
        # instead of one per calendar -- list_by_kind already returned
        # every collection there is, so this was a request-shaped
        # fan-out over a fixed, small set that a single IN() covers just
        # as well.
        identity_emails = await linked_addresses(session, scope, (p for _, p in candidates))

        visible: list[tuple[DavCollection, str | None]] = [
            (
                collection,
                identity_emails.get(prefs.identity_id)
                if prefs is not None and prefs.identity_id is not None else None,
            )
            for collection, prefs in candidates
        ]

        collection_ids = [c.id for c, _ in visible]
        objects = await object_repo.list_in_collections(
            collection_ids, scope, window_start, window_end, session,
        )
        errors = await object_repo.get_write_errors([o.id for o in objects], session)
        own_replies = await _own_replies_for_month(reply_repo, session, [o.id for o in objects])
        sources = await CalendarIntakeRepository(db).source_mails(
            session, scope, [o.id for o in objects],
        )
        held = await CalendarIntakeRepository(db).held_mails(
            session, scope, [o.id for o in objects],
        )
        identity_by_collection = {c.id: email for c, email in visible}
        calendar_by_id: dict[uuid.UUID, tuple[DavCollection | None, CalendarPrefs | None]] = {
            c.id: (c, all_prefs.get(c.id)) for c, _ in visible
        }

    expanded, truncated = await _expand_all(objects, window_start, window_end)
    owners = await _absolute_owners(
        [(obj, expanded[obj.id]) for obj in objects if obj.id in expanded], zone, window_end,
    )

    events: list[EventInstanceOut] = []
    for obj in objects:
        instances = expanded.get(obj.id)
        if instances is None:
            continue
        calendar, calendar_prefs = calendar_by_id.get(obj.collection_id, (None, None))
        for parsed in instances:
            events.append(
                await _to_instance(
                    parsed, obj,
                    own_identity_email=identity_by_collection.get(obj.collection_id),
                    collection=calendar, prefs=calendar_prefs,
                    sync_error=errors.get(obj.id),
                    source=sources.get(obj.id),
                    held=held.get(obj.id, []),
                    zone=zone,
                    reply_repo=reply_repo,
                    own_replies=own_replies,
                    absolute_owner=owners.get(obj.id),
                )
            )
    events.sort(key=lambda e: e.dtstart)

    # The overlaps of what the person is still deciding on. Every shown
    # calendar's occurrences in the window are already here unless
    # `calendars` narrowed the list; an occurrence reaching past the window
    # or a narrowed list asks find_overlaps() instead.
    undecided = [e for e in events if overlaps.answer_is_open(e.partstat)]
    if undecided:
        shown_ids = {
            calendar_id for calendar_id, (calendar, calendar_prefs) in calendar_by_id.items()
            if calendar is not None and calendar_is_shown(calendar, calendar_prefs)
        }
        shown = [_candidate_of(e) for e in events if e.calendar_id in shown_ids]
        outside: list[EventInstanceOut] = []
        whole_window = requested_ids is None
        for event in undecided:
            if whole_window and window_start <= event.dtstart and event.dtend <= window_end:
                event.overlaps = overlap_out(overlaps.overlapping(
                    event.dtstart, event.dtend, shown, all_day=event.all_day,
                    object_id=event.object_id, uid=event.uid,
                ))
            else:
                outside.append(event)
        if outside:
            found = await find_overlaps(scope, [_span_of(e) for e in outside])
            for event, overlapping in zip(outside, found, strict=True):
                event.overlaps = overlap_out(overlapping)
    return EventListResponse(events=events, truncated=truncated, sync_token=sync_token)


def _nobody_mailed() -> EventMailOut:
    """The answer of a write that mailed nobody."""
    return EventMailOut(invited=[], updated=[], cancelled=[])


def _split_guests(
    before: list[str], after: list[str],
) -> tuple[list[str], list[str], list[str]]:
    """(added, kept, removed) between two guest lists, addresses compared
    case-insensitively, each in its list's own order."""
    before_keys = {a.lower() for a in before}
    after_keys = {a.lower() for a in after}
    return (
        [a for a in after if a.lower() not in before_keys],
        [a for a in after if a.lower() in before_keys],
        [a for a in before if a.lower() not in after_keys],
    )


async def _db_now(session: AsyncSession) -> datetime:
    """The database's clock -- the one `updated_at` is stamped by."""
    return (await session.execute(select(func.now()))).scalar_one()


def _open_window(
    start: date | None, end: date | None, tz: str | None,
) -> tuple[datetime | None, datetime | None]:
    """_parse_window()'s days as UTC instants, either end open when None.

    Raises:
        HTTPException: 400 for an end not after the start or an unknown tz
    """
    if start is not None and end is not None and end <= start:
        raise HTTPException(status_code=400, detail="to must be after from")
    zone: tzinfo = timezone.utc
    if tz is not None:
        try:
            zone = ical.resolve_zone(tz)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def instant(day: date | None) -> datetime | None:
        if day is None:
            return None
        return datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(timezone.utc)

    return instant(start), instant(end)


async def _covered_calendars(
    session: AsyncSession, scope: Scope,
) -> list[tuple[DavCollection, CalendarPrefs | None]]:
    """The calendars the event list covers without `calendars`: every
    enabled one that can hold an event."""
    db = get_db_connection()
    pairs = await CollectionRepository(db).list_by_kind("calendar", scope, session)
    all_prefs = await CalendarPrefsRepository(db).list_owned(scope, session)
    return [
        (collection, all_prefs.get(collection.id)) for collection, _ in pairs
        if collection.supports_vevent
        and calendar_is_enabled(collection, all_prefs.get(collection.id))
    ]


# A search orders upcoming hits by start, nearest first, then past ones by
# start, newest first: (0 or 1, signed start in seconds, object id).
_SearchKey = tuple[int, float, str]


def _search_key(upcoming: bool, start: datetime, object_id: uuid.UUID) -> _SearchKey:
    seconds = start.timestamp()
    return (0, seconds, str(object_id)) if upcoming else (1, -seconds, str(object_id))


def _encode_search_cursor(key: _SearchKey) -> str:
    return base64.urlsafe_b64encode(json.dumps(list(key)).encode()).decode()


def _decode_search_cursor(cursor: str | None) -> _SearchKey | None:
    if not cursor:
        return None
    try:
        section, seconds, object_id = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        return int(section), float(seconds), str(uuid.UUID(object_id))
    except (ValueError, TypeError, binascii.Error) as exc:
        raise HTTPException(status_code=400, detail="Invalid cursor") from exc


def _column_key(row: SearchRow, now: datetime) -> _SearchKey | None:
    """A single event's place in the order, from PostIMAP's parsed columns;
    None for a series or a row not parsed yet, which have to be read."""
    if row.is_recurring or row.dtstart is None:
        return None
    end = row.dtend or (row.dtstart + timedelta(days=1) if row.all_day else row.dtstart)
    return _search_key(end > now, row.dtstart, row.id)


def _read_hits_sync(
    rows: list[tuple[SearchRow, str]], query: str | None, addresses: frozenset[str],
    now: datetime, window: tuple[datetime | None, datetime | None], deadline: float,
) -> tuple[dict[uuid.UUID, search.Hit | None], bool]:
    """search.find_hit() for each row, until `deadline`; True when it ran
    out of time. A body that cannot be read is no hit."""
    hits: dict[uuid.UUID, search.Hit | None] = {}
    for row, data in rows:
        if time.monotonic() > deadline:
            return hits, True
        try:
            eq, lock = expansion_cache.query_for(row.id, data)
            with lock:
                hits[row.id] = search.find_hit(
                    eq, query, addresses, now=now, window_start=window[0],
                    window_end=window[1], written=(row.id, row.written_at),
                )
        except Exception:
            logger.warning("Skipping calendar object %s in a search", row.id, exc_info=True)
            hits[row.id] = None
    return hits, False


async def _off_loop[T](work: Callable[[], T]) -> T | None:
    """`work` on the expansion pool, under its timeout; None past it."""
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(_EXPANSION_EXECUTOR, work), timeout=_EXPANSION_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        logger.warning("A calendar search exceeded %.0fs", _EXPANSION_TIMEOUT_SECONDS)
        return None


@router.post("/search", response_model=EventSearchResponse)
async def search_events(
    q: Annotated[str | None, Body(max_length=200)] = None,
    attendee: Annotated[list[str] | None, Body()] = None,
    from_: Annotated[date | None, Body(alias="from")] = None,
    to: Annotated[date | None, Body()] = None,
    tz: Annotated[str | None, Body()] = None,
    limit: Annotated[int, Body(ge=1, le=_MAX_SEARCH_LIMIT)] = _DEFAULT_SEARCH_LIMIT,
    cursor: Annotated[str | None, Body()] = None,
    scope: Scope = Depends(current_scope),
) -> EventSearchResponse:
    """
    Events of every calendar the event list covers, hidden ones included
    and marked, in every year: `q` in a title, place, notes, a guest's or
    the organizer's name or address -- matched on the stored text with its
    folded lines joined and its escapes undone, case and runs of
    whitespace ignored -- and, given `attendee`, one of those
    addresses as a guest or the organizer; at least one of the two. `from`
    and `to` (days, read in `tz` as the list reads them) bound which
    occurrences count. One hit per event (EventSearchHitOut), ordered as
    EventSearchResponse says; `cursor` is the previous page's
    `next_cursor`.

    Each event's searchable text is read once per write and kept
    (calendar/search.py), so a search scans short texts; only the series
    among the matches, and the events of the page shown, are read in full.
    """
    needle = search.needle_of(q) if q and q.strip() else None
    addresses = frozenset(a.strip().lower() for a in attendee or [] if a.strip())
    if needle is None and not addresses:
        raise HTTPException(status_code=400, detail="give q, attendee, or both")
    window = _open_window(from_, to, tz)
    after = _decode_search_cursor(cursor)
    now = datetime.now(timezone.utc)
    deadline = time.monotonic() + _EXPANSION_BUDGET_SECONDS

    db = get_db_connection()
    object_repo = DavObjectRepository(db)
    async with db.session() as session:
        await _require_support(session)
        calendars = await _covered_calendars(session, scope)
        own_email = await linked_addresses(session, scope, (p for _, p in calendars))
        rows = await object_repo.search_rows(
            session, scope, [c.id for c, _ in calendars],
            window_start=window[0], window_end=window[1],
        )
        texts, truncated = await object_repo.search_texts(session, rows, deadline)
    query = q if needle is not None else None
    hidden = {c.id for c, prefs in calendars if not calendar_is_shown(c, prefs)}
    answering = {
        c.id: own_email.get(prefs.identity_id)
        for c, prefs in calendars if prefs is not None and prefs.identity_id is not None
    }
    candidates = [
        row for row in rows
        if row.id in texts and search.text_matches(texts[row.id], needle, addresses)
    ]

    found: dict[uuid.UUID, search.Hit | None] = {}

    async def read_hits(batch: list[SearchRow]) -> None:
        """find_hit() for the rows of `batch` not read yet, into `found`."""
        nonlocal truncated
        batch = [row for row in batch if row.id not in found]
        if not batch:
            return
        async with db.session() as session:
            bodies = await object_repo.bodies(session, [row.id for row in batch])
        work = [(row, bodies[row.id]) for row in batch if row.id in bodies]
        read = await _off_loop(
            lambda: _read_hits_sync(work, query, addresses, now, window, deadline),
        )
        truncated = truncated or read is None or read[1]
        found.update(read[0] if read is not None else {})

    # A series' place in the order is its shown occurrence, so every series
    # among the matches is read; a single event's comes from its columns.
    await read_hits([row for row in candidates if _column_key(row, now) is None])
    ordered: list[tuple[_SearchKey, SearchRow]] = []
    for row in candidates:
        key = _column_key(row, now)
        hit = found.get(row.id)
        if key is None and hit is not None:
            key = _search_key(hit.upcoming, hit.occurrence.dtstart, row.id)
        if key is not None and (after is None or key > after):
            ordered.append((key, row))
    ordered.sort(key=lambda entry: entry[0])

    hits: list[EventSearchHitOut] = []
    last_key: _SearchKey | None = None
    position = 0
    while len(hits) < limit and position < len(ordered):
        batch = ordered[position:position + limit - len(hits)]
        position += len(batch)
        await read_hits([row for _, row in batch])
        for key, row in batch:
            hit = found.get(row.id)
            if hit is None:
                continue
            hits.append(_hit_out(
                hit, row, upcoming=key[0] == 0,
                hidden=row.collection_id in hidden,
                own_email=answering.get(row.collection_id),
            ))
            last_key = key
    more = position < len(ordered)
    return EventSearchResponse(
        hits=hits,
        next_cursor=_encode_search_cursor(last_key) if more and last_key is not None else None,
        truncated=truncated,
    )


def _change_sync(row: WrittenEvent, data: str) -> EventChangeOut:
    """A changed event its columns cannot place, read from its body; one
    that cannot be read is reported without a span."""
    recurring, all_day = row.is_recurring, row.all_day
    start: datetime | None = None
    end: datetime | None = None
    try:
        master, _ = ical.parse_master_and_exceptions(data)
    except Exception:
        logger.warning("Calendar object %s could not be read for its span", row.id, exc_info=True)
    else:
        recurring, all_day = master.is_recurring, master.all_day
        if not recurring:
            start, end = master.dtstart, master.dtend
    return EventChangeOut(
        object_id=row.id, calendar_id=row.collection_id, uid=row.uid,
        recurring=recurring, all_day=all_day, start=start, end=end,
    )


@router.get("/changes", response_model=EventChangesResponse)
async def get_event_changes(
    since: str = Query(min_length=1), scope: Scope = Depends(current_scope),
) -> EventChangesResponse:
    """Every event of the caller's written since the moment `since` stands
    for (any list answer's `sync_token`, or the previous answer's): those
    in a calendar the list covers in `changed` with the span their
    occurrences fall in, the ones deleted -- or moved to a calendar the
    list does not cover -- in `removed`, and the calendars the list covers
    now (EventChangesResponse). 410 tells the client to read again what it
    holds: the token is older than `dav.changes_max_age_days`, the caller's
    DAV accounts changed since, or more than one answer's worth changed.

    The span comes from PostIMAP's parsed columns; only an event whose end
    they cannot give (a DURATION, or a write not parsed yet) is read."""
    db = get_db_connection()
    async with db.session() as session:
        await _require_support(session)
        now = await _db_now(session)
        moment = read_sync_token(since, scope, now)
        calendars = await _covered_calendars(session, scope)
        written = await DavObjectRepository(db).events_written_since(
            session, scope, moment - CHANGES_OVERLAP, limit=MAX_CHANGES,
        )
        if written is None:
            raise HTTPException(
                status_code=410, detail="Too much changed since this sync; read everything again",
            )
        covered = {c.id for c, _ in calendars}
        live = [row for row in written if not row.deleted and row.collection_id in covered]
        # The columns give a single event's span unless its end is a
        # DURATION or its write has not been parsed yet.
        unplaced = [
            row for row in live
            if not row.is_recurring
            and (row.dtstart is None or (row.dtend is None and not row.all_day))
        ]
        bodies = await DavObjectRepository(db).bodies(session, [row.id for row in unplaced])

    read: dict[uuid.UUID, EventChangeOut] = {}
    work = [(row, bodies[row.id]) for row in unplaced if row.id in bodies]
    if work:
        read = await _off_loop(
            lambda: {row.id: _change_sync(row, data) for row, data in work},
        ) or {}
    changed = [
        read.get(row.id) or EventChangeOut(
            object_id=row.id, calendar_id=row.collection_id, uid=row.uid,
            recurring=row.is_recurring, all_day=row.all_day,
            start=None if row.is_recurring else row.dtstart,
            end=None if row.is_recurring or row.dtstart is None
            else row.dtend or row.dtstart + timedelta(days=1),
        )
        for row in live
    ]
    live_ids = {row.id for row in live}
    return EventChangesResponse(
        changed=changed,
        removed=[row.id for row in written if row.id not in live_ids],
        calendar_ids=sorted(covered, key=str),
        sync_token=mint_sync_token(now, scope),
    )


def _hit_out(
    hit: search.Hit, row: SearchRow, *, upcoming: bool, hidden: bool, own_email: str | None,
) -> EventSearchHitOut:
    """One search hit as the API reports it."""
    occurrence = hit.occurrence
    return EventSearchHitOut(
        object_id=row.id, recurrence_id=occurrence.recurrence_id,
        calendar_id=row.collection_id, uid=occurrence.uid, summary=occurrence.summary,
        dtstart=occurrence.dtstart, dtend=occurrence.dtend, tz=occurrence.tz,
        all_day=occurrence.all_day, location=occurrence.location,
        status=occurrence.status,  # type: ignore[arg-type]
        rrule=occurrence.rrule, is_recurring=occurrence.is_recurring,
        organizer=(
            EventOrganizerOut(email=occurrence.organizer.email, cn=occurrence.organizer.cn)
            if occurrence.organizer else None
        ),
        partstat=answer_of(occurrence, own_email),  # type: ignore[arg-type]
        upcoming=upcoming, calendar_hidden=hidden,
        match=EventSearchMatchOut(field=hit.match.field, text=hit.match.text),
    )


def _read_event(data: str) -> tuple[ical.ParsedEvent, list[ical.ParsedEvent]]:
    """The master and exceptions of a stored event. A calendar server hands
    out whatever another program once saved there, readable or not."""
    try:
        return ical.parse_master_and_exceptions(data)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="this event cannot be read") from exc


@router.get("/{object_id}", response_model=EventInstanceOut)
async def get_event(
    object_id: uuid.UUID, recurrence_id: str | None = None,
    scope: Scope = Depends(current_scope),
    *, tz: str | None = None,
) -> EventInstanceOut:
    """One event instance -- the master, or one named occurrence. tz (an
    IANA zone name) is the person's zone for all-day reminder times, as on
    the list; keyword-only, since the assistant's tool calls this
    positionally."""
    zone = await _reminder_zone(scope, tz)
    await _require_support()
    db = get_db_connection()
    object_repo = DavObjectRepository(db)
    obj = await object_repo.get_live(object_id, "calendar", scope)
    if obj is None:
        raise HTTPException(status_code=404, detail="Event not found")

    master, _ = _read_event(obj.data)
    parsed: ical.ParsedEvent | None = master
    if recurrence_id is not None:
        parsed = ical.find_occurrence(obj.data, recurrence_id)
        if parsed is None:
            raise HTTPException(status_code=404, detail="Occurrence not found")
    assert parsed is not None

    collection, prefs = await _calendar_of(obj.collection_id)
    identity_email = None
    if prefs is not None and prefs.identity_id is not None:
        async with db.session() as session:
            identity_email = await session.scalar(
                select(Identity.email).where(
                    Identity.id == prefs.identity_id, scope.account_filter(Identity.account_id),
                )
            )
    errors = await object_repo.get_write_errors([obj.id])
    owners = await _absolute_owners(
        [(obj, [parsed])], zone, reminders.occurrence_start(parsed, zone) + timedelta(seconds=1),
    )
    return await _with_overlaps(scope, await _to_instance(
        parsed, obj, own_identity_email=identity_email,
        collection=collection, prefs=prefs,
        sync_error=errors.get(obj.id),
        source=await _source_mail(scope, obj.id),
        held=await _held_mails(scope, obj.id),
        zone=zone,
        reply_repo=CalendarReplyRepository(db),
        absolute_owner=owners.get(obj.id),
    ))


@router.post("", response_model=EventInstanceOut, status_code=201)
async def create_event(
    request: EventCreateRequest,
    scope: Scope = Depends(current_scope),
    response: Response = None,  # type: ignore[assignment]
) -> EventInstanceOut:
    """Create an event. With attendees, the calendar needs a linked
    identity -- MailVerdict sends the invitations itself over its outbox
    rather than leaving the server's own scheduling engine to do it --
    unless `notify` is false, which stores the guests and mails nobody.

    With a `uid` the create is idempotent per calendar: an event already
    holding that uid is answered as it is, with 200 instead of 201 and
    nothing sent or changed, so a retry never makes a second one. `response`
    is filled in by FastAPI; a direct call (the MCP tool) leaves it out.

    `source_message_id` names the mail the event is made from, which must
    be in one of the caller's mail accounts (404 when no such message
    exists); it is stored with the new event and read back as the event's
    source. All-day reminder times in the answer use the zone the caller's
    devices reported, else UTC: a create names no zone of its own."""
    await _require_support()
    db = get_db_connection()
    collection_repo = CollectionRepository(db)
    collection = await collection_repo.get_owned(request.calendar_id, scope)
    if collection is None or collection.deleted_at is not None or collection.kind != "calendar":
        raise HTTPException(status_code=404, detail="Calendar not found")
    scope.require_calendar_write(request.calendar_id)
    require_writable(collection)
    if request.attendees:
        scope.forbid_scheduling()
    intake_repo = CalendarIntakeRepository(db)
    source_key: tuple[uuid.UUID, bytes] | None = None
    if request.source_message_id is not None:
        try:
            source_key = await intake_repo.mail_key(scope, request.source_message_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Message not found") from exc
    zone = await _reminder_zone(scope, None)

    organizer_email = None
    organizer_identity: Identity | None = None
    prefs = await CalendarPrefsRepository(db).get(request.calendar_id)
    if request.attendees:
        if prefs is None or prefs.identity_id is None:
            raise HTTPException(status_code=409, detail="calendar has no identity")
        organizer_identity = await get_identity_in_scope(db, scope, prefs.identity_id)
        if organizer_identity is None:
            raise HTTPException(status_code=409, detail="calendar has no identity")
        organizer_email = organizer_identity.email

    try:
        data = ical.build_new_event(
            summary=request.summary, dtstart=request.dtstart, dtend=request.dtend,
            all_day=request.all_day, location=request.location, description=request.description,
            rrule=request.rrule, tz=request.tz, organizer_email=organizer_email,
            organizer_cn=organizer_identity.display_name if organizer_identity else None,
            attendees=[(a.email, a.cn) for a in request.attendees] if request.attendees else None,
            reminders=_reminders_in(request.reminders), transparency=request.transparency,
            uid=request.uid, url=request.url,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async with db.session() as session:
        if request.uid is not None:
            # One create at a time per calendar and uid, so a retry racing
            # the first request finds its row instead of inserting a twin
            # the server would refuse.
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext('calendar_event_uid'), :key)"),
                {"key": _uid_lock(request.calendar_id, request.uid)},
            )
            existing = await DavObjectRepository(db).find_in_collection_by_uid(
                session, request.calendar_id, request.uid,
            )
            if existing is None and scope.grant is not None:
                # A key must not give its own event the uid of one it can read
                # elsewhere: invitation updates for that uid would land in the copy.
                if await DavObjectRepository(db).find_event_in_scope_by_uid(
                    session, scope, request.uid,
                ):
                    raise HTTPException(status_code=409, detail="uid_in_use")
            if existing is not None:
                existing_master, _ = ical.parse_master_and_exceptions(existing.data)
                if response is not None:
                    response.status_code = 200
                # Read on this session: it holds the uid lock, and a second
                # connection taken while every waiter holds one of its own
                # exhausts the pool.
                sources = await intake_repo.source_mails(session, scope, [existing.id])
                held = await intake_repo.held_mails(session, scope, [existing.id])
                return await _to_instance(
                    existing_master, existing, own_identity_email=None,
                    collection=collection, prefs=prefs, sync_error=None,
                    source=sources.get(existing.id), held=held.get(existing.id, []), zone=zone,
                    reply_repo=CalendarReplyRepository(db),
                )
        obj = await create_object(
            session, dav_account_id=collection.account_id,
            collection_id=request.calendar_id, data=data,
        )
        if source_key is not None:
            await intake_repo.link_source(session, obj.id, *source_key)
        mailed = _nobody_mailed()
        if request.attendees and organizer_identity is not None and request.notify:
            mailed.invited = [a.email for a in request.attendees]
            await _send_itip(
                session, organizer_identity, data, method="REQUEST",
                to_addrs=mailed.invited, subject=f"Invitation: {request.summary}",
            )

    master, _ = ical.parse_master_and_exceptions(data)
    created = await _to_instance(
        master, obj, own_identity_email=organizer_email,
        collection=collection, prefs=prefs, sync_error=None,
        source=await _source_mail(scope, obj.id) if source_key is not None else None,
        held=[], zone=zone, reply_repo=CalendarReplyRepository(db),
    )
    created.mailed = mailed
    return created


def _uid_lock(calendar_id: uuid.UUID, uid: str) -> int:
    """The advisory lock of one uid in one calendar: a keyed hash, since the
    database sees it."""
    key = writing_key("person").blind_hash(f"{calendar_id}:{uid}", "calendar.uid_lock")
    return int.from_bytes(key[:4], signed=True)


async def _send_itip(
    session: AsyncSession, identity: Identity, event_data: str, *, method: str,
    to_addrs: list[str], subject: str,
) -> None:
    """Send an .ics attachment over the identity's own outbox -- never a
    direct SMTP call, matching how this application sends everything
    else. Inserted directly, so it goes at once: the undo window POST
    /outbox offers a person is not applied to a scheduling message, and
    the same is true of the RSVP reply in respond_to_event below.

    `session` is the one that writes the event, so that the event and the
    mail about it are stored together or not at all."""
    mailed_ics = ical.with_method(event_data, method)
    content_type = f"text/calendar; method={method}; charset=utf-8"
    await insert_outbox(
        session, account_id=identity.account_id, kind="send", from_addr=identity.email,
        to_addrs=to_addrs, subject=subject,
        body_text=f"{subject}\n\nThis message contains a calendar invitation.",
        attachments=[("invite.ics", content_type, mailed_ics.encode())],
    )


@router.patch("/{object_id}", response_model=EventInstanceOut)
async def update_event(
    object_id: uuid.UUID, request: EventUpdateRequest, scope: Scope = Depends(current_scope),
) -> EventInstanceOut:
    """Edit an event. scope="all" edits the whole series (or the only edit
    path for a non-recurring event); scope="this" edits one occurrence
    without touching the others; scope="following" is not implemented.
    tz is refused outright (422) rather than accepted and silently
    dropped -- it is not applied by this endpoint.

    `attendees` replaces the guest list of the whole series (422 with
    scope="this"), and only on an event this calendar's identity
    organizes or that has no organizer yet, which it then gets (409
    otherwise). An edit that changes what guests see mails the added an
    invitation, the removed a cancellation and the rest an update, unless
    `notify` is false; `mailed` in the answer names who got what."""
    await _require_support()
    if request.scope == "following":
        raise HTTPException(
            status_code=422, detail="scope=following (splitting a series) is not implemented",
        )
    if request.attendees is not None and request.scope == "this":
        raise HTTPException(
            status_code=422,
            detail="the guest list is changed for the whole series, not one occurrence",
        )
    # tz has no settled meaning apart from dtstart/dtend, which already
    # carry their own instant. Rejecting outright is the one option that
    # rules out a write reporting success for a field it never touched.
    if request.tz is not None:
        raise HTTPException(
            status_code=422,
            detail="tz cannot be set on an existing event; dtstart/dtend already carry the instant",
        )

    db = get_db_connection()
    object_repo = DavObjectRepository(db)
    obj = await object_repo.get_live(object_id, "calendar", scope)
    if obj is None:
        raise HTTPException(status_code=404, detail="Event not found")
    scope.require_calendar_write(obj.collection_id)

    collection_repo = CollectionRepository(db)
    collection = await collection_repo.get_by_id(obj.collection_id)
    if collection is not None:
        require_writable(collection)
    if request.calendar_id is not None and request.calendar_id != obj.collection_id:
        # Moving an event is a write into the target calendar too.
        target = await collection_repo.get_owned(request.calendar_id, scope)
        if target is None or target.deleted_at is not None or target.kind != "calendar":
            raise HTTPException(status_code=404, detail="Calendar not found")
        scope.require_calendar_write(request.calendar_id)
        require_writable(target)
        if target.account_id != obj.account_id:
            # PostIMAP moves within one server, signed in as one account. A copy
            # there and a delete here would have the old server write to the
            # guests, and lose the event where the new one refuses it.
            raise HTTPException(status_code=409, detail=OTHER_ACCOUNT)

    if request.recurrence_id is not None and request.scope != "this":
        raise HTTPException(
            status_code=400, detail="recurrence_id requires scope=this",
        )

    current_master, current_exceptions = _read_event(obj.data)
    if (
        current_master.attendees or any(e.attendees for e in current_exceptions)
        or request.attendees
    ):
        # An edit would owe the attendees an update, which a key never causes:
        # the guests of one overridden occurrence count, since the server
        # may mail them itself.
        scope.forbid_scheduling()
    prefs = await CalendarPrefsRepository(db).get(obj.collection_id)
    identity_email = None
    identity: Identity | None = None
    organizer_identity: Identity | None = None
    if prefs is not None and prefs.identity_id is not None:
        identity = await get_identity_in_scope(db, scope, prefs.identity_id)
        if identity is not None:
            identity_email = identity.email
            if current_master.organizer and identity.email.lower() == (
                current_master.organizer.email.lower()
            ):
                organizer_identity = identity
    if request.attendees is not None and organizer_identity is None:
        if current_master.organizer is not None:
            raise HTTPException(
                status_code=409, detail="only the organizer can change the guest list",
            )
        if request.attendees:
            # The first guests of an event nobody organizes yet: this
            # calendar's identity becomes its organizer, as on a create.
            if identity is None:
                raise HTTPException(status_code=409, detail="calendar has no identity")
            organizer_identity = identity

    # SEQUENCE is the ORGANIZER's own version counter (RFC 5545) --
    # bumping it on an edit to an event this calendar does not organize
    # makes the real organizer's next genuine update look stale by
    # comparison to calendar/intake.py's own staleness check, and lose
    # silently. A purely local event (no ORGANIZER at all -- nothing
    # created it as an invitation) has no such external version to
    # collide with, so it keeps advancing as before; only an event
    # organized by someone else is held back.
    # It advances only when the edit changed what guests see: a change of
    # the holder's own reminders or Busy/Free is no new version of the
    # event.
    bump_sequence = current_master.organizer is None or organizer_identity is not None

    if request.scope == "this":
        if request.recurrence_id is None:
            raise HTTPException(status_code=400, detail="scope=this requires recurrence_id")
        try:
            updated_data = ical.edit_occurrence(
                obj.data, request.recurrence_id,
                summary=request.summary, dtstart=request.dtstart, dtend=request.dtend,
                all_day=request.all_day, location=request.location,
                description=request.description, bump_sequence=False,
                reminders=_reminders_in(request.reminders), transparency=request.transparency,
                url=request.url,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        try:
            updated_data = ical.replace_master_fields(
                obj.data,
                summary=request.summary, dtstart=request.dtstart, dtend=request.dtend,
                all_day=request.all_day, location=request.location,
                description=request.description, rrule=request.rrule,
                bump_sequence=False,
                reminders=_reminders_in(request.reminders), transparency=request.transparency,
                url=request.url,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if request.attendees is not None:
        updated_data = ical.set_attendees(
            updated_data, [(a.email, a.cn) for a in request.attendees],
            organizer_email=organizer_identity.email if organizer_identity else None,
            organizer_cn=organizer_identity.display_name if organizer_identity else None,
        )
    changed = ical.changed_for_guests(obj.data, updated_data, request.recurrence_id)
    if changed and bump_sequence:
        updated_data = ical.advance_sequence(updated_data, request.recurrence_id)

    master, exceptions = ical.parse_master_and_exceptions(updated_data)
    parsed = master
    if request.recurrence_id is not None:
        parsed = next(
            (e for e in exceptions if e.recurrence_id == request.recurrence_id), master,
        )

    # Create sends a REQUEST and delete sends a CANCEL -- an edit that
    # sent nothing taught the wrong lesson: an attendee's calendar still
    # says the old time, with nothing telling them it moved. Gated
    # exactly as delete_event gates its CANCEL, below.
    mailed = _nobody_mailed()
    async with db.session() as session:
        await replace_object_data(session, object_id, updated_data)
        if request.calendar_id is not None and request.calendar_id != obj.collection_id:
            await move_object(session, object_id, request.calendar_id)
        if organizer_identity is not None and changed and request.notify:
            added, kept, removed = _split_guests(
                [a.email for a in current_master.attendees], [a.email for a in master.attendees],
            )
            if added:
                await _send_itip(
                    session, organizer_identity, updated_data, method="REQUEST",
                    to_addrs=added, subject=f"Invitation: {master.summary}",
                )
            if kept:
                await _send_itip(
                    session, organizer_identity, updated_data, method="REQUEST",
                    to_addrs=kept, subject=f"Updated: {master.summary}",
                )
            if removed:
                await _send_itip(
                    session, organizer_identity,
                    ical.mark_cancelled(obj.data, bump_sequence=bump_sequence),
                    method="CANCEL", to_addrs=removed,
                    subject=f"Cancelled: {current_master.summary}",
                )
            mailed = EventMailOut(invited=added, updated=kept, cancelled=removed)
    refreshed = await object_repo.get_by_id(object_id)
    assert refreshed is not None

    now_in, now_in_prefs = await _calendar_of(refreshed.collection_id)
    edited = await _to_instance(
        parsed, refreshed, own_identity_email=identity_email,
        collection=now_in, prefs=now_in_prefs, sync_error=None,
        source=await _source_mail(scope, object_id), held=await _held_mails(scope, object_id),
        zone=await _reminder_zone(scope, None), reply_repo=CalendarReplyRepository(db),
    )
    edited.mailed = mailed
    return edited


@router.delete("/{object_id}", response_model=EventDeleteResponse)
async def delete_event(
    object_id: uuid.UUID, request: EventDeleteRequest | None = None,
    scope: Scope = Depends(current_scope),
) -> EventDeleteResponse:
    """
    Delete an event. scope="all" (or no scope, non-recurring) removes it
    from the calendar; scope="this" marks that one occurrence cancelled
    instead, since the event still exists for every other occurrence.
    An event this identity organizes with attendees sends CANCEL first,
    unless `notify` is false; `mailed.cancelled` in the answer names who
    got it.
    """
    await _require_support()
    delete_scope = request.scope if request else None
    recurrence_id = request.recurrence_id if request else None
    notify = request.notify if request else True
    if delete_scope == "following":
        raise HTTPException(
            status_code=422, detail="scope=following (splitting a series) is not implemented",
        )

    db = get_db_connection()
    object_repo = DavObjectRepository(db)
    obj = await object_repo.get_live(object_id, "calendar", scope)
    if obj is None:
        raise HTTPException(status_code=404, detail="Event not found")
    scope.require_calendar_write(obj.collection_id)
    collection = await CollectionRepository(db).get_by_id(obj.collection_id)
    if collection is not None:
        require_writable(collection)

    master, exceptions = _read_event(obj.data)
    if master.attendees or any(e.attendees for e in exceptions):
        # A delete would owe the attendees a cancellation, which a key never
        # causes: the guests of one overridden occurrence count too.
        scope.forbid_scheduling()
    prefs = await CalendarPrefsRepository(db).get(obj.collection_id)
    organizer_identity: Identity | None = None
    if prefs is not None and prefs.identity_id is not None and master.organizer:
        identity = await get_identity_in_scope(db, scope, prefs.identity_id)
        if identity is not None and (
            identity.email.lower() == master.organizer.email.lower()
        ):
            organizer_identity = identity

    mailed = _nobody_mailed()
    if delete_scope == "this":
        if recurrence_id is None:
            raise HTTPException(status_code=400, detail="scope=this requires recurrence_id")
        # See update_event's own comment: SEQUENCE only advances for a
        # purely local event or one this calendar organizes, or the
        # organizer's next genuine update to this occurrence looks stale
        # by comparison.
        bump_sequence = master.organizer is None or organizer_identity is not None
        updated_data = ical.mark_cancelled(
            obj.data, recurrence_id=recurrence_id, bump_sequence=bump_sequence,
        )
        async with db.session() as session:
            await replace_object_data(session, object_id, updated_data)
            if organizer_identity is not None and master.attendees and notify:
                mailed.cancelled = [a.email for a in master.attendees]
                await _send_itip(
                    session, organizer_identity, updated_data, method="CANCEL",
                    to_addrs=mailed.cancelled, subject=f"Cancelled: {master.summary}",
                )
        return EventDeleteResponse(mailed=mailed)

    async with db.session() as session:
        if organizer_identity is not None and master.attendees and notify:
            mailed.cancelled = [a.email for a in master.attendees]
            cancelled_data = ical.mark_cancelled(obj.data)
            await _send_itip(
                session, organizer_identity, cancelled_data, method="CANCEL",
                to_addrs=mailed.cancelled, subject=f"Cancelled: {master.summary}",
            )
        await delete_object(session, object_id)
    from mail_verdict.assistant.store import mark_chips_missing

    await mark_chips_missing(db, scope.user_id, "event", object_id)
    return EventDeleteResponse(mailed=mailed)


@router.post(
    "/{object_id}/occurrences/{recurrence_id}/revert", response_model=EventInstanceOut,
)
async def revert_occurrence(
    object_id: uuid.UUID, recurrence_id: str, request: EventRevertRequest | None = None,
    scope: Scope = Depends(current_scope),
) -> EventInstanceOut:
    """
    Drop the stored exception of one occurrence, so it follows its series
    again -- everything the exception held goes with it, which is why a
    client undoing a move uses this only when the occurrence was no
    exception before. An occurrence that already follows its series is
    answered as it is, with nothing written or mailed. On an event this
    calendar's identity organizes, the guests who see a difference are
    mailed an update unless `notify` is false.
    """
    await _require_support()
    notify = request.notify if request else True
    db = get_db_connection()
    object_repo = DavObjectRepository(db)
    obj = await object_repo.get_live(object_id, "calendar", scope)
    if obj is None:
        raise HTTPException(status_code=404, detail="Event not found")
    scope.require_calendar_write(obj.collection_id)
    collection = await CollectionRepository(db).get_by_id(obj.collection_id)
    if collection is not None:
        require_writable(collection)

    master, exceptions = _read_event(obj.data)
    if ical.find_occurrence(obj.data, recurrence_id) is None:
        raise HTTPException(status_code=404, detail="Occurrence not found")
    if master.attendees or any(e.attendees for e in exceptions):
        # A revert can owe the guests an update, which a key never causes.
        scope.forbid_scheduling()
    prefs = await CalendarPrefsRepository(db).get(obj.collection_id)
    identity_email = None
    organizer_identity: Identity | None = None
    if prefs is not None and prefs.identity_id is not None:
        identity = await get_identity_in_scope(db, scope, prefs.identity_id)
        if identity is not None:
            identity_email = identity.email
            if master.organizer and identity.email.lower() == master.organizer.email.lower():
                organizer_identity = identity

    mailed = _nobody_mailed()
    current = obj
    if any(e.recurrence_id == recurrence_id for e in exceptions):
        # See update_event: SEQUENCE is the organizer's own counter.
        reverted = ical.remove_exception(
            obj.data, recurrence_id,
            bump_sequence=master.organizer is None or organizer_identity is not None,
        )
        if ical.find_occurrence(reverted, recurrence_id) is None:
            raise HTTPException(
                status_code=409, detail="This occurrence is no longer part of its series",
            )
        guests = ical.guest_addresses(reverted)
        async with db.session() as session:
            await replace_object_data(session, object_id, reverted)
            if (
                organizer_identity is not None and guests and notify
                and ical.changed_for_guests(obj.data, reverted, recurrence_id)
            ):
                await _send_itip(
                    session, organizer_identity, reverted, method="REQUEST",
                    to_addrs=guests, subject=f"Updated: {master.summary}",
                )
                mailed.updated = guests
        refreshed = await object_repo.get_by_id(object_id)
        assert refreshed is not None
        current = refreshed

    parsed = ical.find_occurrence(current.data, recurrence_id)
    assert parsed is not None
    now_in, now_in_prefs = await _calendar_of(current.collection_id)
    instance = await _to_instance(
        parsed, current, own_identity_email=identity_email,
        collection=now_in, prefs=now_in_prefs,
        sync_error=(await object_repo.get_write_errors([current.id])).get(current.id),
        source=await _source_mail(scope, object_id), held=await _held_mails(scope, object_id),
        zone=await _reminder_zone(scope, None), reply_repo=CalendarReplyRepository(db),
    )
    instance.mailed = mailed
    return instance


_REPLY_VERB = {
    "accepted": "accepted", "declined": "declined", "tentative": "tentatively accepted",
}


def _reply_text(address: str, partstat: str, comment: str | None) -> str:
    """The text part of an RSVP reply: the answer, then the note if any."""
    text = f"{address} has {_REPLY_VERB[partstat]} the invitation."
    note = (comment or "").strip()
    return f"{text}\n\n{note}" if note else text


@router.post("/{object_id}/respond", response_model=EventInstanceOut)
async def respond_to_event(
    object_id: uuid.UUID, request: RespondRequest, scope: Scope = Depends(current_scope),
) -> EventInstanceOut:
    """
    Accept, decline or tentatively accept an invitation: updates PARTSTAT
    on the stored object immediately, and sends the REPLY over the
    identity's own outbox unless `send_reply` is false. `reminders`, when
    given, replace the person's own reminders on what they answered (the
    occurrence, or the series); they are stored on their copy only and
    never reach the reply, which carries nothing but the answer. The note travels
    both as the REPLY's COMMENT and in the mail's text, which is what a
    person reading the reply sees. The answer and the mail that carries it
    are stored together. A failing send does not roll the PARTSTAT back --
    calling respond again inserts a fresh outbox row, matching how a failed
    send already behaves everywhere else in this application.

    An occurrence (or the whole event) whose change or cancellation by mail
    is held for the person to confirm is refused with 409 until the mail is
    applied: an answer would reply to a time or an event that no longer
    holds.
    """
    await _require_support()
    db = get_db_connection()
    object_repo = DavObjectRepository(db)
    obj = await object_repo.get_live(object_id, "calendar", scope)
    if obj is None:
        raise HTTPException(status_code=404, detail="Event not found")
    collection_repo = CollectionRepository(db)
    collection = await collection_repo.get_by_id(obj.collection_id)
    if collection is not None:
        require_writable(collection)

    identity = await get_identity_in_scope(db, scope, request.identity_id)
    if identity is None:
        raise HTTPException(status_code=404, detail="Identity not found")

    master, exceptions = _read_event(obj.data)
    target = master
    if request.recurrence_id is not None:
        target = next(
            (e for e in exceptions if e.recurrence_id == request.recurrence_id), master,
        )
    attendee_emails = {a.email.lower() for a in target.attendees}
    if identity.email.lower() not in attendee_emails:
        raise HTTPException(
            status_code=409,
            detail=f"{identity.email} is not an attendee of this event",
        )
    held_mails = await _held_mails(scope, object_id)
    occurrence = (
        ical.find_occurrence(obj.data, request.recurrence_id) or target
        if request.recurrence_id is not None else master
    )
    held = reminders.held_change(occurrence, held_mails)
    if held is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                "The organizer cancelled this event by mail. Mark it as cancelled from "
                "Invitations; there is nothing to answer."
                if held == "cancellation" else
                "The organizer changed this event by mail. Update your calendar from "
                "Invitations first, then answer the new time."
            ),
        )

    if request.recurrence_id is not None:
        updated_data = ical.replace_exception_partstat_or_add(
            obj.data, identity.email, request.partstat, request.recurrence_id,
        )
    else:
        updated_data = ical.set_partstat(obj.data, identity.email, request.partstat)
    if request.reminders is not None:
        own_reminders = _reminders_in(request.reminders)
        updated_data = (
            ical.edit_occurrence(
                updated_data, request.recurrence_id, reminders=own_reminders,
                bump_sequence=False,
            )
            if request.recurrence_id is not None
            else ical.replace_master_fields(
                updated_data, reminders=own_reminders, bump_sequence=False,
            )
        )

    reply_ics = ical.build_reply_ics(
        updated_data, attendee_email=identity.email, partstat=request.partstat,
        comment=request.comment, recurrence_id=request.recurrence_id,
    )
    organizer_email = target.organizer.email if target.organizer else None
    async with db.session() as session:
        await replace_object_data(session, object_id, updated_data)
        if organizer_email and request.send_reply:
            reply_type = "text/calendar; method=REPLY; charset=utf-8"
            attachment = ("invite.ics", reply_type, reply_ics.encode())
            outbox = await insert_outbox(
                session, account_id=identity.account_id, kind="send", from_addr=identity.email,
                to_addrs=[organizer_email],
                subject=f"{request.partstat.capitalize()}: {target.summary}",
                body_text=_reply_text(identity.email, request.partstat, request.comment),
                attachments=[attachment],
            )
            await CalendarReplyRepository(db).create(
                object_id=object_id, recurrence_id=request.recurrence_id,
                identity_id=identity.id, partstat=request.partstat, outbox_id=outbox.id,
                session=session,
            )

    refreshed = await object_repo.get_by_id(object_id)
    assert refreshed is not None
    master2, exceptions2 = ical.parse_master_and_exceptions(refreshed.data)
    parsed = master2
    if request.recurrence_id is not None:
        parsed = next(
            (e for e in exceptions2 if e.recurrence_id == request.recurrence_id), master2,
        )
    if request.recurrence_id is None and scope.user_id is not None:
        # An answer for the whole event ends its "Not now": should the
        # organizer later ask again, it waits for the person once more.
        await InvitationSetAsideRepository(db).set(
            scope.user_id, [event_item(object_id)], set_aside=False,
        )
    answered = await _with_overlaps(scope, await _to_instance(
        parsed, refreshed, own_identity_email=identity.email,
        collection=collection, prefs=await CalendarPrefsRepository(db).get(obj.collection_id),
        sync_error=None, source=await _source_mail(scope, object_id), held=held_mails,
        zone=await _reminder_zone(scope, None), reply_repo=CalendarReplyRepository(db),
    ))
    from mail_verdict.api.invitations import announce_invitations

    await announce_invitations(scope)
    return answered
