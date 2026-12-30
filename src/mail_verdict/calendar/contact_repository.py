"""
Reads on contacts (dav_objects of kind 'addressbook') for the contact list:
the page by a stable key, its total, what changed since a moment, and the
contacts last mailed with. SELECT-only on PostIMAP's tables; writes go
through postimap/actions.py.

Names and addresses are sealed, so the database can neither sort nor search
them. `ContactRepository.entries` is the caller's whole list in order, read
off the envelopes, and everything else here filters, counts and pages over it;
only the cards of the page shown are opened. An entry is kept for the write it
was read from and dropped when somebody is locked, so a list costs opening
what changed since the last one.

The list is ordered by name the way a person reads it (accents and case set
aside), then by id. A page starts after the last key the previous one read,
so a contact added or removed meanwhile moves nothing else.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import unicodedata
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import ARRAY, ColumnElement, Uuid, and_, any_, bindparam, exists, func, select

from mail_verdict.calendar import vcard
from mail_verdict.calendar.expansion_cache import LruCache
from mail_verdict.database.models import DavCollection, DavObject
from mail_verdict.seal.keys import when_locked
from mail_verdict.seal.types import BlindProbe, open_stored, stored
from mail_verdict.search.contacts import contacts_of, recent_contacts
from mail_verdict.search.text import fold, place_of

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mail_verdict.auth.scope import Scope
    from mail_verdict.database.connection import DatabaseConnection

# Entries kept in this process: a name and a few addresses each.
_MAX_ENTRIES = 65536


@dataclass(frozen=True, slots=True)
class ContactEntry:
    """What the list knows of a contact without opening its card."""

    id: uuid.UUID
    collection_id: uuid.UUID
    name: str
    emails: tuple[str, ...]
    is_group: bool
    order: tuple[str, str, str]

    def matches(self, needle: str) -> bool:
        """Whether what was typed is in the name or an address, in any spelling."""
        return any(
            place_of(needle, fold(unicodedata.normalize("NFC", text))) is not None
            for text in (self.name, *self.emails)
        )


@dataclass(frozen=True)
class ContactRow:
    """A contact with its card."""

    id: uuid.UUID
    collection_id: uuid.UUID
    name: str
    emails: tuple[str, ...]
    data: str


@dataclass(frozen=True)
class ChangedRow:
    """A contact row written since a moment: `data` is None when it is gone."""

    id: uuid.UUID
    collection_id: uuid.UUID
    data: str | None


@dataclass(frozen=True)
class RecentRow:
    """A contact and when mail was last exchanged with one of its addresses."""

    contact: ContactRow
    last_exchanged_at: datetime


def in_live_collection() -> ColumnElement[bool]:
    """A dav_objects row's calendar or address book is not deleted. PostIMAP
    tombstones a deleted collection's own row and leaves its objects' rows
    live until retention purges the collection."""
    return exists().where(
        DavCollection.id == DavObject.collection_id, DavCollection.deleted_at.is_(None),
    )


def live_contacts(scope: Scope) -> list[ColumnElement[bool]]:
    """What makes a row a live contact of the caller's: neither it nor its
    address book is deleted (in_live_collection()), so every read of the
    caller's contacts filters by this."""
    return [
        DavObject.kind == "addressbook", DavObject.deleted_at.is_(None), in_live_collection(),
        scope.dav_account_filter(DavObject.account_id),
    ]


def has_uid(*uids: str) -> ColumnElement[bool]:
    """Whether a dav_objects row's resource holds one of these UIDs, by
    PostIMAP's hash of it. A row it has not parsed yet has none."""
    probe = bindparam(None, list(uids), unique=True, type_=BlindProbe("dav_object.uid", "account"))
    return DavObject.uid_hash == any_(probe)


def with_ids(ids: Collection[uuid.UUID]) -> ColumnElement[bool]:
    """Whether a dav_objects row is one of these, as one parameter: a whole
    calendar has more ids than a statement takes one by one."""
    return DavObject.id == any_(bindparam(None, list(ids), unique=True, type_=ARRAY(Uuid)))


def order_key(name: str, contact_id: uuid.UUID) -> tuple[str, str, str]:
    """A contact's place in the list."""
    letters = unicodedata.normalize("NFKD", name)
    plain = "".join(c for c in letters if not unicodedata.combining(c))
    return plain.casefold(), name, str(contact_id)


_entries: LruCache[tuple[uuid.UUID, datetime], ContactEntry] = LruCache(_MAX_ENTRIES)
_entries_lock = threading.Lock()


def _forget(_user_id: uuid.UUID) -> None:
    with _entries_lock:
        _entries.forget()


when_locked(_forget)


def _read_entries(rows: list[Any], unparsed: dict[uuid.UUID, str]) -> list[ContactEntry]:
    """The entries of rows carrying their stored envelope, or read from their
    card where PostIMAP has not parsed it yet."""
    read = []
    for row in rows:
        name = ""
        emails: list[str] = []
        is_group: bool = row.is_group
        if row.envelope is not None:
            envelope = open_stored(DavObject.envelope, row.envelope)
            name, emails = envelope.get("summary") or "", envelope.get("emails") or []
        elif row.id in unparsed:
            # A card nobody can read is listed without a name, not missing.
            with contextlib.suppress(Exception):
                is_group = vcard.is_group(unparsed[row.id])
                parsed = vcard.parse_contact(unparsed[row.id], decode_photo=False)
                name, emails = parsed.summary, [e.email for e in parsed.emails]
        entry = ContactEntry(
            id=row.id, collection_id=row.collection_id, name=name, emails=tuple(emails),
            is_group=is_group, order=order_key(name, row.id),
        )
        with _entries_lock:
            _entries.put((row.id, row.updated_at), entry)
        read.append(entry)
    return read


async def cards(session: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """id -> the whole body, for these events or contacts: opened on a thread,
    since a card may be mostly photo and a calendar thousands of events."""
    if not ids:
        return {}
    rows = (
        await session.execute(
            select(DavObject.id, stored(DavObject.data).label("data")).where(with_ids(ids))
        )
    ).all()
    return await asyncio.to_thread(
        lambda: {row.id: open_stored(DavObject.data, row.data) for row in rows}
    )


class ContactRepository:
    """The contact list's queries."""

    def __init__(self, db: DatabaseConnection) -> None:
        self._db = db

    async def now(self) -> datetime:
        """The database's clock -- the one `updated_at` is stamped by."""
        async with self._db.session() as session:
            return (await session.execute(select(func.now()))).scalar_one()

    async def entries(
        self, scope: Scope, *, addressbook_ids: list[uuid.UUID] | None = None,
        uid_in: list[str] | None = None, groups: bool = False,
    ) -> list[ContactEntry]:
        """
        The caller's live contacts in list order.

        Args:
            scope: The caller
            addressbook_ids: Only these address books
            uid_in: Only the contacts with these UIDs (a group card's members)
            groups: Return the group cards instead, which are no contacts
        """
        where = live_contacts(scope)
        if addressbook_ids is not None:
            where.append(DavObject.collection_id.in_(addressbook_ids))
        if uid_in is not None:
            where.append(has_uid(*uid_in))
        async with self._db.session() as session:
            rows = (
                await session.execute(
                    select(DavObject.id, DavObject.updated_at).where(*where)
                )
            ).tuples().all()
            with _entries_lock:
                found = [_entries.get_hit((row_id, at)) for row_id, at in rows]
            unread = [row_id for (row_id, _), hit in zip(rows, found, strict=True) if hit is None]
            stale = (
                await session.execute(
                    select(
                        DavObject.id, DavObject.collection_id, DavObject.updated_at,
                        DavObject.is_group, stored(DavObject.envelope).label("envelope"),
                    ).where(with_ids(unread))
                )
            ).all() if unread else []
            unparsed = await cards(session, [row.id for row in stale if row.envelope is None])
        read = await asyncio.to_thread(_read_entries, list(stale), unparsed) if stale else []
        return sorted(
            (e for e in (*found, *read) if e is not None and e.is_group == groups),
            key=lambda e: e.order,
        )

    async def search(self, query: str, scope: Scope) -> list[ContactEntry]:
        """The caller's contacts with `query` in the name, an address or the
        organization."""
        return await self.matching(await self.entries(scope), query, scope)

    async def matching(
        self, entries: list[ContactEntry], query: str, scope: Scope,
    ) -> list[ContactEntry]:
        """Those of `entries` that `search` finds."""
        there = await contacts_of(
            self._db, scope, {entry.collection_id for entry in entries}, query,
        )
        return [entry for entry in entries if entry.id in there or entry.matches(query)]

    async def rows(self, entries: list[ContactEntry]) -> list[ContactRow]:
        """These contacts with their cards, in the order given; one removed
        meanwhile is left out."""
        async with self._db.session() as session:
            bodies = await cards(session, [entry.id for entry in entries])
        return [
            ContactRow(
                id=e.id, collection_id=e.collection_id, name=e.name, emails=e.emails,
                data=bodies[e.id],
            )
            for e in entries if e.id in bodies
        ]

    async def changed_since(
        self, since: datetime, scope: Scope, *, limit: int,
    ) -> list[ChangedRow] | None:
        """
        Every contact row of the caller's written after `since`, live or
        removed -- PostIMAP stamps `updated_at` on every write and keeps a
        removed row as a tombstone until retention purges it. A card of a
        deleted address book counts as removed. An address book deleted or
        back since then stamps none of its cards; the sync token names the
        live books, which is what answers that.

        Returns:
            The rows, or None when there are more than `limit`
        """
        live = and_(DavObject.deleted_at.is_(None), in_live_collection())
        async with self._db.session() as session:
            rows = (
                await session.execute(
                    # No body here: a tombstone's is never needed.
                    select(DavObject.id, DavObject.collection_id, live.label("live"))
                    .where(
                        DavObject.kind == "addressbook",
                        scope.dav_account_filter(DavObject.account_id),
                        DavObject.updated_at > since,
                    )
                    .order_by(DavObject.updated_at, DavObject.id)
                    .limit(limit + 1)
                )
            ).all()
            if len(rows) > limit:
                return None
            live_ids = [row.id for row in rows if row.live]
            bodies = await cards(session, live_ids)
        return [
            ChangedRow(id=row.id, collection_id=row.collection_id, data=bodies.get(row.id))
            for row in rows
        ]

    async def recent(self, scope: Scope, *, limit: int) -> list[RecentRow]:
        """
        The contacts mail was most recently exchanged with, newest first:
        each live contact of the caller's whose address the caller's mail
        accounts have sent to or received from, never by one of the
        caller's own addresses.

        Returns:
            Up to `limit` contacts with their last exchange, group cards left out
        """
        entries = {entry.id: entry for entry in await self.entries(scope)}
        books = {entry.collection_id for entry in entries.values()}
        last = dict(await recent_contacts(self._db, scope, books, limit=limit))
        rows = await self.rows([entries[i] for i in last if i in entries])
        return [RecentRow(contact=row, last_exchanged_at=last[row.id]) for row in rows]
