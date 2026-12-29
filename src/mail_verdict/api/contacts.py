"""
Contact API endpoints -- dav_objects of kind='addressbook'.

POST   /api/contacts/list         -- list, paged, optional address-book filter and search
GET    /api/contacts/changes      -- what changed and what was removed since a sync token
GET    /api/contacts/recent       -- the contacts mail was last exchanged with
POST   /api/contacts/search       -- one row per email address, for compose autocomplete;
                                     `recent` adds people mailed with
GET    /api/contacts/:id          -- structured detail, parsed from the vCard body
POST   /api/contacts              -- create
PATCH  /api/contacts/:id          -- edit (full replacement per given field)
DELETE /api/contacts/:id          -- delete

Every write refuses a read-only address book up front (require_writable).

Requires PostIMAP >= 1.6.0 -- see postimap/contract.py's MIN_DAV_SERVICE_VERSION.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import bisect
import concurrent.futures
import contextlib
import json
import logging
import uuid
from collections.abc import Iterator
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Response

from mail_verdict.api.calendars import require_writable
from mail_verdict.api.deps import current_scope
from mail_verdict.api.image_exceptions import is_sender_image_allowed
from mail_verdict.api.schemas import (
    ContactAddressIO,
    ContactChangesResponse,
    ContactCreateRequest,
    ContactEmailIO,
    ContactGroupOut,
    ContactGroupsResponse,
    ContactListResponse,
    ContactNameIO,
    ContactPhoneIO,
    ContactPhotoIndexEntry,
    ContactPhotoIndexResponse,
    ContactPhotoOut,
    ContactResponse,
    ContactSearchHitOut,
    ContactUpdateRequest,
    RecentContactOut,
    RecentContactsResponse,
)
from mail_verdict.api.sync_tokens import (
    CHANGES_OVERLAP,
    MAX_CHANGES,
    mint_sync_token,
    read_sync_token,
)
from mail_verdict.auth.scope import Scope
from mail_verdict.calendar import vcard
from mail_verdict.calendar.contact_repository import (
    ContactEntry,
    ContactRepository,
    order_key,
)
from mail_verdict.calendar.repository import CollectionRepository, DavObjectRepository
from mail_verdict.correspondents.index import suggest as suggest_correspondents
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import DavCollection, DavObject
from mail_verdict.postimap.actions import create_object, delete_object, replace_object_data
from mail_verdict.postimap.contract import read_postimap_info, supports_dav
from mail_verdict.processes.search import SearchUnavailable
from mail_verdict.search.contacts import contact_groups, contact_photos

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/contacts", tags=["contacts"])

_UNSUPPORTED_DETAIL = (
    "Calendars and contacts require PostIMAP service_version >= 1.6.0; "
    "the running instance reports {version}."
)

_DEFAULT_PAGE_SIZE = 50

# Contacts offered by one search, each with all its addresses.
_SEARCH_LIMIT = 20

# Correspondents offered after the address-book hits of one search.
_RECENT_LIMIT = 8


async def _require_support() -> None:
    db = get_db_connection()
    async with db.session() as session:
        info = await read_postimap_info(session)
    if info is None or not supports_dav(info):
        raise HTTPException(
            status_code=501,
            detail=_UNSUPPORTED_DETAIL.format(version=info.service_version if info else "unknown"),
        )


@contextlib.contextmanager
def _from_search_file() -> Iterator[None]:
    """503 for what only a search process knows, while none answers."""
    try:
        yield
    except SearchUnavailable as exc:
        raise HTTPException(status_code=503, detail="search_unavailable") from exc


async def _require_writable_book(collection_id: uuid.UUID) -> None:
    """require_writable() for the address book an existing contact is in."""
    collection = await CollectionRepository(get_db_connection()).get_by_id(collection_id)
    if collection is not None:
        require_writable(collection)


def _encode_cursor(entry: ContactEntry) -> str:
    """The list position after this contact."""
    return base64.urlsafe_b64encode(json.dumps([entry.name, str(entry.id)]).encode()).decode()


def _decode_cursor(cursor: str | None) -> tuple[str, str, str] | None:
    """The order key a page starts after."""
    if not cursor:
        return None
    try:
        name, contact_id = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
        return order_key(str(name), uuid.UUID(contact_id))
    except (ValueError, TypeError, AttributeError, binascii.Error) as exc:
        raise HTTPException(status_code=400, detail="Invalid cursor") from exc


def _photo_out(contact_id: uuid.UUID, photo: vcard.ContactPhoto | None) -> ContactPhotoOut | None:
    """An embedded photo is always this application's own streaming
    endpoint, never an inline `data:` URI -- a browser only fetches it
    for a contact actually rendered on screen, and caches it after
    that. A third-party `kind="url"` photo is passed through unchanged;
    `parse_contact()` already only reports one once its own allowlist
    check (photo-index) or nothing at all (everywhere else) permits it."""
    if photo is None:
        return None
    url = f"/api/contacts/{contact_id}/photo" if photo.kind == "embedded" else photo.url
    return ContactPhotoOut(kind=photo.kind, url=url, version=photo.version)


def _build_response(
    contact_id: uuid.UUID,
    collection_id: uuid.UUID,
    parsed: vcard.ParsedContact,
    collection: DavCollection | None,
) -> ContactResponse:
    """One contact's response from an already-parsed card -- so a caller
    that parsed a whole page off the event loop builds its rows without
    parsing anything again."""
    return ContactResponse(
        id=contact_id,
        addressbook_id=collection_id,
        addressbook_name=(collection.display_name or collection.slug) if collection else "",
        read_only=collection.read_only if collection else False,
        summary=parsed.summary,
        name=ContactNameIO(**vars(parsed.name)) if parsed.name is not None else None,
        emails=[ContactEmailIO(email=e.email, type=e.type) for e in parsed.emails],
        organization=parsed.organization,
        title=parsed.title,
        phones=[ContactPhoneIO(number=p.number, type=p.type) for p in parsed.phones],
        addresses=[
            ContactAddressIO(
                label=a.label, text=a.text, street=a.street, postal_code=a.postal_code,
                city=a.city, region=a.region, country=a.country,
            )
            for a in parsed.addresses
        ],
        birthday=parsed.birthday,
        urls=parsed.urls,
        notes=parsed.notes,
        categories=parsed.categories,
        photo=_photo_out(contact_id, parsed.photo),
    )


async def _to_response(
    obj: DavObject, *, collection: DavCollection | None = None,
) -> ContactResponse:
    """Structured detail for one contact. Never decodes an embedded
    photo's bytes -- see `_photo_out()` -- so a caller already holding
    the contact's address book can pass it in and skip re-fetching the
    same collection per row."""
    parsed = vcard.parse_contact(obj.data, decode_photo=False)
    if collection is None:
        collection_repo = CollectionRepository(get_db_connection())
        collection = await collection_repo.get_by_id(obj.collection_id)
    return _build_response(obj.id, obj.collection_id, parsed, collection)


async def _collections_for(
    rows: list[tuple[uuid.UUID, uuid.UUID, vcard.ParsedContact]],
) -> dict[uuid.UUID, DavCollection]:
    """One query for every address book a set of rows belongs to, instead
    of one per row -- almost every contact on a page shares the same
    handful of address books."""
    return await CollectionRepository(get_db_connection()).get_by_ids(
        list({collection_id for _, collection_id, _ in rows})
    )


@router.post("/list", response_model=ContactListResponse)
async def list_contacts(
    addressbook_id: Annotated[uuid.UUID | None, Body()] = None,
    q: Annotated[str | None, Body()] = None,
    group: Annotated[str | None, Body()] = None,
    limit: Annotated[int, Body(ge=1, le=200)] = _DEFAULT_PAGE_SIZE,
    cursor: Annotated[str | None, Body()] = None,
    scope: Scope = Depends(current_scope),
) -> ContactListResponse:
    """List contacts, paged -- never an unpaged fetch, an address book can
    hold thousands of rows.

    Ordered by name, accents and case set aside, then by id; the cursor names
    the last row read, so a contact added or deleted between two pages shifts
    nothing on the next one. The first page also carries `total` and `sync_token`
    (ContactListResponse).

    `group` is one of the `id`s `GET /contacts/groups` hands back.
    `group_card:<id>` resolves to that card's own members. `category:<name>`
    is in the cards alone, so those are read until the page is full."""
    await _require_support()
    after = _decode_cursor(cursor)
    repo = ContactRepository(get_db_connection())
    # Minted before anything is read: a change made while the list is
    # paged through is reported again by the changes feed, never lost.
    sync_token = mint_sync_token(
        await repo.now(), scope, await _live_address_books(scope),
    ) if cursor is None else None
    addressbook_ids = [addressbook_id] if addressbook_id is not None else None

    empty = ContactListResponse(
        contacts=[], has_more=False, next_cursor=None,
        total=0 if cursor is None else None, sync_token=sync_token,
    )
    uid_in: list[str] | None = None
    category: str | None = None
    if group is not None and group.startswith("group_card:"):
        try:
            card_id = uuid.UUID(group.removeprefix("group_card:"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid group") from exc
        card = await DavObjectRepository(get_db_connection()).get_live(
            card_id, "addressbook", scope,
        )
        if card is None:
            return empty
        uid_in = vcard.detect_group_members(card.data)
        if not uid_in:
            return empty
        # A group card's members are its own address book's contacts; keep
        # that scope even when no addressbook_id was given, so a uid that
        # happens to collide in another account's book is never pulled in.
        if addressbook_ids is None:
            addressbook_ids = [card.collection_id]
    elif group is not None and group.startswith("category:"):
        category = group.removeprefix("category:")

    entries = await repo.entries(scope, addressbook_ids=addressbook_ids, uid_in=uid_in)
    if q:
        needle = q.casefold()
        entries = [entry for entry in entries if entry.matches(needle)]
    total = len(entries) if cursor is None and category is None else None
    if after is not None:
        entries = entries[bisect.bisect_right(entries, after, key=lambda e: e.order):]

    parsed_rows: list[tuple[uuid.UUID, uuid.UUID, vcard.ParsedContact]] = []
    read = 0
    while len(parsed_rows) < limit and read < len(entries):
        batch = entries[read:read + limit - len(parsed_rows)]
        read += len(batch)
        page = await _parse_page(
            [(row.id, row.collection_id, row.data) for row in await repo.rows(batch)]
        )
        if category is not None:
            page = [entry for entry in page if category in entry[2].categories]
        parsed_rows.extend(page)
    has_more = read < len(entries)
    collections = await _collections_for(parsed_rows)
    contacts = [
        _build_response(contact_id, collection_id, parsed, collections.get(collection_id))
        for contact_id, collection_id, parsed in parsed_rows
    ]
    return ContactListResponse(
        contacts=contacts, has_more=has_more,
        next_cursor=_encode_cursor(entries[read - 1]) if has_more else None,
        total=total, sync_token=sync_token,
    )


async def _live_address_books(scope: Scope) -> list[uuid.UUID]:
    """The caller's address books that are not deleted, which a contacts
    sync token is minted over."""
    pairs = await CollectionRepository(get_db_connection()).list_by_kind("addressbook", scope)
    return [collection.id for collection, _ in pairs]


@router.get("/changes", response_model=ContactChangesResponse)
async def get_contact_changes(
    since: str = Query(min_length=1), scope: Scope = Depends(current_scope),
) -> ContactChangesResponse:
    """Every contact of the caller's written since the moment `since`
    stands for (the first list page's `sync_token`, or the previous
    answer's): the ones still contacts in `changed`, the ones deleted --
    or turned into a group card, which the list never shows -- in
    `removed`. 410 tells the client to read the whole list again: the
    token is older than `dav.changes_max_age_days`, the caller's DAV
    accounts or live address books changed since, or more than one
    answer's worth changed."""
    await _require_support()
    repo = ContactRepository(get_db_connection())
    now = await repo.now()
    books = await _live_address_books(scope)
    moment = read_sync_token(since, scope, now, books)
    rows = await repo.changed_since(moment - CHANGES_OVERLAP, scope, limit=MAX_CHANGES)
    if rows is None:
        raise HTTPException(
            status_code=410, detail="Too much changed since this sync; read the list again",
        )
    parsed_rows = await _parse_page(
        [(row.id, row.collection_id, row.data) for row in rows if row.data is not None]
    )
    still_contacts = {contact_id for contact_id, _, _ in parsed_rows}
    collections = await _collections_for(parsed_rows)
    return ContactChangesResponse(
        changed=[
            _build_response(contact_id, collection_id, parsed, collections.get(collection_id))
            for contact_id, collection_id, parsed in parsed_rows
        ],
        removed=[row.id for row in rows if row.id not in still_contacts],
        sync_token=mint_sync_token(now, scope, books),
    )


@router.get("/recent", response_model=RecentContactsResponse)
async def list_recent_contacts(
    limit: int = Query(default=12, ge=1, le=50), scope: Scope = Depends(current_scope),
) -> RecentContactsResponse:
    """The contacts the caller's mail accounts last exchanged mail with,
    newest first -- by any of a contact's addresses, never one of the
    caller's own."""
    await _require_support()
    with _from_search_file():
        rows = await ContactRepository(get_db_connection()).recent(scope, limit=limit)
    parsed_rows = await _parse_page(
        [(row.contact.id, row.contact.collection_id, row.contact.data) for row in rows]
    )
    parsed_by_id = {contact_id: parsed for contact_id, _, parsed in parsed_rows}
    collections = await _collections_for(parsed_rows)
    return RecentContactsResponse(
        contacts=[
            RecentContactOut(
                **_build_response(
                    row.contact.id, row.contact.collection_id, parsed_by_id[row.contact.id],
                    collections.get(row.contact.collection_id),
                ).model_dump(),
                last_exchanged_at=row.last_exchanged_at,
            )
            for row in rows
            if row.contact.id in parsed_by_id
        ]
    )


@router.post("/search", response_model=list[ContactSearchHitOut])
async def search_contacts(
    q: Annotated[str, Body(min_length=1)], scope: Scope = Depends(current_scope),
    recent: Annotated[bool, Body()] = False,
) -> list[ContactSearchHitOut]:
    """One row per email address -- a contact with three addresses is
    three choices in the compose autocomplete. With `recent`, the
    address-book hits are followed by people the caller's mail accounts
    have exchanged mail with who are not among them (source "recent",
    no contact_id); a client asks for those explicitly, since an older
    one requires every hit to name a contact."""
    await _require_support()
    db = get_db_connection()
    results = [
        ContactSearchHitOut(
            contact_id=entry.id, name=entry.name, email=email, source="contact",
        )
        for entry in (await ContactRepository(db).search(q, scope))[:_SEARCH_LIMIT]
        for email in entry.emails
    ]
    if recent:
        suggestions = await suggest_correspondents(
            db, scope, q, exclude=[hit.email for hit in results], limit=_RECENT_LIMIT,
        )
        results.extend(
            ContactSearchHitOut(
                contact_id=None, name=s.name or "", email=s.address, source="recent",
                last_exchanged_at=s.last_at,
            )
            for s in suggestions
        )
    return results


@router.post("/resolve", response_model=ContactResponse | None)
async def resolve_contact_by_email(
    email: Annotated[str, Body(embed=True, min_length=1)],
    scope: Scope = Depends(current_scope),
) -> ContactResponse | None:
    """The one contact carrying this address, or none -- what a sender's
    avatar/name lookup resolves against. `None` (204-less null body) is
    the ordinary "no match" outcome, not an error."""
    await _require_support()
    repo = DavObjectRepository(get_db_connection())
    obj = await repo.find_by_email(email, scope)
    if obj is None:
        return None
    return await _to_response(obj)


# A thread that outlives its own timeout keeps occupying whatever pool it
# was submitted to until it eventually finishes on its own -- see
# api/calendar_events.py's identical `_EXPANSION_EXECUTOR`, the pattern
# this copies. A dedicated, bounded pool contains that to reading cards
# alone, rather than letting one pathological or oversized address book
# eventually starve every unrelated asyncio.to_thread() call sharing the
# loop's own default executor.
_CARD_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="contacts-cards",
)

@router.get("/groups", response_model=ContactGroupsResponse)
async def get_contact_groups(
    addressbook_id: uuid.UUID | None = Query(default=None),
    scope: Scope = Depends(current_scope),
) -> ContactGroupsResponse:
    """Every group an address book's own contacts are actually in, for
    the groups filter beside the address-book filter -- an address book
    groups people two ways and a real one uses both, so both are offered
    rather than one being treated as the only kind that exists. `id` on
    each entry is what `list_contacts`'s own `group` param takes back.

    Scoped to `addressbook_id` when given; every address book of the
    caller's otherwise. Read from the search file, which no card has to be
    opened for; `partial` says that it does not hold every contact yet."""
    await _require_support()
    books = await _live_address_books(scope)
    if addressbook_id is not None:
        books = [book for book in books if book == addressbook_id]
    with _from_search_file():
        found = await contact_groups(get_db_connection(), scope, books)
    groups = [
        ContactGroupOut(id=f"category:{name}", name=name, kind="category", count=count)
        for name, count in sorted(found.categories.items())
    ] + [
        ContactGroupOut(
            id=f"group_card:{card.id}", name=card.name or "Group", kind="group_card",
            count=card.members,
        )
        for card in found.cards
    ]
    return ContactGroupsResponse(groups=groups, partial=found.catching_up)


def _parse_page_sync(
    rows: list[tuple[uuid.UUID, uuid.UUID, str]],
) -> list[tuple[uuid.UUID, uuid.UUID, vcard.ParsedContact]]:
    """Drop the page's group cards and parse the rest. Both questions
    are proportional to a card's own text, and a page of an address book
    carrying embedded photos is megabytes of it -- enough to stall every
    other request in the process for seconds if it ran on the loop."""
    parsed: list[tuple[uuid.UUID, uuid.UUID, vcard.ParsedContact]] = []
    for contact_id, collection_id, data in rows:
        # A Nextcloud address-book group is stored as an ordinary vCard --
        # PostIMAP has no concept of one -- so it must never reach the list
        # looking like a person with no address.
        if vcard.is_group(data):
            continue
        parsed.append((contact_id, collection_id, vcard.parse_contact(data, decode_photo=False)))
    return parsed


async def _parse_page(
    rows: list[tuple[uuid.UUID, uuid.UUID, str]],
) -> list[tuple[uuid.UUID, uuid.UUID, vcard.ParsedContact]]:
    """No budget: a page is bounded by its own
    limit, and cutting one short would hand back fewer rows than were
    asked for -- exactly what the paging loop above exists to avoid."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_CARD_EXECUTOR, _parse_page_sync, rows)


@router.get("/photo-index", response_model=ContactPhotoIndexResponse)
async def get_photo_index(
    account_id: uuid.UUID | None = Query(default=None),
    scope: Scope = Depends(current_scope),
) -> ContactPhotoIndexResponse:
    """
    The whole address book's sender-avatar photos, by lower-cased email
    -- one request for a mail or search list to cache (a long staleTime,
    read synchronously as rows render) and never repeat per row or per
    sender scrolled into view; a virtualized list over many thousand
    messages cannot afford a network call tied to a row entering the
    viewport.

    No photo bytes travel here regardless of how large or how numerous
    the address book's own photos are: an embedded photo's `photo_url`
    is this application's own `GET /contacts/:id/photo`, which a caller
    only ever fetches for a contact actually rendered on screen, and the
    browser caches after that. A `kind="url"` photo is included only
    once `account_id` is given and `is_sender_image_allowed` says that
    address is on its allowlist -- the identical rule and the identical
    check a message's own remote images are gated by; omitted otherwise,
    the same as a contact with no photo at all.

    Read from the search file, which knows where each contact's photo is
    without any card being opened. `partial` says that it does not hold every
    contact yet, because a caller cannot otherwise tell an address book with
    no photos from one whose photos are not known yet.
    """
    await _require_support()
    if account_id is not None:
        scope.require_account(account_id)
    db = get_db_connection()
    books = await _live_address_books(scope)
    with _from_search_file():
        photos, catching_up = await contact_photos(db, scope, books)
    by_email: dict[str, ContactPhotoIndexEntry] = {}
    for photo in photos:
        embedded = photo.kind == "embedded"
        entry = ContactPhotoIndexEntry(
            contact_id=photo.contact_id, version=photo.version if embedded else None,
            photo_url=f"/api/contacts/{photo.contact_id}/photo" if embedded else photo.url or "",
        )
        for email in photo.emails:
            if embedded or (
                account_id is not None and await is_sender_image_allowed(account_id, email)
            ):
                by_email[email.strip().lower()] = entry
    return ContactPhotoIndexResponse(by_email=by_email, partial=catching_up)


def _matches(if_none_match: str | None, etag: str) -> bool:
    """Whether an If-None-Match header names this entity tag."""
    if if_none_match is None:
        return False
    tags = [tag.strip().removeprefix("W/") for tag in if_none_match.split(",")]
    return "*" in tags or etag in tags


@router.get("/{contact_id}/photo")
async def get_contact_photo(
    contact_id: uuid.UUID, scope: Scope = Depends(current_scope),
    if_none_match: str | None = Header(default=None),
) -> Response:
    """Stream an embedded contact photo's decoded bytes -- what the
    photo index's `photo_url` points to for a `kind="embedded"` entry,
    and what every other contact response's own `photo.url` now points
    to as well. The one place a photo is actually decoded, for one
    contact at a time, on request -- a `kind="url"` photo has no bytes
    to stream here (a stored value that will not decode looks the same
    to a caller: a card with no usable photo, not a fault in this
    request, since a server can truncate a long PHOTO value on write
    and the card then keeps an unusable one indefinitely)."""
    await _require_support()
    repo = DavObjectRepository(get_db_connection())
    obj = await repo.get_live(contact_id, "addressbook", scope)
    if obj is None:
        raise HTTPException(status_code=404, detail="Contact not found")
    photo = vcard.detect_photo(obj.data)
    if photo is None or photo.kind != "embedded":
        raise HTTPException(status_code=404, detail="Contact has no embedded photo")
    # The photo's version: the same value the contact's `photo.version` carries.
    headers = {"Cache-Control": "private, max-age=86400", "ETag": f'"{photo.version}"'}
    if _matches(if_none_match, headers["ETag"]):
        return Response(status_code=304, headers=headers)
    decoded = vcard.extract_photo_bytes(obj.data)
    if decoded is None:
        raise HTTPException(status_code=404, detail="Contact has no embedded photo")
    mime, raw = decoded
    return Response(content=raw, media_type=mime, headers=headers)


@router.get("/{contact_id}", response_model=ContactResponse)
async def get_contact(
    contact_id: uuid.UUID, scope: Scope = Depends(current_scope),
) -> ContactResponse:
    """Structured detail, parsed server-side from the vCard body."""
    await _require_support()
    repo = DavObjectRepository(get_db_connection())
    obj = await repo.get_live(contact_id, "addressbook", scope)
    if obj is None:
        raise HTTPException(status_code=404, detail="Contact not found")
    return await _to_response(obj)


def _address_in(sent: dict[str, str | None]) -> vcard.ContactAddress:
    """A written address with only the parts the client sent set, so one
    sent as text alone stays the free-text form (ContactAddressIn)."""
    return vcard.ContactAddress(
        label=sent.get("label"), text=sent.get("text") or "", street=sent.get("street"),
        postal_code=sent.get("postal_code"), city=sent.get("city"), region=sent.get("region"),
        country=sent.get("country"),
    )


@router.post("", response_model=ContactResponse, status_code=201)
async def create_contact(
    request: ContactCreateRequest, scope: Scope = Depends(current_scope),
) -> ContactResponse:
    """Create a contact in an address book."""
    await _require_support()
    db = get_db_connection()
    collection_repo = CollectionRepository(db)
    collection = await collection_repo.get_owned(request.addressbook_id, scope)
    if collection is None or collection.deleted_at is not None or collection.kind != "addressbook":
        raise HTTPException(status_code=404, detail="Address book not found")
    scope.require_addressbook_write(request.addressbook_id)
    require_writable(collection)

    try:
        data = vcard.build_contact(
            summary=request.summary,
            name=vcard.ContactName(**request.name.model_dump()) if request.name else None,
            emails=[vcard.ContactEmail(email=e.email, type=e.type) for e in request.emails],
            organization=request.organization,
            title=request.title,
            phones=[vcard.ContactPhone(number=p.number, type=p.type) for p in request.phones],
            addresses=[_address_in(a.model_dump(exclude_unset=True)) for a in request.addresses],
            birthday=request.birthday,
            urls=request.urls,
            notes=request.notes,
            categories=request.categories,
            photo_data_url=request.photo_data_url,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    async with db.session() as session:
        obj = await create_object(
            session, dav_account_id=collection.account_id,
            collection_id=request.addressbook_id, data=data,
        )
    return await _to_response(obj)


@router.patch("/{contact_id}", response_model=ContactResponse)
async def update_contact(
    contact_id: uuid.UUID, request: ContactUpdateRequest, scope: Scope = Depends(current_scope),
) -> ContactResponse:
    """Edit a contact -- every field given is a full replacement of that
    property (e.g. the whole email list), matching what the UI sends."""
    await _require_support()
    db = get_db_connection()
    repo = DavObjectRepository(db)
    obj = await repo.get_live(contact_id, "addressbook", scope)
    if obj is None:
        raise HTTPException(status_code=404, detail="Contact not found")
    scope.require_addressbook_write(obj.collection_id)
    await _require_writable_book(obj.collection_id)

    values = request.model_dump(exclude_unset=True)
    emails = None
    if "emails" in values:
        emails = [
            vcard.ContactEmail(email=e["email"], type=e.get("type")) for e in values["emails"]
        ]
    phones = None
    if "phones" in values:
        phones = [
            vcard.ContactPhone(number=p["number"], type=p.get("type")) for p in values["phones"]
        ]
    addresses = None
    if "addresses" in values:
        addresses = [_address_in(a) for a in values["addresses"]]
    name = vcard.ContactName(**values["name"]) if values.get("name") is not None else None
    try:
        updated_data = vcard.apply_contact_fields(
            obj.data,
            summary=values.get("summary"),
            name=name,
            emails=emails,
            organization=values.get("organization"),
            title=values.get("title"),
            phones=phones,
            addresses=addresses,
            birthday=values.get("birthday"),
            urls=values.get("urls"),
            notes=values.get("notes"),
            categories=values.get("categories"),
            photo_data_url=values.get("photo_data_url"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    async with db.session() as session:
        await replace_object_data(session, contact_id, updated_data)
    refreshed = await repo.get_by_id(contact_id)
    assert refreshed is not None
    return await _to_response(refreshed)


@router.delete("/{contact_id}", status_code=204)
async def delete_contact(contact_id: uuid.UUID, scope: Scope = Depends(current_scope)) -> None:
    """Delete a contact."""
    await _require_support()
    db = get_db_connection()
    repo = DavObjectRepository(db)
    obj = await repo.get_live(contact_id, "addressbook", scope)
    if obj is None:
        raise HTTPException(status_code=404, detail="Contact not found")
    scope.require_addressbook_write(obj.collection_id)
    await _require_writable_book(obj.collection_id)
    async with db.session() as session:
        await delete_object(session, contact_id)
    from mail_verdict.assistant.store import mark_chips_missing

    await mark_chips_missing(db, scope.user_id, "contact", contact_id)
