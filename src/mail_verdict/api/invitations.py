"""
Invitation API endpoints -- the message-shaped view of calendar/intake.py,
and the one list of everything that waits for the person.

GET  /api/calendar/invitations                      -- what waits for the person, with its count
GET  /api/calendar/invitations/count                -- that count alone
POST /api/calendar/invitations/set-aside            -- "Not now", or back
GET  /api/calendar/invitations/:message_id          -- parsed invitation + intake status
POST /api/calendar/invitations/:message_id/import   -- manual import (or retry) into a calendar

Requires PostIMAP >= 1.6.0 -- see postimap/contract.py's MIN_DAV_SERVICE_VERSION.

What waits (open_invitations()): an event in a calendar with a linked
address whose own answer is needs-action on an occurrence between now and
twelve months ahead, listed once per event at its next such occurrence (a
series once, an occurrence answered apart from its series read from the
stored file); a change or cancellation that came by mail for an event
already held and is not applied, which stands for the answer owed on the
occurrence it changes (reminders.held_change()), so that occurrence is
listed once, as the change, until the mail is applied (the events API
refuses an answer to it meanwhile); and an invitation that reached no
calendar or whose import the server refused. Each is shown with what it
overlaps, whether the person set it aside, and whether its mail came in as
spam. The count is what is neither, and every change MailVerdict makes to
it -- an answer, an import, an invitation mail arriving, a "Not now" -- is
announced to the person as `calendar.invitations` with the new count.
Nothing is listed from a read-only calendar, where an answer cannot be
written, or from one taken out of the calendar list.

GET of one message never writes. For a message calendar/intake.py's listener already
processed, this reads the calendar_intake row it left; for one it never
saw (backfilled mail, or intake wired up after the message arrived), it
runs the same decide() the listener would have, without applying it --
"backfilled mail is never imported automatically" is about the listener,
not about a person looking at the message and choosing "add to
calendar", which is exactly what POST .../import is for.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from mail_verdict.alerts.calendar_reminders import get_reminder_producer_if_ready
from mail_verdict.api.calendar_events import (
    OverlapSpan,
    _expand_all,
    answer_of,
    find_overlaps,
    linked_addresses,
    overlap_out,
    resolve_own_reply,
    utc_day,
)
from mail_verdict.api.calendars import require_writable
from mail_verdict.api.deps import current_scope
from mail_verdict.api.events import get_event_ring
from mail_verdict.api.schemas import (
    EventAttendeeOut,
    EventOrganizerOut,
    ImportInvitationRequest,
    InvitationCountResponse,
    InvitationItemOut,
    InvitationListResponse,
    InvitationResponse,
    InvitationSetAsideRequest,
)
from mail_verdict.auth.scope import Scope
from mail_verdict.calendar import ical, reminders
from mail_verdict.calendar.intake import CalendarIntakeHandler, invitation_ends_at
from mail_verdict.calendar.prefs import calendar_is_enabled
from mail_verdict.calendar.repository import (
    CalendarIntakeRepository,
    CalendarPrefsRepository,
    CalendarReplyRepository,
    CollectionRepository,
    DavAccountRepository,
    DavObjectRepository,
    InvitationSetAsideRepository,
    OpenMail,
    event_item,
    held_mail,
    mail_item,
    parse_item,
    senders_of,
)
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import DavObject, Message
from mail_verdict.postimap.actions import create_object, delete_object, replace_object_data
from mail_verdict.postimap.contract import read_postimap_info, supports_dav

router = APIRouter(prefix="/calendar/invitations", tags=["calendar"])

logger = logging.getLogger(__name__)

_UNSUPPORTED_DETAIL = (
    "Calendars and contacts require PostIMAP service_version >= 1.6.0; "
    "the running instance reports {version}."
)


async def _require_support() -> None:
    db = get_db_connection()
    async with db.session() as session:
        info = await read_postimap_info(session)
    if info is None or not supports_dav(info):
        raise HTTPException(
            status_code=501,
            detail=_UNSUPPORTED_DETAIL.format(version=info.service_version if info else "unknown"),
        )


def _handler() -> CalendarIntakeHandler:
    db = get_db_connection()
    return CalendarIntakeHandler(
        db, CalendarIntakeRepository(db), DavObjectRepository(db),
        CalendarPrefsRepository(db), CollectionRepository(db), DavAccountRepository(db),
    )


def twelve_months_after(now: datetime) -> datetime:
    """The same moment a year on (28 February for a 29th)."""
    try:
        return now.replace(year=now.year + 1)
    except ValueError:
        return now.replace(year=now.year + 1, day=28)


@dataclass
class _Open:
    """One item being assembled, with the time its overlaps are asked for
    (None for a cancellation)."""

    item: InvitationItemOut
    span: OverlapSpan | None


def _organizer_out(parsed: ical.ParsedEvent) -> EventOrganizerOut | None:
    if parsed.organizer is None:
        return None
    return EventOrganizerOut(email=parsed.organizer.email, cn=parsed.organizer.cn)


def _owed_answer(
    occurrences: list[ical.ParsedEvent], address: str, now: datetime, until: datetime,
) -> ical.ParsedEvent | None:
    """The first occurrence of an event, ending after `now` and starting
    before `until`, on which `address` has not answered -- each occurrence
    read as stored, so one answered apart from its series is read from its
    own component."""
    return next(
        (
            o for o in occurrences
            if o.dtend > now and o.dtstart < until and o.status != "cancelled"
            and answer_of(o, address) == "needs-action"
        ),
        None,
    )


def _held_component(obj: DavObject, recurrence_id: str | None) -> ical.ParsedEvent | None:
    """What an event already held reads as where a mail names it: the
    occurrence at `recurrence_id`, else the event itself."""
    try:
        if recurrence_id is not None:
            return ical.find_occurrence(obj.data, recurrence_id)
        master, _ = ical.parse_master_and_exceptions(obj.data)
    except ValueError:
        return None
    return master


def _mail_item(
    mail: OpenMail, invitation: ical.ParsedInvitation, held: DavObject | None,
    now: datetime, set_aside: set[str],
) -> _Open | None:
    """One invitation mail as an item, or None when it no longer waits: its
    event has ended, the held event is gone, already cancelled, or carries a
    newer change than the mail's."""
    intake = mail.intake
    proposed = invitation.master
    single = not proposed.is_recurring or intake.recurrence_id is not None
    old: ical.ParsedEvent | None = None
    if intake.status == "pending_review":
        if held is None:
            return None
        old = _held_component(held, intake.recurrence_id)
        if old is None:
            return None
        if not reminders.held_mail_applies(intake.method, proposed.sequence, old):
            return None
    shown = old if intake.method == "CANCEL" and old is not None else proposed
    # A REQUEST ends when the row's ends_at says (open_mails() leaves out
    # the rows whose ends_at has passed); a cancellation by the event held.
    ends = (
        invitation_ends_at(invitation) if intake.method == "REQUEST"
        else shown.dtend if single else None
    )
    if ends is not None and ends <= now:
        return None
    key = mail_item(intake.account_id, intake.msg_key)
    pending = intake.status == "pending_review"
    status = (
        "pending_review" if pending else "failed" if intake.status == "imported" else "unlinked"
    )
    return _Open(
        item=InvitationItemOut(
            item=key, kind="pending_review" if pending else "unfiled",
            status=status,  # type: ignore[arg-type]
            message_id=mail.message_id,
            method=intake.method,  # type: ignore[arg-type]
            uid=proposed.uid, summary=shown.summary or proposed.summary,
            start=shown.dtstart, end=shown.dtend, all_day=shown.all_day,
            old_start=old.dtstart if old is not None and intake.method == "REQUEST" else None,
            old_end=old.dtend if old is not None and intake.method == "REQUEST" else None,
            organizer=_organizer_out(proposed),
            from_addr=mail.from_addr,
            object_id=held.id if pending and held is not None else None,
            recurrence_id=intake.recurrence_id,
            calendar_id=held.collection_id if pending and held is not None else None,
            rrule=proposed.rrule, error=mail.error, overlaps=[],
            set_aside=key in set_aside, from_spam=mail.from_spam,
        ),
        span=None if intake.method == "CANCEL" else OverlapSpan(
            start=proposed.dtstart, end=proposed.dtend, all_day=proposed.all_day,
            object_id=held.id if held is not None else None, uid=proposed.uid,
        ),
    )


async def open_invitations(
    scope: Scope, *, with_overlaps: bool = True, now: datetime | None = None,
) -> list[InvitationItemOut]:
    """
    Everything that waits for the person (module docstring), each kind in
    turn and by start within it.

    Args:
        scope: The person
        with_overlaps: False leaves every item's `overlaps` empty, for a
            caller that only counts
        now: The moment "between now and twelve months ahead" starts

    Returns:
        The items, set aside and from spam included and flagged
    """
    now = now or datetime.now(timezone.utc)
    until = twelve_months_after(now)
    db = get_db_connection()
    object_repo = DavObjectRepository(db)
    intake_repo = CalendarIntakeRepository(db)
    async with db.session() as session:
        pairs = await CollectionRepository(db).list_by_kind("calendar", scope, session)
        all_prefs = await CalendarPrefsRepository(db).list_owned(scope, session)
        # Calendars an answer or a confirmed change can be written to.
        listable = {
            collection.id for collection, _ in pairs
            if collection.supports_vevent and not collection.read_only
            and calendar_is_enabled(collection, all_prefs.get(collection.id))
        }
        answerable = [
            (collection, all_prefs[collection.id]) for collection, _ in pairs
            if collection.id in listable and collection.id in all_prefs
            and all_prefs[collection.id].identity_id is not None
        ]
        emails = await linked_addresses(session, scope, (p for _, p in answerable))
        addresses = {
            collection.id: emails[prefs.identity_id] for collection, prefs in answerable
            if prefs.identity_id in emails
        }
        invited = await object_repo.list_invited(session, scope, addresses, now, until)
        sources = await intake_repo.source_mails(session, scope, [o.id for o in invited])
        mails = await intake_repo.open_mails(session, scope, now=now)
        held_ids = {
            m.intake.object_id for m in mails
            if m.intake.status == "pending_review" and m.intake.object_id is not None
        }
        held = {
            obj.id: obj for obj in (
                await session.execute(
                    select(DavObject).where(
                        DavObject.id.in_(held_ids), DavObject.deleted_at.is_(None),
                        DavObject.collection_id.in_(listable),
                        scope.dav_account_filter(DavObject.account_id),
                    )
                )
            ).scalars().all()
        } if held_ids else {}
        senders = await senders_of(session, [s.message_id for s in sources.values()])
        set_aside = (
            await InvitationSetAsideRepository(db).items(scope.user_id, session)
            if scope.user_id is not None else set()
        )

    window_start = utc_day(now)
    expanded, _ = await _expand_all(invited, window_start, utc_day(until) + timedelta(days=1))

    owed: list[tuple[uuid.UUID, ical.ParsedEvent, _Open]] = []
    for obj in invited:
        occurrence = _owed_answer(
            expanded.get(obj.id, []), addresses[obj.collection_id], now, until,
        )
        if occurrence is None:
            continue
        source = sources.get(obj.id)
        key = event_item(obj.id)
        owed.append((obj.id, occurrence, _Open(
            item=InvitationItemOut(
                item=key, kind="needs_answer", status=None,
                message_id=source.message_id if source else None, method=None,
                uid=occurrence.uid, summary=occurrence.summary,
                start=occurrence.dtstart, end=occurrence.dtend, all_day=occurrence.all_day,
                old_start=None, old_end=None, organizer=_organizer_out(occurrence),
                from_addr=senders.get(source.message_id) if source else None,
                object_id=obj.id, recurrence_id=occurrence.recurrence_id,
                calendar_id=obj.collection_id, rrule=occurrence.rrule, error=None,
                overlaps=[], set_aside=key in set_aside,
                from_spam=source.from_spam if source else False,
            ),
            span=OverlapSpan(
                start=occurrence.dtstart, end=occurrence.dtend, all_day=occurrence.all_day,
                object_id=obj.id, uid=occurrence.uid,
            ),
        )))

    handler = _handler()
    # The newest mail speaks for its occurrence (a change), or for its UID
    # (one in no calendar, sent again): mails come oldest first.
    reviews: dict[tuple[uuid.UUID | None, str | None], tuple[_Open, OpenMail]] = {}
    unfiled: dict[str, _Open] = {}
    # Rows written before intake recorded when their mail stops waiting:
    # recorded once read, so the next count no longer reads an ended one.
    learned: dict[uuid.UUID, datetime] = {}
    attachments = await handler.find_calendar_attachments([m.message_id for m in mails])
    async with db.session() as session:
        for mail in mails:
            data = attachments.get(mail.message_id)
            if data is None:
                continue
            try:
                invitation = ical.parse_itip_message(data)
            except ValueError:
                continue
            intake = mail.intake
            if intake.ends_at is None and (ends_at := invitation_ends_at(invitation)) is not None:
                learned[intake.id] = ends_at
            found = _mail_item(
                mail, invitation, held.get(intake.object_id) if intake.object_id else None,
                now, set_aside,
            )
            if found is None:
                continue
            if intake.status == "pending_review":
                reviews[(intake.object_id, intake.recurrence_id)] = (found, mail)
            elif await object_repo.find_event_in_scope_by_uid(
                session, scope, invitation.master.uid,
            ) is None:
                # An invitation that has since reached a calendar by another
                # way waits there for its answer, not here.
                unfiled[invitation.master.uid] = found

    try:
        await intake_repo.record_ends_at(learned)
    except Exception:
        # The list is right without it; only the next count reads more.
        logger.warning("Could not record when %d invitation mails end", len(learned), exc_info=True)

    # A change or cancellation held for the person stands for the answer it
    # changes: that occurrence is answered once the mail is applied, never
    # at its old state. One from spam holds nothing (reminders.HeldMail).
    held_by_event: dict[uuid.UUID, list[reminders.HeldMail]] = {}
    for _, mail in reviews.values():
        if not mail.from_spam and mail.intake.object_id is not None:
            held_by_event.setdefault(mail.intake.object_id, []).append(held_mail(mail.intake))
    answers = [
        entry for object_id, occurrence, entry in owed
        if reminders.held_change(occurrence, held_by_event.get(object_id, [])) is None
    ]

    ordered = [
        *sorted(answers, key=lambda o: o.item.start),
        *sorted((found for found, _ in reviews.values()), key=lambda o: o.item.start),
        *sorted(unfiled.values(), key=lambda o: o.item.start),
    ]
    if with_overlaps:
        asked = [o for o in ordered if o.span is not None]
        found_overlaps = await find_overlaps(scope, [o.span for o in asked if o.span])
        for entry, overlapping in zip(asked, found_overlaps, strict=True):
            entry.item.overlaps = overlap_out(overlapping)
    return [o.item for o in ordered]


def waiting_count(items: list[InvitationItemOut]) -> int:
    """How many items wait: those neither set aside nor from spam."""
    return sum(1 for i in items if not i.set_aside and not i.from_spam)


async def announce_invitations(scope: Scope) -> None:
    """Tell the person's open clients their invitations count, after
    something MailVerdict did may have changed it. A failure to work it
    out is logged, never raised: the change itself has already happened."""
    event_ring = get_event_ring()
    if event_ring is None or scope.user_id is None:
        return
    try:
        count = waiting_count(await open_invitations(scope, with_overlaps=False))
    except Exception:
        logger.warning("Could not count the invitations of %s", scope.user_id, exc_info=True)
        return
    await event_ring.add(scope.user_id, "calendar.invitations", {"count": count})


@router.get("", response_model=InvitationListResponse)
async def list_invitations(scope: Scope = Depends(current_scope)) -> InvitationListResponse:
    """Everything that waits for the person: invitations to answer, changes
    and cancellations by mail not applied, invitations in no calendar --
    with `count`, what is neither set aside nor from spam."""
    await _require_support()
    items = await open_invitations(scope)
    return InvitationListResponse(items=items, count=waiting_count(items))


@router.get("/count", response_model=InvitationCountResponse)
async def count_invitations(scope: Scope = Depends(current_scope)) -> InvitationCountResponse:
    """The list's `count` alone, without working out any overlap."""
    await _require_support()
    return InvitationCountResponse(
        count=waiting_count(await open_invitations(scope, with_overlaps=False)),
    )


@router.post("/set-aside", response_model=InvitationCountResponse)
async def set_invitations_aside(
    request: InvitationSetAsideRequest, scope: Scope = Depends(current_scope),
) -> InvitationCountResponse:
    """
    "Not now" for items of the list (`set_aside` true), or back (false),
    for the person on every device; answers the new count, which is also
    announced as `calendar.invitations`. An item that no longer waits is
    accepted as it is: whether it waits is the list's to say.

    Raises:
        HTTPException: 422 for a key the list never names, 404 for an event
            that does not exist, 403 for an event or mail account that is
            not the caller's
    """
    await _require_support()
    user_id = scope.require_user()
    keys: list[str] = []
    event_ids: list[uuid.UUID] = []
    for raw in request.items:
        try:
            kind, owner_id, msg_key = parse_item(raw)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if kind == "event":
            event_ids.append(owner_id)
            keys.append(event_item(owner_id))
        else:
            assert msg_key is not None
            scope.require_account(owner_id)
            keys.append(mail_item(owner_id, msg_key))
    if event_ids:
        db = get_db_connection()
        async with db.session() as session:
            accounts = dict(
                (
                    await session.execute(
                        select(DavObject.id, DavObject.account_id).where(
                            DavObject.id.in_(event_ids), DavObject.kind == "calendar",
                        )
                    )
                ).tuples().all()
            )
        for object_id in event_ids:
            if object_id not in accounts:
                raise HTTPException(status_code=404, detail="Event not found")
            scope.require_dav_account(accounts[object_id])

    db = get_db_connection()
    await InvitationSetAsideRepository(db).set(user_id, keys, request.set_aside)
    # An invitation set aside stops notifying: its alert is withdrawn now
    # rather than on the producer's next sweep.
    producer = get_reminder_producer_if_ready()
    if producer is not None:
        producer.note_user(user_id)
    count = waiting_count(await open_invitations(scope, with_overlaps=False))
    event_ring = get_event_ring()
    if event_ring is not None:
        await event_ring.add(user_id, "calendar.invitations", {"count": count})
    return InvitationCountResponse(count=count)


async def _load_message(message_id: uuid.UUID, scope: Scope) -> Message:
    """The message, once it is known to be in one of the caller's mail accounts."""
    db = get_db_connection()
    async with db.session() as session:
        message: Message | None = await session.scalar(
            select(Message).where(
                Message.id == message_id, scope.account_filter(Message.account_id),
            )
        )
    if message is None:
        raise HTTPException(status_code=404, detail="Message not found")
    return message


async def _parsed_invitation(message: Message) -> tuple[str, ical.ParsedInvitation]:
    handler = _handler()
    data = await handler.find_calendar_attachment(message.id)
    if data is None:
        raise HTTPException(
            status_code=404, detail="Message carries no calendar invitation",
        )
    try:
        return data, ical.parse_itip_message(data)
    except ValueError as exc:
        raise HTTPException(
            status_code=404, detail=f"Not a parseable calendar invitation: {exc}",
        ) from exc


async def _calendar_name(collection_id: uuid.UUID | None) -> str | None:
    if collection_id is None:
        return None
    collection = await CollectionRepository(get_db_connection()).get_by_id(collection_id)
    if collection is None:
        return None
    return collection.display_name or collection.slug


async def _build_response(
    message: Message, invitation: ical.ParsedInvitation, scope: Scope,
) -> InvitationResponse:
    db = get_db_connection()
    handler = _handler()
    intake_repo = CalendarIntakeRepository(db)
    object_repo = DavObjectRepository(db)
    reply_repo = CalendarReplyRepository(db)

    msg_key = message.msg_key
    intake_row = await intake_repo.get_by_account_msg_key(message.account_id, msg_key)

    if intake_row is not None:
        status = intake_row.status
        collection_id = intake_row.collection_id
        object_id = intake_row.object_id
        sequence = (
            intake_row.sequence
            if intake_row.sequence is not None
            else invitation.master.sequence
        )
    else:
        decision = await handler.decide(message.account_id, message, invitation)
        if decision.existing is not None:
            # updated/ignored_stale/pending_review -- already true of the
            # held object regardless of whether a listener ever ran on
            # this message.
            status = decision.status
            collection_id = decision.collection_id
            object_id = decision.existing.id
        elif invitation.method in ("REQUEST", "CANCEL"):
            # decide()'s own existing-object lookup is scoped to DAV
            # accounts reachable from this mail account's identities --
            # correct for what the automatic listener may touch, but POST
            # .../import (a person confirming this exact message) resolves
            # a UID anywhere, unscoped. Without checking that here too, a
            # card could say "unlinked -- pick a calendar" for an
            # invitation whose UID actually collides with an object POST
            # would go on to silently update instead of the one the
            # person just chose -- describe what POST will actually do.
            unscoped_existing = await object_repo.find_by_uid_in_scope(invitation.master.uid, scope)
            if unscoped_existing is not None:
                status = "pending_review"
                collection_id = unscoped_existing.collection_id
                object_id = unscoped_existing.id
            else:
                status = "ignored" if decision.status == "ignored" else "unlinked"
                collection_id = None
                object_id = None
        else:
            # decide()'s "imported" describes what an auto-import WOULD
            # do, not something that has actually happened -- nothing is
            # written here, so nothing has been imported yet either way.
            status = "ignored" if decision.status == "ignored" else "unlinked"
            collection_id = None
            object_id = None
        sequence = invitation.master.sequence

    error: str | None = None
    if object_id is not None:
        errors = await object_repo.get_unresolved_errors([object_id])
        found_error = errors.get(object_id)
        if found_error is not None:
            status = "failed"
            error = found_error

    attendee_identity = await handler.resolve_attendee_identity(message.account_id, invitation)

    own_reply = (
        await resolve_own_reply(reply_repo, object_id, invitation.master.recurrence_id)
        if object_id is not None
        else None
    )

    found_overlaps = None
    if invitation.method == "REQUEST":
        [overlapping] = await find_overlaps(scope, [OverlapSpan(
            start=invitation.master.dtstart, end=invitation.master.dtend,
            all_day=invitation.master.all_day, object_id=object_id, uid=invitation.master.uid,
        )])
        found_overlaps = overlap_out(overlapping)

    return InvitationResponse(
        message_id=message.id,
        method=invitation.method,  # type: ignore[arg-type]
        status=status,  # type: ignore[arg-type]
        uid=invitation.master.uid,
        summary=invitation.master.summary,
        dtstart=invitation.master.dtstart,
        dtend=invitation.master.dtend,
        all_day=invitation.master.all_day,
        location=invitation.master.location,
        organizer=(
            EventOrganizerOut(
                email=invitation.master.organizer.email, cn=invitation.master.organizer.cn,
            )
            if invitation.master.organizer is not None
            else None
        ),
        attendees=[
            EventAttendeeOut(email=a.email, cn=a.cn, partstat=a.partstat, role=a.role)  # type: ignore[arg-type]
            for a in invitation.master.attendees
        ],
        own_address=attendee_identity.email if attendee_identity is not None else None,
        sequence=sequence,
        calendar_id=collection_id,
        calendar_name=await _calendar_name(collection_id),
        object_id=object_id,
        error=error,
        own_reply=own_reply,
        from_addr=message.from_addr,
        overlaps=found_overlaps,
    )


@router.get("/{message_id}", response_model=InvitationResponse)
async def get_invitation(
    message_id: uuid.UUID, scope: Scope = Depends(current_scope),
) -> InvitationResponse:
    """The parsed invitation, its intake status, and the calendar it
    ended up in (or would, or did before something went wrong)."""
    await _require_support()
    message = await _load_message(message_id, scope)
    _data, invitation = await _parsed_invitation(message)
    return await _build_response(message, invitation, scope)


async def _refused_import(message: Message, scope: Scope) -> uuid.UUID | None:
    """The event an earlier import of this mail made here and the calendar
    server refused, so that it never was on the server; None otherwise."""
    db = get_db_connection()
    objects = DavObjectRepository(db)
    intake = await CalendarIntakeRepository(db).get_by_account_msg_key(
        message.account_id, message.msg_key,
    )
    if intake is None or intake.object_id is None or intake.status != "imported":
        return None
    event = await objects.get_live(intake.object_id, "calendar", scope)
    if event is None or event.href is not None:
        return None
    return event.id if await objects.get_unresolved_errors([event.id]) else None


@router.post("/{message_id}/import", response_model=InvitationResponse)
async def import_invitation(
    message_id: uuid.UUID, request: ImportInvitationRequest,
    scope: Scope = Depends(current_scope),
) -> InvitationResponse:
    """
    Import a genuinely new invitation the listener left unlinked, retry
    one that dead-lettered, or confirm a `pending_review` REQUEST/CANCEL
    against an object that already exists -- this is the confirmation
    api/calendar/intake.py's own module docstring describes, the one
    place an emailed change to an existing event actually takes effect.
    `calendar_id` is only needed for the first two cases (there is
    nowhere else to put a brand-new object); confirming a REQUEST/CANCEL
    always resolves the target from the existing object itself, the same
    invariant calendar/intake.py's own decide() enforces for a live
    arrival, and calendar_id is ignored if given.

    A CANCEL is applied as a cancellation (STATUS:CANCELLED), never
    merged into the object's fields the way a REQUEST is -- a `.ics`
    carrying METHOD:CANCEL commonly has little more than the UID and
    ORGANIZER, and would otherwise blank out the event it is meant to
    cancel.
    """
    await _require_support()
    message = await _load_message(message_id, scope)
    data, invitation = await _parsed_invitation(message)

    # A CANCEL never introduces a recurrence rule -- mark_cancelled()
    # only ever writes STATUS:CANCELLED onto the object already stored.
    # calendar/intake.py's own auto-import quarantines the identical
    # rule instead of refusing outright, but confirming by hand is a
    # synchronous action with a response the person sees immediately, so
    # refusing here is not the silent drop that quarantining elsewhere is
    # for -- it is the same check, reported plainly rather than reasoned
    # about at a distance.
    if invitation.method != "CANCEL" and invitation.master.rrule is not None:
        try:
            ical.validate_rrule_frequency(invitation.master.rrule)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"This invitation's recurrence rule is not supported: {exc}",
            ) from exc

    db = get_db_connection()
    collection_repo = CollectionRepository(db)
    object_repo = DavObjectRepository(db)
    existing = await object_repo.find_by_uid_in_scope(invitation.master.uid, scope)
    # An import the server refused never became an event anywhere else. Its
    # retry may name another calendar, so it starts over instead of updating
    # the one that was refused.
    refused = await _refused_import(message, scope)
    if existing is not None and existing.id == refused:
        existing = None

    if existing is not None:
        target_collection = await collection_repo.get_by_id(existing.collection_id)
        if target_collection is not None:
            require_writable(target_collection)
        if invitation.method == "CANCEL":
            new_data = ical.mark_cancelled(
                existing.data, recurrence_id=invitation.master.recurrence_id,
            )
            status = "cancelled"
        else:
            fixed = ical.set_schedule_agent_client_on_organizer(ical.strip_method(data))
            new_data = (
                ical.merge_exception(existing.data, fixed, invitation.master.recurrence_id)
                if invitation.master.recurrence_id is not None
                else fixed
            )
            status = "updated"
        dav_account_id, target_collection_id = existing.account_id, existing.collection_id
    elif invitation.method == "CANCEL":
        raise HTTPException(status_code=404, detail="Nothing to cancel: event not found")
    else:
        if request.calendar_id is None:
            raise HTTPException(
                status_code=400, detail="calendar_id is required to import a new invitation",
            )
        collection = await collection_repo.get_owned(request.calendar_id, scope)
        if collection is None or collection.deleted_at is not None or collection.kind != "calendar":
            raise HTTPException(status_code=404, detail="Calendar not found")
        require_writable(collection)
        new_data = ical.set_schedule_agent_client_on_organizer(ical.strip_method(data))
        dav_account_id, target_collection_id = collection.account_id, request.calendar_id
        status = "imported"

    intake_repo = CalendarIntakeRepository(db)
    msg_key = message.msg_key
    intake_row = await intake_repo.get_by_account_msg_key(message.account_id, msg_key)
    # The event and what became of the mail, together or not at all.
    async with db.session() as session:
        if existing is not None:
            object_id = existing.id
            await replace_object_data(session, object_id, new_data)
        else:
            if refused is not None:
                await delete_object(session, refused)
            object_id = (await create_object(
                session, dav_account_id=dav_account_id, collection_id=target_collection_id,
                data=new_data,
            )).id
        if intake_row is None:
            await intake_repo.create_if_absent(
                session,
                account_id=message.account_id, msg_key=msg_key, ical_uid=invitation.master.uid,
                method=invitation.method, sequence=invitation.master.sequence,
                recurrence_id=invitation.master.recurrence_id,
                dav_account_id=dav_account_id, collection_id=target_collection_id,
                object_id=object_id, status=status, reason=None,
                ends_at=invitation_ends_at(invitation),
            )
        else:
            await intake_repo.update_status(
                intake_row.id, status=status, reason=None, session=session,
                dav_account_id=dav_account_id, collection_id=target_collection_id,
                object_id=object_id, ends_at=invitation_ends_at(invitation),
            )

    if request.link:
        handler = _handler()
        identity = await handler.resolve_attendee_identity(message.account_id, invitation)
        if identity is None:
            raise HTTPException(
                status_code=422,
                detail="No identity among the attendees to link this calendar to",
            )
        await CalendarPrefsRepository(db).update(
            target_collection_id, identity_id=identity.id, intake=True,
        )

    if scope.user_id is not None:
        # Confirmed: the mail no longer waits, and a change applied to an
        # event may ask for an answer again, which a "Not now" given before
        # must not hide.
        done = [mail_item(message.account_id, msg_key)]
        if existing is not None:
            done.append(event_item(object_id))
        await InvitationSetAsideRepository(db).set(scope.user_id, done, set_aside=False)
    response = await _build_response(message, invitation, scope)
    await announce_invitations(scope)
    return response
