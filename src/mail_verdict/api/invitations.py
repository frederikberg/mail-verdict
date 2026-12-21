"""
Invitation API endpoints -- the message-shaped view of calendar/intake.py.

GET  /api/calendar/invitations/:message_id          -- parsed invitation + intake status
POST /api/calendar/invitations/:message_id/import   -- manual import (or retry) into a calendar

Requires PostIMAP >= 1.6.0 -- see postimap/contract.py's MIN_DAV_SERVICE_VERSION.

GET never writes. For a message calendar/intake.py's listener already
processed, this reads the calendar_intake row it left; for one it never
saw (backfilled mail, or intake wired up after the message arrived), it
runs the same decide() the listener would have, without applying it --
"backfilled mail is never imported automatically" is about the listener,
not about a person looking at the message and choosing "add to
calendar", which is exactly what POST .../import is for.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from mail_verdict.api.calendar_events import resolve_own_reply
from mail_verdict.api.calendars import require_writable
from mail_verdict.api.deps import current_scope
from mail_verdict.api.schemas import (
    EventAttendeeOut,
    EventOrganizerOut,
    ImportInvitationRequest,
    InvitationResponse,
)
from mail_verdict.auth.scope import Scope
from mail_verdict.calendar import ical
from mail_verdict.calendar.intake import CalendarIntakeHandler
from mail_verdict.calendar.repository import (
    CalendarIntakeRepository,
    CalendarPrefsRepository,
    CalendarReplyRepository,
    CollectionRepository,
    DavAccountRepository,
    DavObjectRepository,
)
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import Message
from mail_verdict.database.msg_key import compute_msg_key
from mail_verdict.postimap.actions import create_object, replace_object_data
from mail_verdict.postimap.contract import read_postimap_info, supports_dav

router = APIRouter(prefix="/calendar/invitations", tags=["calendar"])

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


async def _load_message(message_id: uuid.UUID, scope: Scope) -> Message:
    """The message, once it is known to be in one of the caller's mail accounts."""
    db = get_db_connection()
    async with db.session() as session:
        result = await session.execute(select(Message).where(Message.id == message_id))
        message = result.scalar_one_or_none()
    if message is None:
        raise HTTPException(status_code=404, detail="Message not found")
    scope.require_account(message.account_id)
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

    msg_key = compute_msg_key(
        account_id=message.account_id, message_id_hdr=message.message_id,
        from_addr=message.from_addr, subject=message.subject,
        received_at=message.received_at, size_bytes=message.size_bytes,
    )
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
        async with db.session() as session:
            await replace_object_data(session, existing.id, new_data)
        dav_account_id, target_collection_id, object_id = (
            existing.account_id, existing.collection_id, existing.id,
        )
    elif invitation.method == "CANCEL":
        raise HTTPException(status_code=404, detail="Nothing to cancel: event not found")
    else:
        if request.calendar_id is None:
            raise HTTPException(
                status_code=400, detail="calendar_id is required to import a new invitation",
            )
        collection = await collection_repo.get_by_id(request.calendar_id)
        if collection is None or collection.deleted_at is not None or collection.kind != "calendar":
            raise HTTPException(status_code=404, detail="Calendar not found")
        scope.require_dav_account(collection.account_id)
        require_writable(collection)
        fixed = ical.set_schedule_agent_client_on_organizer(ical.strip_method(data))
        async with db.session() as session:
            obj = await create_object(
                session, dav_account_id=collection.account_id,
                collection_id=request.calendar_id, data=fixed,
            )
        dav_account_id, target_collection_id, object_id = (
            collection.account_id, request.calendar_id, obj.id,
        )
        status = "imported"

    intake_repo = CalendarIntakeRepository(db)
    msg_key = compute_msg_key(
        account_id=message.account_id, message_id_hdr=message.message_id,
        from_addr=message.from_addr, subject=message.subject,
        received_at=message.received_at, size_bytes=message.size_bytes,
    )
    intake_row = await intake_repo.get_by_account_msg_key(message.account_id, msg_key)
    if intake_row is None:
        await intake_repo.create_if_absent(
            account_id=message.account_id, msg_key=msg_key, ical_uid=invitation.master.uid,
            method=invitation.method, sequence=invitation.master.sequence,
            recurrence_id=invitation.master.recurrence_id,
            dav_account_id=dav_account_id, collection_id=target_collection_id,
            object_id=object_id, status=status, reason=None,
        )
    else:
        await intake_repo.update_status(
            intake_row.id, status=status, reason=None,
            dav_account_id=dav_account_id, collection_id=target_collection_id,
            object_id=object_id,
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

    return await _build_response(message, invitation, scope)
