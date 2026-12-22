"""
Contact API endpoints -- dav_objects of kind='addressbook'.

GET    /api/contacts              -- list, paged, optional address-book filter and search
GET    /api/contacts/changes      -- what changed and what was removed since a sync token
GET    /api/contacts/recent       -- the contacts mail was last exchanged with
GET    /api/contacts/search       -- one row per email address, for compose autocomplete;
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
import concurrent.futures
import hashlib
import json
import logging
import time
import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response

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
from mail_verdict.auth.scope import Scope
from mail_verdict.calendar import vcard
from mail_verdict.calendar.contact_repository import ContactRepository
from mail_verdict.calendar.repository import CollectionRepository, DavObjectRepository
from mail_verdict.config import get_config
from mail_verdict.correspondents.index import suggest as suggest_correspondents
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import DavCollection, DavObject
from mail_verdict.postimap.actions import create_object, delete_object, replace_object_data
from mail_verdict.postimap.contract import read_postimap_info, supports_dav

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/contacts", tags=["contacts"])

_UNSUPPORTED_DETAIL = (
    "Calendars and contacts require PostIMAP service_version >= 1.6.0; "
    "the running instance reports {version}."
)

_DEFAULT_PAGE_SIZE = 50

# A write's updated_at is its transaction's start, so a row committed just
# after a token was minted can carry an earlier stamp; the changes feed
# reads this far before the token to catch it.
_CHANGES_OVERLAP = timedelta(minutes=5)

# More changed rows than this in one answer and the client reads the whole
# list again instead.
_MAX_CHANGES = 1000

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


async def _require_writable_book(collection_id: uuid.UUID) -> None:
    """require_writable() for the address book an existing contact is in."""
    collection = await CollectionRepository(get_db_connection()).get_by_id(collection_id)
    if collection is not None:
        require_writable(collection)


def _encode_cursor(key: tuple[str, uuid.UUID]) -> str:
    """The list position after the row with this (summary, id) key."""
    return base64.urlsafe_b64encode(json.dumps([key[0], str(key[1])]).encode()).decode()


def _decode_cursor(cursor: str | None) -> tuple[str, uuid.UUID] | int | None:
    """A cursor's key, or the row offset an older cursor carried."""
    if not cursor:
        return None
    try:
        decoded = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
        if isinstance(decoded, int) and decoded >= 0:
            return decoded
        summary, contact_id = decoded
        return str(summary), uuid.UUID(contact_id)
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error) as exc:
        raise HTTPException(status_code=400, detail="Invalid cursor") from exc


def _accounts_digest(scope: Scope) -> str:
    """Which DAV accounts a sync token was minted over."""
    ids = ",".join(sorted(str(dav_id) for dav_id in scope.dav_account_ids))
    return hashlib.sha256(ids.encode()).hexdigest()[:16]


def _sync_token(moment: datetime, scope: Scope) -> str:
    """A token for `GET /contacts/changes`: everything written after `moment`."""
    body = {"at": moment.isoformat(), "accounts": _accounts_digest(scope)}
    return base64.urlsafe_b64encode(json.dumps(body).encode()).decode()


def _read_sync_token(token: str, scope: Scope, now: datetime) -> datetime:
    """The moment a sync token stands for. 400 for one this server never
    minted; 410 for one it can no longer answer -- older than the
    tombstones it relies on, or minted over other DAV accounts than the
    caller holds now (an account added, removed or handed over leaves no
    trace in the rows)."""
    try:
        body = json.loads(base64.urlsafe_b64decode(token.encode()).decode())
        moment = datetime.fromisoformat(body["at"])
        accounts = str(body["accounts"])
    except (ValueError, TypeError, KeyError, UnicodeDecodeError, binascii.Error) as exc:
        raise HTTPException(status_code=400, detail="Invalid sync token") from exc
    if moment.tzinfo is None:
        raise HTTPException(status_code=400, detail="Invalid sync token")
    if accounts != _accounts_digest(scope):
        raise HTTPException(
            status_code=410, detail="Your accounts changed since this sync; read the list again",
        )
    if now - moment > timedelta(days=get_config().contacts.changes_max_age_days):
        raise HTTPException(status_code=410, detail="This sync is too old; read the list again")
    return moment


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


@router.get("", response_model=ContactListResponse)
async def list_contacts(
    addressbook_id: uuid.UUID | None = None,
    q: str | None = None,
    group: str | None = None,
    limit: int = Query(default=_DEFAULT_PAGE_SIZE, ge=1, le=200),
    cursor: str | None = None,
    scope: Scope = Depends(current_scope),
) -> ContactListResponse:
    """List contacts, paged -- never an unpaged fetch, an address book can
    hold thousands of rows.

    Ordered by summary, then id; the cursor names the last row read, so a
    contact added or deleted between two pages shifts nothing on the next
    one. The first page also carries `total` and `sync_token`
    (ContactListResponse).

    `group` is one of the `id`s `GET /contacts/groups` hands back.
    `group_card:<id>` resolves to that card's own member uids and narrows
    in SQL, the same way `addressbook_id` already does. `category:<name>`
    cannot: CATEGORIES is not a column PostIMAP parses, so it is checked
    per card during the same drop-and-refill pass that already removes
    group cards from the page below -- a card failing either check is
    dropped, and the loop reads on rather than handing back a short page.

    Group cards are dropped after the database has already applied the
    limit, so a page can come back short of what was asked for; it is
    refilled by reading on from where the last batch ended rather than
    by returning fewer rows than requested."""
    await _require_support()
    position = _decode_cursor(cursor)
    repo = ContactRepository(get_db_connection())
    # Minted before anything is read: a change made while the list is
    # paged through is reported again by the changes feed, never lost.
    sync_token = _sync_token(await repo.now(), scope) if cursor is None else None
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
        card = await DavObjectRepository(get_db_connection()).get_by_id(card_id)
        if card is None or card.deleted_at is not None or not scope.owns_dav_account(
            card.account_id
        ):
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

    after = position if isinstance(position, tuple) else None
    offset = position if isinstance(position, int) else 0
    parsed_rows: list[tuple[uuid.UUID, uuid.UUID, vcard.ParsedContact]] = []
    has_more = False
    while len(parsed_rows) < limit:
        rows, has_more = await repo.page(
            addressbook_ids, q, scope, limit=limit - len(parsed_rows), after=after,
            offset=offset, uid_in=uid_in,
        )
        if not rows:
            break
        after, offset = (rows[-1].summary, rows[-1].id), 0
        page = await _parse_page([(row.id, row.collection_id, row.data) for row in rows])
        if category is not None:
            page = [entry for entry in page if category in entry[2].categories]
        parsed_rows.extend(page)
        if not has_more:
            break
    collections = await _collections_for(parsed_rows)
    contacts = [
        _build_response(contact_id, collection_id, parsed, collections.get(collection_id))
        for contact_id, collection_id, parsed in parsed_rows
    ]
    total = None
    if cursor is None and category is None:
        total = await repo.count(addressbook_ids, q, scope, uid_in=uid_in)
    return ContactListResponse(
        contacts=contacts, has_more=has_more,
        next_cursor=_encode_cursor(after) if has_more and after is not None else None,
        total=total, sync_token=sync_token,
    )


@router.get("/changes", response_model=ContactChangesResponse)
async def get_contact_changes(
    since: str = Query(min_length=1), scope: Scope = Depends(current_scope),
) -> ContactChangesResponse:
    """Every contact of the caller's written since the moment `since`
    stands for (the first list page's `sync_token`, or the previous
    answer's): the ones still contacts in `changed`, the ones deleted --
    or turned into a group card, which the list never shows -- in
    `removed`. 410 tells the client to read the whole list again: the
    token is older than `contacts.changes_max_age_days`, the caller's DAV
    accounts changed since, or more than one answer's worth changed."""
    await _require_support()
    repo = ContactRepository(get_db_connection())
    now = await repo.now()
    moment = _read_sync_token(since, scope, now)
    rows = await repo.changed_since(moment - _CHANGES_OVERLAP, scope, limit=_MAX_CHANGES)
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
        sync_token=_sync_token(now, scope),
    )


@router.get("/recent", response_model=RecentContactsResponse)
async def list_recent_contacts(
    limit: int = Query(default=12, ge=1, le=50), scope: Scope = Depends(current_scope),
) -> RecentContactsResponse:
    """The contacts the caller's mail accounts last exchanged mail with,
    newest first -- by any of a contact's addresses, never one of the
    caller's own."""
    await _require_support()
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


@router.get("/search", response_model=list[ContactSearchHitOut])
async def search_contacts(
    q: str = Query(min_length=1), scope: Scope = Depends(current_scope), recent: bool = False,
) -> list[ContactSearchHitOut]:
    """One row per email address -- a contact with three addresses is
    three choices in the compose autocomplete. With `recent`, the
    address-book hits are followed by people the caller's mail accounts
    have exchanged mail with who are not among them (source "recent",
    no contact_id); a client asks for those explicitly, since an older
    one requires every hit to name a contact."""
    await _require_support()
    db = get_db_connection()
    repo = DavObjectRepository(db)
    hits = await repo.search_email_hits(q, scope, limit=20)
    results: list[ContactSearchHitOut] = []
    for obj in hits:
        parsed = vcard.parse_contact(obj.data, decode_photo=False)
        for email in parsed.emails:
            results.append(
                ContactSearchHitOut(
                    contact_id=obj.id, name=parsed.summary, email=email.email, source="contact",
                )
            )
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


@router.get("/resolve", response_model=ContactResponse | None)
async def resolve_contact_by_email(
    email: str = Query(min_length=1), scope: Scope = Depends(current_scope),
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

# The photo scan stops itself at this point and reports what it has. The
# outer wait below is a backstop for a thread that never reaches its own
# deadline check at all, and only that path can produce nothing.
_PHOTO_SCAN_BUDGET_SECONDS = 8.0
_PHOTO_SCAN_TIMEOUT_SECONDS = 10.0
_DEADLINE_CHECK_EVERY = 32

# A url-kind photo's own candidate emails, deferred out of the thread pool
# since resolving them needs an awaited, per-account allowlist check that
# has to run back on the event loop.
_UrlPhotoCandidate = tuple[uuid.UUID, str, list[str]]


def _scan_photos_sync(
    rows: list[tuple[uuid.UUID, str, list[str] | None]], deadline: float,
) -> tuple[dict[str, ContactPhotoIndexEntry], list[_UrlPhotoCandidate], bool]:
    """Whether each card carries a photo and which addresses it is
    reachable at -- never a full parse. A card is mostly its embedded
    photo, and a general parser's cost is proportional to what it is
    handed, so asking `detect_photo`/`is_group` the two questions this
    scan actually has is an order of magnitude cheaper over an address
    book of any size. The addresses come from the column PostIMAP
    already parses EMAIL into, so they usually cost nothing at all.

    Returns what it read plus whether it stopped early."""
    embedded: dict[str, ContactPhotoIndexEntry] = {}
    url_candidates: list[_UrlPhotoCandidate] = []
    for index, (contact_id, data, column_emails) in enumerate(rows):
        if index % _DEADLINE_CHECK_EVERY == 0 and time.monotonic() >= deadline:
            return embedded, url_candidates, True
        try:
            photo = vcard.detect_photo(data)
            if photo is None or vcard.is_group(data):
                continue
            # The column is empty for a card this application has just
            # created and PostIMAP has not parsed back yet; reading the
            # addresses off that card costs the same walk again, and
            # only for those.
            emails = column_emails or vcard.detect_emails(data)
            if not emails:
                continue
        except Exception:
            # A single malformed vCard must never take the whole index
            # down with it -- catch broadly, the same reasoning
            # calendar_events.py's own _expand_all_sync applies to a
            # parse failure there.
            logger.warning("Skipping contact %s in photo index", contact_id, exc_info=True)
            continue
        if photo.kind == "embedded":
            entry = ContactPhotoIndexEntry(
                contact_id=contact_id, photo_url=f"/api/contacts/{contact_id}/photo",
                version=photo.version,
            )
            for email in emails:
                embedded[email.strip().lower()] = entry
        else:
            url_candidates.append((contact_id, photo.url, list(emails)))
    return embedded, url_candidates, False


async def _scan_photos(
    rows: list[tuple[uuid.UUID, str, list[str] | None]],
) -> tuple[dict[str, ContactPhotoIndexEntry], list[_UrlPhotoCandidate], bool]:
    loop = asyncio.get_running_loop()
    deadline = time.monotonic() + _PHOTO_SCAN_BUDGET_SECONDS
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(_CARD_EXECUTOR, _scan_photos_sync, rows, deadline),
            timeout=_PHOTO_SCAN_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        logger.warning(
            "Photo index scan exceeded %.0fs for %d contacts; returning none of them",
            _PHOTO_SCAN_TIMEOUT_SECONDS, len(rows),
        )
        return {}, [], True


def _scan_groups_sync(
    rows: list[tuple[uuid.UUID, uuid.UUID, str, str]], deadline: float,
) -> tuple[dict[str, int], list[tuple[uuid.UUID, str, int]], bool]:
    """Every CATEGORIES value and every group card found across `rows`,
    with a category's contact count and a group card's own member count
    -- the same "no general parse, proportional to the card's own text"
    shape `_scan_photos_sync` above uses, for the same reason: neither
    question is a column PostIMAP parses, and this reads a whole address
    book at once.

    Returns (category name -> contact count, [(card id, display name,
    member count)] for each group card), plus whether the scan stopped
    before finishing."""
    categories: dict[str, int] = {}
    group_cards: list[tuple[uuid.UUID, str, int]] = []
    for index, (card_id, _collection_id, summary, data) in enumerate(rows):
        if index % _DEADLINE_CHECK_EVERY == 0 and time.monotonic() >= deadline:
            return categories, group_cards, True
        try:
            if vcard.is_group(data):
                members = vcard.detect_group_members(data)
                group_cards.append((card_id, summary or "Group", len(members)))
                continue
            for category in vcard.detect_categories(data):
                categories[category] = categories.get(category, 0) + 1
        except Exception:
            # Same reasoning as the photo scan: one malformed card must
            # never take the whole index down with it.
            logger.warning("Skipping contact %s in groups index", card_id, exc_info=True)
            continue
    return categories, group_cards, False


async def _scan_groups(
    rows: list[tuple[uuid.UUID, uuid.UUID, str, str]],
) -> tuple[dict[str, int], list[tuple[uuid.UUID, str, int]], bool]:
    loop = asyncio.get_running_loop()
    deadline = time.monotonic() + _PHOTO_SCAN_BUDGET_SECONDS
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(_CARD_EXECUTOR, _scan_groups_sync, rows, deadline),
            timeout=_PHOTO_SCAN_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        logger.warning(
            "Groups scan exceeded %.0fs for %d contacts; returning none of them",
            _PHOTO_SCAN_TIMEOUT_SECONDS, len(rows),
        )
        return {}, [], True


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

    Scoped to `addressbook_id` when given; the whole mirror otherwise,
    the same default `GET /contacts/photo-index` already uses. `partial`
    carries the same meaning as that endpoint's: the scan ran out of
    budget, so an address book with more groups than shown may still
    have them."""
    await _require_support()
    repo = DavObjectRepository(get_db_connection())
    addressbook_ids = [addressbook_id] if addressbook_id is not None else None
    rows = await repo.list_group_scan_rows(addressbook_ids, scope)
    categories, group_cards, partial = await _scan_groups(rows)
    groups = [
        ContactGroupOut(id=f"category:{name}", name=name, kind="category", count=count)
        for name, count in sorted(categories.items())
    ] + [
        ContactGroupOut(id=f"group_card:{card_id}", name=name, kind="group_card", count=count)
        for card_id, name, count in sorted(group_cards, key=lambda g: g[1])
    ]
    return ContactGroupsResponse(groups=groups, partial=partial)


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
    """No budget, unlike the photo scan: a page is bounded by its own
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

    The address book is read whole -- there is no cheaper affordance
    upstream to page it with -- but scanning it for photos runs off the
    event loop with a bounded budget (`_scan_photos`), so a large one
    slows this request rather than every request the server is
    currently handling. A scan that runs out of budget returns the part
    of the book it did read and says so in `partial`, because a caller
    cannot otherwise tell an address book with no photos from one whose
    photos were never looked at.
    """
    await _require_support()
    if account_id is not None:
        scope.require_account(account_id)
    repo = DavObjectRepository(get_db_connection())
    rows = await repo.list_photo_scan_rows(scope)
    by_email, url_candidates, partial = await _scan_photos(rows)
    if account_id is not None:
        for contact_id, url, emails in url_candidates:
            entry = ContactPhotoIndexEntry(contact_id=contact_id, photo_url=url)
            for email in emails:
                if await is_sender_image_allowed(account_id, email):
                    by_email[email.strip().lower()] = entry
    return ContactPhotoIndexResponse(by_email=by_email, partial=partial)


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
    obj = await repo.get_by_id(contact_id)
    if obj is None or obj.deleted_at is not None or obj.kind != "addressbook":
        raise HTTPException(status_code=404, detail="Contact not found")
    scope.require_dav_account(obj.account_id)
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
    obj = await repo.get_by_id(contact_id)
    if obj is None or obj.deleted_at is not None or obj.kind != "addressbook":
        raise HTTPException(status_code=404, detail="Contact not found")
    scope.require_dav_account(obj.account_id)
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
    collection = await collection_repo.get_by_id(request.addressbook_id)
    if collection is None or collection.kind != "addressbook":
        raise HTTPException(status_code=404, detail="Address book not found")
    scope.require_dav_account(collection.account_id)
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
    obj = await repo.get_by_id(contact_id)
    if obj is None or obj.deleted_at is not None or obj.kind != "addressbook":
        raise HTTPException(status_code=404, detail="Contact not found")
    scope.require_dav_account(obj.account_id)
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
    obj = await repo.get_by_id(contact_id)
    if obj is None or obj.deleted_at is not None or obj.kind != "addressbook":
        raise HTTPException(status_code=404, detail="Contact not found")
    scope.require_dav_account(obj.account_id)
    scope.require_addressbook_write(obj.collection_id)
    await _require_writable_book(obj.collection_id)
    async with db.session() as session:
        await delete_object(session, contact_id)
    from mail_verdict.assistant.store import mark_chips_missing

    await mark_chips_missing(db, scope.user_id, "contact", contact_id)
