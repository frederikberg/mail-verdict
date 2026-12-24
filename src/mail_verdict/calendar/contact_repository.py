"""
Reads on contacts (dav_objects of kind 'addressbook') for the contact list:
the page by a stable key, its total, what changed since a moment, and the
contacts last mailed with. SELECT-only on PostIMAP's tables; writes go
through postimap/actions.py.

The list is ordered by (summary, id). `summary` repeats and is NULL on a
row PostIMAP has not parsed yet, so it is read as "" and the id breaks
ties: a page starts after the last key the previous one read, and a
contact added or removed meanwhile moves nothing else.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, and_, exists, func, or_, select, true, tuple_

from mail_verdict.calendar import vcard
from mail_verdict.correspondents.index import own_addresses
from mail_verdict.database.models import Correspondent, DavCollection, DavObject

if TYPE_CHECKING:
    from mail_verdict.auth.scope import Scope
    from mail_verdict.database.connection import DatabaseConnection

_SORT_NAME = func.coalesce(DavObject.summary, "")


@dataclass(frozen=True)
class ContactRow:
    """One contact as the list reads it."""

    id: uuid.UUID
    collection_id: uuid.UUID
    summary: str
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


def _filters(
    addressbook_ids: list[uuid.UUID] | None, query: str | None, uid_in: list[str] | None,
) -> list[ColumnElement[bool]]:
    """The list's filters: address books, a group card's members, and a
    substring of the name or an address."""
    where: list[ColumnElement[bool]] = []
    if addressbook_ids is not None:
        where.append(DavObject.collection_id.in_(addressbook_ids))
    if uid_in is not None:
        where.append(DavObject.uid.in_(uid_in))
    if query:
        pattern = f"%{query}%"
        where.append(
            or_(
                DavObject.summary.ilike(pattern),
                func.array_to_string(DavObject.emails, ",").ilike(pattern),
            )
        )
    return where


class ContactRepository:
    """The contact list's queries."""

    def __init__(self, db: DatabaseConnection) -> None:
        self._db = db

    async def now(self) -> datetime:
        """The database's clock -- the one `updated_at` is stamped by."""
        async with self._db.session() as session:
            return (await session.execute(select(func.now()))).scalar_one()

    async def page(
        self, addressbook_ids: list[uuid.UUID] | None, query: str | None, scope: Scope, *,
        limit: int, after: tuple[str, uuid.UUID] | None = None, offset: int = 0,
        uid_in: list[str] | None = None,
    ) -> tuple[list[ContactRow], bool]:
        """
        Up to `limit` contacts in list order, after the key `after` (or
        `offset` rows in, for a cursor from before keys existed).

        Returns:
            The rows, and whether more follow
        """
        stmt = select(
            DavObject.id, DavObject.collection_id, _SORT_NAME.label("summary"), DavObject.data,
        ).where(*live_contacts(scope), *_filters(addressbook_ids, query, uid_in))
        if after is not None:
            stmt = stmt.where(tuple_(_SORT_NAME, DavObject.id) > tuple_(*after))
        stmt = stmt.order_by(_SORT_NAME, DavObject.id).limit(limit + 1).offset(offset)
        async with self._db.session() as session:
            rows = [
                ContactRow(id=r.id, collection_id=r.collection_id, summary=r.summary, data=r.data)
                for r in (await session.execute(stmt)).all()
            ]
        return rows[:limit], len(rows) > limit

    async def count(
        self, addressbook_ids: list[uuid.UUID] | None, query: str | None, scope: Scope, *,
        uid_in: list[str] | None = None,
    ) -> int:
        """How many contacts the list holds under these filters, group
        cards (which it never shows) left out. A group card is told by
        its own text, so only the rows naming KIND:group are read back."""
        where = [*live_contacts(scope), *_filters(addressbook_ids, query, uid_in)]
        total = select(func.count()).select_from(DavObject).where(*where)
        candidates = select(DavObject.data).where(*where, DavObject.data.ilike("%kind:group%"))
        async with self._db.session() as session:
            count = int((await session.execute(total)).scalar_one())
            groups = sum(
                1 for data in (await session.execute(candidates)).scalars() if vcard.is_group(data)
            )
        return count - groups

    async def changed_since(
        self, since: datetime, scope: Scope, *, limit: int,
    ) -> list[ChangedRow] | None:
        """
        Every contact row of the caller's written after `since`, live or
        removed -- PostIMAP stamps `updated_at` on every write and keeps a
        removed row as a tombstone until retention purges it -- and every
        card of an address book deleted after `since`, as removed: the
        book's tombstone stamps none of its cards.

        Returns:
            The rows, or None when there are more than `limit`
        """
        async with self._db.session() as session:
            deleted_books = {
                row.id: row.deleted_at
                for row in await session.execute(
                    select(DavCollection.id, DavCollection.deleted_at).where(
                        DavCollection.kind == "addressbook",
                        DavCollection.deleted_at.is_not(None),
                        scope.dav_account_filter(DavCollection.account_id),
                    )
                )
            }
            recently_deleted = [
                book_id for book_id, deleted_at in deleted_books.items() if deleted_at > since
            ]
            written = DavObject.updated_at > since
            stmt = (
                # No body here: a tombstone's is never needed, and a body may be mostly photo.
                select(DavObject.id, DavObject.collection_id, DavObject.deleted_at)
                .where(
                    DavObject.kind == "addressbook",
                    scope.dav_account_filter(DavObject.account_id),
                    or_(
                        written,
                        and_(
                            DavObject.collection_id.in_(recently_deleted),
                            DavObject.deleted_at.is_(None),
                        ),
                    ) if recently_deleted else written,
                )
                .order_by(DavObject.updated_at, DavObject.id)
                .limit(limit + 1)
            )
            rows = (await session.execute(stmt)).all()
            if len(rows) > limit:
                return None
            live = [
                row.id for row in rows
                if row.deleted_at is None and row.collection_id not in deleted_books
            ]
            bodies: dict[uuid.UUID, str] = {
                row.id: row.data
                for row in await session.execute(
                    select(DavObject.id, DavObject.data).where(DavObject.id.in_(live))
                )
            } if live else {}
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
        if not scope.account_ids or not scope.dav_account_ids:
            return []
        async with self._db.session() as session:
            own = await own_addresses(session, scope)
            exchanged = (
                select(
                    Correspondent.address.label("address"),
                    func.greatest(
                        func.max(Correspondent.last_sent_at),
                        func.max(Correspondent.last_received_at),
                    ).label("last_at"),
                )
                .where(
                    scope.account_filter(Correspondent.account_id),
                    Correspondent.address.not_in(list(own)),
                )
                .group_by(Correspondent.address)
                .subquery()
            )
            address = (
                func.unnest(DavObject.emails).table_valued("address").render_derived().lateral()
            )
            last_at = func.max(exchanged.c.last_at)
            ranked = (
                select(DavObject.id, last_at.label("last_at"))
                .select_from(DavObject)
                .join(address, true())
                .join(exchanged, exchanged.c.address == func.lower(func.trim(address.c.address)))
                .where(*live_contacts(scope), exchanged.c.last_at.is_not(None))
                .group_by(DavObject.id)
                .order_by(last_at.desc(), DavObject.id)
                # Room for the group cards dropped below; they rarely carry addresses.
                .limit(limit * 2)
                .subquery()
            )
            rows = (
                await session.execute(
                    select(
                        DavObject.id, DavObject.collection_id, _SORT_NAME.label("summary"),
                        DavObject.data, ranked.c.last_at,
                    )
                    .join(ranked, ranked.c.id == DavObject.id)
                    .order_by(ranked.c.last_at.desc(), DavObject.id)
                )
            ).all()
        out = [
            RecentRow(
                contact=ContactRow(
                    id=r.id, collection_id=r.collection_id, summary=r.summary, data=r.data,
                ),
                last_exchanged_at=r.last_at,
            )
            for r in rows
            if not vcard.is_group(r.data)
        ]
        return out[:limit]
