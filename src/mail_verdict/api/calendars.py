"""
Calendar API endpoints -- dav_collections of kind='calendar' merged with
calendar_prefs, plus the identity-to-calendar mapping document.

GET    /api/calendars           -- every visible calendar, prefs merged in
POST   /api/calendars           -- create one on the server
PATCH  /api/calendars/:id       -- rename, recolour, link an identity, set intake
DELETE /api/calendars/:id       -- destroy it and every event in it, irreversibly
GET    /api/calendar/links      -- the whole identity-to-calendar mapping
PUT    /api/calendar/links      -- replace it, optimistic on base_revision
GET    /api/addressbooks        -- every visible address book
POST   /api/addressbooks        -- create one on the server

Requires PostIMAP >= 1.6.0 -- see postimap/contract.py's MIN_DAV_SERVICE_VERSION.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select

from mail_verdict.alerts.calendar_reminders import get_reminder_producer_if_ready
from mail_verdict.api.deps import current_scope
from mail_verdict.api.events import get_event_ring
from mail_verdict.api.schemas import (
    AddressbookCreateRequest,
    AddressbookSummaryResponse,
    CalendarCreateRequest,
    CalendarIntakeState,
    CalendarLinkRowOut,
    CalendarLinksOut,
    CalendarLinksUpdateRequest,
    CalendarResponse,
    CalendarUpdateRequest,
)
from mail_verdict.auth.ownership import account_display_name
from mail_verdict.auth.scope import Scope
from mail_verdict.calendar.prefs import (
    calendar_is_enabled,
    calendar_notifies,
    resolve_default_reminder,
)
from mail_verdict.calendar.repository import (
    CalendarLinksRevisionRepository,
    CalendarPrefsRepository,
    CollectionRepository,
    DavAccountRepository,
    get_identity_in_scope,
)
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import CalendarPrefs, DavAccount, DavCollection, Identity
from mail_verdict.postimap.actions import create_collection, delete_collection, update_collection
from mail_verdict.postimap.contract import read_postimap_info, supports_dav
from mail_verdict.settings.service import get_settings_service

router = APIRouter(prefix="/calendars", tags=["calendars"])
links_router = APIRouter(prefix="/calendar/links", tags=["calendars"])
addressbooks_router = APIRouter(prefix="/addressbooks", tags=["contacts"])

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


def require_writable(collection: DavCollection) -> None:
    """
    Refuse (400) a write into a calendar or address book the DAV server
    grants read access only. The mirror would take the write and the server
    refuse it, so the caller would see success while the change ends as a
    sync error. Every route writing an event or a contact asks this first,
    for the collection it writes into.

    Raises:
        HTTPException: 400 "This calendar is read-only" / "This address book
            is read-only"
    """
    if collection.read_only:
        noun = "calendar" if collection.kind == "calendar" else "address book"
        raise HTTPException(status_code=400, detail=f"This {noun} is read-only")


def _slugify(display_name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", display_name.lower()).strip("-")
    return slug or uuid.uuid4().hex[:8]


def _intake_state(prefs: CalendarPrefs | None) -> CalendarIntakeState:
    """`intake` is a database bool; the wire type is a three-value enum.
    This never emits "import" -- calendar_prefs has no state between
    "not the intake calendar" and "the intake calendar", and the "import
    without linking" idea the UI's third value implies is already covered
    at the per-message level by ImportInvitationRequest.link. See the
    report to main for where this needs a deliberate decision instead."""
    if prefs is not None and prefs.intake and prefs.identity_id is not None:
        return "import_and_link"
    return "none"


def _calendar_settings(scope: Scope) -> dict[str, Any]:
    """The calendar defaults a calendar's own reminder prefs fall back to:
    the caller's own."""
    return get_settings_service().get_for_user("calendar", scope.user_id)


def _to_response(
    collection: DavCollection, account: DavAccount, prefs: CalendarPrefs | None,
    calendar_settings: dict[str, Any],
) -> CalendarResponse:
    return CalendarResponse(
        id=collection.id,
        dav_account_id=account.id,
        dav_account_name=account_display_name(account.name),
        display_name=collection.display_name or collection.slug,
        color=collection.color or "",
        color_override=prefs.color_override if prefs else None,
        is_visible=prefs.is_visible if prefs else True,
        is_enabled=calendar_is_enabled(collection, prefs),
        read_only=collection.read_only,
        identity_id=prefs.identity_id if prefs else None,
        intake=_intake_state(prefs),
        supported_components=list(collection.supported_components or []),
        holds_events=collection.supports_vevent,
        sync_error=collection.sync_error,
        initial_sync_done=collection.initial_sync_done,
        total_count=collection.total_count,
        default_reminder_minutes=prefs.default_reminder_minutes if prefs else None,
        reminders_enabled=prefs.reminders_enabled if prefs else None,
        resolved_default_reminder_minutes=resolve_default_reminder(prefs, calendar_settings),
        notify_reminders=calendar_notifies(collection, prefs),
    )


@router.get("", response_model=list[CalendarResponse])
async def list_calendars(scope: Scope = Depends(current_scope)) -> list[CalendarResponse]:
    """Every non-deleted calendar, prefs merged in."""
    await _require_support()
    db = get_db_connection()
    collection_repo = CollectionRepository(db)
    prefs_repo = CalendarPrefsRepository(db)
    pairs = await collection_repo.list_by_kind("calendar", scope)
    all_prefs = await prefs_repo.list_owned(scope)
    settings = _calendar_settings(scope)
    return [_to_response(c, a, all_prefs.get(c.id), settings) for c, a in pairs]


@router.post("", response_model=CalendarResponse, status_code=201)
async def create_calendar(
    request: CalendarCreateRequest, scope: Scope = Depends(current_scope),
) -> CalendarResponse:
    """Create a calendar on the server. PostIMAP issues MKCALENDAR and
    writes href back once it lands."""
    await _require_support()
    db = get_db_connection()
    account_repo = DavAccountRepository(db)
    account = await account_repo.get_by_id(request.dav_account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="DAV account not found")
    scope.require_dav_account(account.id)

    async with db.session() as session:
        collection = await create_collection(
            session, dav_account_id=request.dav_account_id, kind="calendar",
            slug=_slugify(request.display_name), display_name=request.display_name,
            color=request.color,
        )
    return _to_response(collection, account, None, _calendar_settings(scope))


@router.patch("/{collection_id}", response_model=CalendarResponse)
async def update_calendar(
    collection_id: uuid.UUID, request: CalendarUpdateRequest,
    scope: Scope = Depends(current_scope),
) -> CalendarResponse:
    """Rename/recolour on the server, or change the local prefs (colour
    override, visibility, identity link, intake, reminder defaults, and
    whether its events remind at all)."""
    await _require_support()
    db = get_db_connection()
    collection_repo = CollectionRepository(db)
    collection = await collection_repo.get_by_id(collection_id)
    if collection is None or collection.deleted_at is not None or collection.kind != "calendar":
        raise HTTPException(status_code=404, detail="Calendar not found")
    scope.require_dav_account(collection.account_id)

    values = request.model_dump(exclude_unset=True)
    if values.get("identity_id") is not None:
        # A calendar is only ever linked to an identity of the caller's own.
        if await get_identity_in_scope(db, scope, values["identity_id"]) is None:
            raise HTTPException(status_code=404, detail="Identity not found")

    if "display_name" in values:
        async with db.session() as session:
            await update_collection(session, collection_id, display_name=values["display_name"])

    prefs_repo = CalendarPrefsRepository(db)
    prefs_fields: dict[str, object] = {}
    if "color_override" in values:
        prefs_fields["color_override"] = values["color_override"]
    if "is_visible" in values:
        prefs_fields["is_visible"] = values["is_visible"]
    if "is_enabled" in values:
        prefs_fields["is_enabled"] = values["is_enabled"]
    if "identity_id" in values:
        prefs_fields["identity_id"] = values["identity_id"]
    if "default_reminder_minutes" in values:
        prefs_fields["default_reminder_minutes"] = values["default_reminder_minutes"]
    if "reminders_enabled" in values:
        prefs_fields["reminders_enabled"] = values["reminders_enabled"]
    if "notify_reminders" in values:
        prefs_fields["notify_reminders"] = values["notify_reminders"]
    if "intake" in values:
        wants_intake = values["intake"] in ("import", "import_and_link")
        prefs_fields["intake"] = wants_intake
        if wants_intake and "identity_id" not in values:
            existing_prefs = await prefs_repo.get(collection_id)
            if existing_prefs is None or existing_prefs.identity_id is None:
                raise HTTPException(
                    status_code=400,
                    detail="A calendar needs an identity before it can receive invitations",
                )

    prefs: CalendarPrefs | None
    if prefs_fields:
        prefs = await prefs_repo.update(collection_id, **prefs_fields)
        # calendar_prefs is MailVerdict-owned, so unlike display_name above
        # (a write to PostIMAP's own dav_collections, already announced via
        # postimap_events) nothing else tells a second open browser this
        # calendar's colour, visibility or identity link just changed.
        event_ring = get_event_ring()
        if event_ring is not None:
            await event_ring.add(
                collection.account_id, "calendar.collection",
                {"dav_account_id": str(collection.account_id), "calendar_id": str(collection_id)},
            )
        # Whether this calendar reminds may have changed: the person's
        # reminder alerts follow now rather than on the producer's next sweep.
        producer = get_reminder_producer_if_ready()
        if producer is not None and scope.user_id is not None:
            producer.note_user(scope.user_id)
    else:
        prefs = await prefs_repo.get(collection_id)

    account_repo = DavAccountRepository(db)
    account = await account_repo.get_by_id(collection.account_id)
    assert account is not None
    collection = await collection_repo.get_by_id(collection_id)
    assert collection is not None
    return _to_response(collection, account, prefs, _calendar_settings(scope))


@router.delete("/{collection_id}", status_code=204)
async def delete_calendar(
    collection_id: uuid.UUID,
    confirm_event_count: int | None = Query(
        default=None,
        description=(
            "Required to actually delete. Omit it (or get it wrong) and the "
            "request fails with a 409 naming the calendar's current event "
            "count; repeat the call with that number to confirm."
        ),
    ),
    scope: Scope = Depends(current_scope),
) -> None:
    """Delete a calendar -- destroys every event in it on the server,
    irreversibly. There is no undo."""
    await _require_support()
    db = get_db_connection()
    collection_repo = CollectionRepository(db)
    collection = await collection_repo.get_by_id(collection_id)
    if collection is None or collection.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Calendar not found")
    scope.require_dav_account(collection.account_id)

    if confirm_event_count != collection.total_count:
        raise HTTPException(
            status_code=409,
            detail=(
                f"This calendar holds {collection.total_count} event(s), all destroyed "
                "on the server irreversibly if deleted. Repeat the request with "
                f"?confirm_event_count={collection.total_count} to proceed."
            ),
        )

    async with db.session() as session:
        await delete_collection(session, collection_id)


@addressbooks_router.get("", response_model=list[AddressbookSummaryResponse])
async def list_addressbooks(
    scope: Scope = Depends(current_scope),
) -> list[AddressbookSummaryResponse]:
    """Every non-deleted address book."""
    await _require_support()
    collection_repo = CollectionRepository(get_db_connection())
    pairs = await collection_repo.list_by_kind("addressbook", scope)
    return [
        AddressbookSummaryResponse(
            id=c.id, dav_account_id=a.id, dav_account_name=account_display_name(a.name),
            display_name=c.display_name or c.slug, read_only=c.read_only,
            total_count=c.total_count,
        )
        for c, a in pairs
    ]


@addressbooks_router.post("", response_model=AddressbookSummaryResponse, status_code=201)
async def create_addressbook(
    request: AddressbookCreateRequest, scope: Scope = Depends(current_scope),
) -> AddressbookSummaryResponse:
    """Create an address book on the server. PostIMAP issues MKCOL and
    writes href back once it lands."""
    await _require_support()
    db = get_db_connection()
    account_repo = DavAccountRepository(db)
    account = await account_repo.get_by_id(request.dav_account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="DAV account not found")
    scope.require_dav_account(account.id)

    async with db.session() as session:
        collection = await create_collection(
            session, dav_account_id=request.dav_account_id, kind="addressbook",
            slug=_slugify(request.display_name), display_name=request.display_name,
        )
    return AddressbookSummaryResponse(
        id=collection.id, dav_account_id=account.id,
        dav_account_name=account_display_name(account.name),
        display_name=collection.display_name or collection.slug,
        read_only=collection.read_only, total_count=collection.total_count,
    )


# --- The identity-to-calendar mapping ---


@links_router.get("", response_model=CalendarLinksOut)
async def get_calendar_links(scope: Scope = Depends(current_scope)) -> CalendarLinksOut:
    """The whole mapping as one document: every identity, the calendars
    linked to it, and which one (if any) receives its invitations."""
    await _require_support()
    db = get_db_connection()
    async with db.session() as session:
        identity_result = await session.execute(
            select(Identity)
            .where(scope.account_filter(Identity.account_id))
            .order_by(Identity.created_at)
        )
        identities = identity_result.scalars().all()
        prefs_result = await session.execute(
            select(CalendarPrefs)
            .join(DavCollection, DavCollection.id == CalendarPrefs.collection_id)
            .where(scope.dav_account_filter(DavCollection.account_id))
        )
        prefs_rows = prefs_result.scalars().all()

    by_identity: dict[uuid.UUID, list[CalendarPrefs]] = {}
    for prefs in prefs_rows:
        if prefs.identity_id is not None:
            by_identity.setdefault(prefs.identity_id, []).append(prefs)

    revision = await CalendarLinksRevisionRepository(db).current(scope.require_user())
    rows = [
        CalendarLinkRowOut(
            identity_id=identity.id,
            identity_address=identity.email,
            account_id=identity.account_id,
            calendar_ids=[p.collection_id for p in by_identity.get(identity.id, [])],
            receives_invitations_calendar_id=next(
                (p.collection_id for p in by_identity.get(identity.id, []) if p.intake), None,
            ),
        )
        for identity in identities
    ]
    return CalendarLinksOut(base_revision=revision, rows=rows)


async def _require_own_link_targets(
    scope: Scope, request: CalendarLinksUpdateRequest,
) -> None:
    """Every identity and calendar a mapping document names must exist and
    be the caller's own: an identity of one of their mail accounts, a
    calendar in one of their DAV accounts. A missing one is a 404, someone
    else's a 403."""
    identity_ids = {row.identity_id for row in request.rows}
    calendar_ids = {calendar_id for row in request.rows for calendar_id in row.calendar_ids}
    async with get_db_connection().session() as session:
        identity_accounts = {
            identity_id: account_id
            for identity_id, account_id in (
                await session.execute(
                    select(Identity.id, Identity.account_id).where(Identity.id.in_(identity_ids))
                )
            ).all()
        }
        calendars = {
            collection_id: (account_id, kind, deleted_at)
            for collection_id, account_id, kind, deleted_at in (
                await session.execute(
                    select(
                        DavCollection.id, DavCollection.account_id, DavCollection.kind,
                        DavCollection.deleted_at,
                    ).where(DavCollection.id.in_(calendar_ids))
                )
            ).all()
        }
    for identity_id in identity_ids:
        if identity_id not in identity_accounts:
            raise HTTPException(status_code=404, detail="Identity not found")
        scope.require_account(identity_accounts[identity_id])
    for calendar_id in calendar_ids:
        found = calendars.get(calendar_id)
        if found is None or found[1] != "calendar" or found[2] is not None:
            raise HTTPException(status_code=404, detail="Calendar not found")
        scope.require_dav_account(found[0])


@links_router.put("", response_model=CalendarLinksOut)
async def update_calendar_links(
    request: CalendarLinksUpdateRequest, scope: Scope = Depends(current_scope),
) -> CalendarLinksOut:
    """Replace the whole mapping document. Every identity with linked
    calendars must name exactly one as receives_invitations_calendar_id;
    a calendar named by more than one identity is rejected outright."""
    await _require_support()
    db = get_db_connection()
    revision_repo = CalendarLinksRevisionRepository(db)
    current_revision = await revision_repo.current(scope.require_user())
    if request.base_revision != current_revision:
        raise HTTPException(
            status_code=409,
            detail=f"base_revision {request.base_revision} is stale -- "
            f"current revision is {current_revision}",
        )

    seen_calendars: dict[uuid.UUID, uuid.UUID] = {}
    for row in request.rows:
        if row.calendar_ids and row.receives_invitations_calendar_id is None:
            raise HTTPException(
                status_code=422,
                detail=f"identity {row.identity_id} links calendars but names none "
                "as receives_invitations_calendar_id",
            )
        if (
            row.receives_invitations_calendar_id is not None
            and row.receives_invitations_calendar_id not in row.calendar_ids
        ):
            raise HTTPException(
                status_code=422,
                detail=f"identity {row.identity_id}'s receives_invitations_calendar_id "
                "is not among its own calendar_ids",
            )
        for calendar_id in row.calendar_ids:
            if calendar_id in seen_calendars and seen_calendars[calendar_id] != row.identity_id:
                raise HTTPException(
                    status_code=422,
                    detail=f"calendar {calendar_id} is linked to more than one identity",
                )
            seen_calendars[calendar_id] = row.identity_id

    await _require_own_link_targets(scope, request)

    async with db.session() as session:
        # Only the caller's own links are replaced: calendars of other
        # users' DAV accounts keep theirs.
        existing_result = await session.execute(
            select(CalendarPrefs)
            .join(DavCollection, DavCollection.id == CalendarPrefs.collection_id)
            .where(
                CalendarPrefs.identity_id.isnot(None),
                scope.dav_account_filter(DavCollection.account_id),
            )
        )
        existing = existing_result.scalars().all()
        new_links = {
            (row.identity_id, calendar_id)
            for row in request.rows
            for calendar_id in row.calendar_ids
        }
        for prefs in existing:
            assert prefs.identity_id is not None
            if (prefs.identity_id, prefs.collection_id) not in new_links:
                prefs.identity_id = None
                prefs.intake = False
        await session.flush()

        for row in request.rows:
            for calendar_id in row.calendar_ids:
                result = await session.execute(
                    select(CalendarPrefs).where(CalendarPrefs.collection_id == calendar_id)
                )
                link_prefs = result.scalar_one_or_none()
                if link_prefs is None:
                    link_prefs = CalendarPrefs(
                        collection_id=calendar_id, user_id=scope.require_user(),
                    )
                    session.add(link_prefs)
                link_prefs.identity_id = row.identity_id
                link_prefs.intake = calendar_id == row.receives_invitations_calendar_id
        await session.flush()

        await revision_repo.bump(session, scope.require_user())

    # calendar_prefs and the revision counter are both MailVerdict's own, so
    # nothing upstream tells a second open browser the mapping changed --
    # and it holds a base_revision that is now stale, so its next save would
    # be refused with a 409 rather than merged. The document belongs to one
    # user, so it goes to that user's own ring key.
    event_ring = get_event_ring()
    if event_ring is not None:
        await event_ring.add(scope.require_user(), "calendar.links_changed", {})

    return await get_calendar_links(scope)
