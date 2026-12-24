"""
Reads and owned-table writes for calendars and contacts.

Everything reading dav_accounts/dav_collections/dav_objects/dav_notifications
lives here rather than in database/repository.py -- a domain-scoped split,
the same reasoning spam/ and settings/ already follow. Writes onto those
PostIMAP-owned tables still go exclusively through postimap/actions.py;
what's here is SELECT-only for them, and full read/write for the
tables this application owns (calendar_prefs, calendar_intake,
calendar_event_sources, calendar_replies, invitation_set_aside).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    ColumnElement,
    Text,
    and_,
    delete,
    desc,
    func,
    or_,
    select,
    true,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.calendar import ical, reminders
from mail_verdict.calendar.contact_repository import in_live_collection, live_contacts
from mail_verdict.core.folder_roles import effective_role
from mail_verdict.database.models import (
    CalendarEventSource,
    CalendarIntake,
    CalendarLinksRevision,
    CalendarPrefs,
    CalendarReply,
    DavAccount,
    DavCollection,
    DavNotification,
    DavObject,
    Folder,
    FolderPrefs,
    GlacierMessage,
    Identity,
    InvitationSetAside,
    Message,
    Verdict,
)
from mail_verdict.database.msg_key import (
    compute_msg_key,
    resolve_by_msg_key,
    resolve_live_by_msg_keys,
)

if TYPE_CHECKING:
    from mail_verdict.auth.scope import Scope
    from mail_verdict.database.connection import DatabaseConnection


async def get_identity_in_scope(
    db: DatabaseConnection, scope: Scope, identity_id: uuid.UUID,
) -> Identity | None:
    """An identity by id: None when it does not exist, ScopeDenied (403)
    when it belongs to a mail account the caller does not own."""
    async with db.session() as session:
        identity = await session.scalar(select(Identity).where(Identity.id == identity_id))
    if identity is not None:
        scope.require_account(identity.account_id)
    return identity


class DavAccountRepository:
    """Reads on dav_accounts/dav_collections/dav_notifications. Writes go
    through postimap/actions.py."""

    def __init__(self, db: DatabaseConnection) -> None:
        self._db = db

    async def list_owned(self, scope: Scope) -> list[DavAccount]:
        """The caller's own DAV accounts."""
        async with self._db.session() as session:
            result = await session.execute(
                select(DavAccount)
                .where(scope.dav_account_filter(DavAccount.id))
                .order_by(DavAccount.name)
            )
            return list(result.scalars().all())

    async def get_by_id(self, dav_account_id: uuid.UUID) -> DavAccount | None:
        async with self._db.session() as session:
            result = await session.execute(
                select(DavAccount).where(DavAccount.id == dav_account_id)
            )
            return result.scalar_one_or_none()

    async def list_collections(
        self, dav_account_id: uuid.UUID, *, kind: str | None = None,
    ) -> list[DavCollection]:
        async with self._db.session() as session:
            stmt = (
                select(DavCollection)
                .where(
                    DavCollection.account_id == dav_account_id,
                    DavCollection.deleted_at.is_(None),
                )
                .order_by(DavCollection.display_name, DavCollection.slug)
            )
            if kind is not None:
                stmt = stmt.where(DavCollection.kind == kind)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def list_notifications(
        self, dav_account_id: uuid.UUID, *, unacknowledged_only: bool = False, limit: int = 100,
    ) -> list[DavNotification]:
        async with self._db.session() as session:
            stmt = (
                select(DavNotification)
                .where(DavNotification.account_id == dav_account_id)
                .order_by(desc(DavNotification.created_at), desc(DavNotification.id))
                .limit(limit)
            )
            if unacknowledged_only:
                stmt = stmt.where(DavNotification.acknowledged_at.is_(None))
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def unacknowledged_notification_count(self, dav_account_id: uuid.UUID) -> int:
        async with self._db.session() as session:
            result = await session.execute(
                select(func.count(DavNotification.id)).where(
                    DavNotification.account_id == dav_account_id,
                    DavNotification.acknowledged_at.is_(None),
                )
            )
            return result.scalar_one()


class CollectionRepository:
    """Reads on dav_collections, scoped for the calendars/addressbooks API."""

    def __init__(self, db: DatabaseConnection) -> None:
        self._db = db

    async def get_by_id(self, collection_id: uuid.UUID) -> DavCollection | None:
        async with self._db.session() as session:
            result = await session.execute(
                select(DavCollection).where(DavCollection.id == collection_id)
            )
            return result.scalar_one_or_none()

    async def list_by_kind(
        self, kind: str, scope: Scope, session: AsyncSession | None = None,
    ) -> list[tuple[DavCollection, DavAccount]]:
        """Every non-deleted collection of one kind in the caller's DAV
        accounts, joined to its DAV account for the *_name fields the API
        responses carry."""
        async with self._db.session_or(session) as session:
            result = await session.execute(
                select(DavCollection, DavAccount)
                .join(DavAccount, DavCollection.account_id == DavAccount.id)
                .where(
                    DavCollection.kind == kind,
                    DavCollection.deleted_at.is_(None),
                    scope.dav_account_filter(DavCollection.account_id),
                )
                .order_by(DavAccount.name, DavCollection.display_name)
            )
            return [(c, a) for c, a in result.all()]

    async def get_by_ids(self, collection_ids: list[uuid.UUID]) -> dict[uuid.UUID, DavCollection]:
        """Every one of these collections, keyed by id, in a single
        query -- for rendering a page of contacts without one session
        per row re-fetching the same handful of address books nearly
        every other row on the page already fetched."""
        if not collection_ids:
            return {}
        async with self._db.session() as session:
            result = await session.execute(
                select(DavCollection).where(DavCollection.id.in_(collection_ids))
            )
            return {c.id: c for c in result.scalars().all()}


def _may_fall_in(
    window_start: datetime | None, window_end: datetime | None,
) -> ColumnElement[bool]:
    """Whether an event row could have an occurrence ending after
    window_start and starting before window_end (either open when None),
    by PostIMAP's parsed columns: a series by its start alone, any other
    event by its own span, and a row not yet parsed always."""
    effective_dtend = func.coalesce(DavObject.dtend, DavObject.dtstart)
    before_end = DavObject.dtstart < window_end if window_end is not None else true()
    after_start = effective_dtend >= window_start if window_start is not None else true()
    return or_(
        and_(DavObject.is_recurring.is_(True), before_end),
        DavObject.dtstart.is_(None),
        and_(before_end, after_start),
    )


def _unfolded_data() -> ColumnElement[str]:
    """A row's text with its folded lines joined (RFC 5545 3.1): a writer
    folds a line past 75 octets, so a long UID or address can break
    anywhere inside it, and a text match on the stored form misses it."""
    return func.regexp_replace(DavObject.data, "\r?\n[ \t]", "", "g", type_=Text)


@dataclass(frozen=True)
class SearchRow:
    """An event row as a search first reads it: when it was last written,
    and PostIMAP's parse of its time."""

    id: uuid.UUID
    collection_id: uuid.UUID
    written_at: datetime
    dtstart: datetime | None
    dtend: datetime | None
    all_day: bool
    is_recurring: bool


@dataclass(frozen=True)
class WrittenEvent:
    """An event row written since a moment, with PostIMAP's parse of its
    time; `deleted` when it is a tombstone."""

    id: uuid.UUID
    collection_id: uuid.UUID
    uid: str | None
    deleted: bool
    dtstart: datetime | None
    dtend: datetime | None
    all_day: bool
    is_recurring: bool


class DavObjectRepository:
    """Reads on dav_objects. Writes go through postimap/actions.py."""

    def __init__(self, db: DatabaseConnection) -> None:
        self._db = db

    async def get_by_id(self, object_id: uuid.UUID) -> DavObject | None:
        async with self._db.session() as session:
            result = await session.execute(select(DavObject).where(DavObject.id == object_id))
            return result.scalar_one_or_none()

    async def get_live(self, object_id: uuid.UUID, kind: str) -> DavObject | None:
        """An event (`kind` "calendar") or contact ("addressbook") by id, if
        neither it nor its calendar or address book is deleted -- what a
        route naming one by id reads, before it checks the caller owns the
        row's DAV account (for a contact, live_contacts() in two steps)."""
        async with self._db.session() as session:
            result = await session.execute(
                select(DavObject).where(
                    DavObject.id == object_id, DavObject.kind == kind,
                    DavObject.deleted_at.is_(None), in_live_collection(),
                )
            )
            return result.scalar_one_or_none()

    async def find_by_account_and_uid(
        self, account_id: uuid.UUID, uid: str,
    ) -> DavObject | None:
        """A UID already held somewhere in one DAV account -- see the
        contract's "(account_id, uid)" index. Scoped to a single DAV
        account; find_by_uid_anywhere() is what intake actually needs,
        since a hand-imported event may live under a different DAV
        account than the one an identity's intake calendar points at."""
        async with self._db.session() as session:
            result = await session.execute(
                select(DavObject).where(
                    DavObject.account_id == account_id,
                    DavObject.uid == uid,
                    DavObject.deleted_at.is_(None),
                )
            )
            return result.scalar_one_or_none()

    async def find_in_collection_by_uid(
        self, session: AsyncSession, collection_id: uuid.UUID, uid: str,
    ) -> DavObject | None:
        """The live event with this UID in one calendar, read in the caller's
        session (a create holds a lock across this read and its insert)."""
        return await self._find_live_event(session, DavObject.collection_id == collection_id, uid)

    async def find_event_in_scope_by_uid(
        self, session: AsyncSession, scope: Scope, uid: str,
    ) -> DavObject | None:
        """The live event with this UID in any calendar of the caller's DAV
        accounts, read in the caller's session."""
        return await self._find_live_event(
            session, scope.dav_account_filter(DavObject.account_id), uid,
        )

    async def _find_live_event(
        self, session: AsyncSession, where: ColumnElement[bool], uid: str,
    ) -> DavObject | None:
        """A live event with this UID among the rows `where` selects.

        A row just inserted has no parsed `uid` until PostIMAP's outbound
        processor has read it, so a row without one is matched by its own
        text, and kept only if its UID property really is `uid`."""
        rows = (
            await session.execute(
                select(DavObject).where(
                    where,
                    DavObject.kind == "calendar",
                    DavObject.deleted_at.is_(None),
                    or_(
                        DavObject.uid == uid,
                        and_(
                            DavObject.uid.is_(None),
                            _unfolded_data().contains(uid, autoescape=True),
                        ),
                    ),
                )
            )
        ).scalars().all()
        for row in rows:
            if row.uid == uid:
                return row
            try:
                if ical.get_uid(row.data) == uid:
                    return row
            except ValueError:
                continue
        return None

    async def find_by_uid_in_scope(self, uid: str, scope: Scope) -> DavObject | None:
        """A UID already held in a dav_objects row of any of the caller's
        DAV accounts -- for a person choosing to import or retry a specific
        message (api/invitations.py's POST .../import). A hand-imported
        event can live under any of their DAV accounts regardless of how
        (or whether) it is linked to a mail identity, and the design
        settles on "update in place where it lives, whatever the mapping
        says" for that case. This is safe here because a human, not an
        emailed .ics, is the one deciding to write -- find_by_uid_reachable()
        below is what the *automatic* listener path needs instead, since
        there nothing but the UID itself is under this application's
        control. Another user's DAV account never matches."""
        async with self._db.session() as session:
            result = await session.execute(
                select(DavObject)
                .where(
                    DavObject.uid == uid,
                    DavObject.deleted_at.is_(None),
                    scope.dav_account_filter(DavObject.account_id),
                )
                .order_by(DavObject.created_at)
            )
            return result.scalars().first()

    async def find_by_uid_reachable(
        self, uid: str, account_id: uuid.UUID, scope: Scope,
    ) -> DavObject | None:
        """The UID lookup calendar/intake.py's automatic listener needs: a
        UID already held in a dav_objects row of a DAV account reachable
        from this mail account -- the hand-imported case the design
        settles on ("update in place where it lives, whatever the mapping
        says"), and what keeps two of a user's own addresses being
        invited to the same event from producing two copies.

        Scoped to DAV accounts that have at least one collection linked
        (calendar_prefs.identity_id) to one of this mail account's own
        identities -- an emailed invitation naming a UID that happens to
        collide with an object in a DAV account belonging to a different
        mail account's identities must never resolve to that object.
        Without this, any DAV account in the whole database was in scope,
        so an invitation to mail account A could rewrite an object under
        an unrelated mail account's calendar. find_by_uid_anywhere() above
        is what a person explicitly choosing to import one message still
        uses -- that scoping only matters where nothing but the UID is
        under this application's control. `scope` is the mail account's
        owner: an object in a DAV account that owner does not own never
        matches, whatever the identity links say. An object of a deleted
        calendar, still mirrored until it is purged, never matches."""
        async with self._db.session() as session:
            reachable_dav_accounts = (
                select(DavCollection.account_id)
                .join(CalendarPrefs, CalendarPrefs.collection_id == DavCollection.id)
                .join(Identity, Identity.id == CalendarPrefs.identity_id)
                .where(Identity.account_id == account_id)
            )
            result = await session.execute(
                select(DavObject)
                .where(
                    DavObject.uid == uid,
                    DavObject.deleted_at.is_(None),
                    DavObject.collection_id.in_(
                        select(DavCollection.id).where(DavCollection.deleted_at.is_(None))
                    ),
                    DavObject.account_id.in_(reachable_dav_accounts),
                    scope.dav_account_filter(DavObject.account_id),
                )
                .order_by(DavObject.created_at)
            )
            return result.scalars().first()

    async def list_in_collections(
        self, collection_ids: list[uuid.UUID], scope: Scope,
        window_start: datetime | None = None, window_end: datetime | None = None,
        session: AsyncSession | None = None,
    ) -> list[DavObject]:
        """Live objects across a set of visible calendars -- the raw
        material calendar/ical.py's expand_instances() then windows.

        Filtered in SQL to what a window could actually contain when one
        is given: a recurring master whose own dtstart is before the
        window ends (any occurrence from there on could fall inside the
        window, so it qualifies regardless of how far its dtstart sits
        before window_start -- a series cannot produce an occurrence
        before its own dtstart, so one starting after the window is
        excluded the same as a non-recurring object would be) or a
        non-recurring object whose own [dtstart, dtend) overlaps it.
        dtstart/dtend/is_recurring are PostIMAP's own read-only parse of
        `data` (idx_dav_objects_collection_dtstart indexes exactly this),
        so this never touches recurrence rules itself. Without a window,
        every live object is returned -- a NULL dtstart/is_recurring (an
        insert or move still pending its outbound sync) is also kept in
        that case, since parsed columns lag the write by milliseconds and
        a just-created event should still render.

        dtend is COALESCEd to dtstart because PostIMAP only ever writes it
        from an explicit DTEND property (codec.ts reads
        getFirstProperty("dtend") and nothing else) -- a DURATION-only
        event, a DTSTART-only one, or the canonical single-day all-day
        `DTSTART;VALUE=DATE` with neither, all leave dtend NULL. Comparing
        a NULL dtend directly (`dtend > window_start`) is NULL under SQL's
        three-valued logic, so the row is silently excluded -- the
        `dtstart IS NULL` branch above does not rescue it either, since
        dtstart is set. Every one of those shapes vanished from the
        calendar entirely, still present on the server and in this very
        table, before COALESCE.
        """
        if not collection_ids:
            return []
        async with self._db.session_or(session) as session:
            stmt = select(DavObject).where(
                DavObject.collection_id.in_(collection_ids),
                DavObject.deleted_at.is_(None),
                scope.dav_account_filter(DavObject.account_id),
            )
            if window_start is not None and window_end is not None:
                stmt = stmt.where(_may_fall_in(window_start, window_end))
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def search_rows(
        self, session: AsyncSession, scope: Scope, collection_ids: list[uuid.UUID], *,
        window_start: datetime | None, window_end: datetime | None,
    ) -> list[SearchRow]:
        """
        Every live event of these calendars that could have an occurrence
        in the window (either end open when None), without its body -- what
        a search decides on (calendar/search.py), and orders the single
        events of by PostIMAP's parsed columns.

        Args:
            session: Active AsyncSession
            scope: The caller; only its DAV accounts' events count
            collection_ids: The calendars searched
            window_start: The earliest end an occurrence may have, or None
            window_end: The latest start an occurrence may have, or None
        """
        if not collection_ids:
            return []
        stmt = select(
            DavObject.id, DavObject.collection_id, DavObject.updated_at, DavObject.dtstart,
            DavObject.dtend, DavObject.all_day, DavObject.is_recurring,
        ).where(
            DavObject.collection_id.in_(collection_ids),
            DavObject.kind == "calendar",
            DavObject.deleted_at.is_(None),
            or_(DavObject.component.is_(None), DavObject.component == "VEVENT"),
            scope.dav_account_filter(DavObject.account_id),
        )
        if window_start is not None or window_end is not None:
            stmt = stmt.where(_may_fall_in(window_start, window_end))
        return [
            SearchRow(
                id=row.id, collection_id=row.collection_id, written_at=row.updated_at,
                dtstart=row.dtstart, dtend=row.dtend, all_day=row.all_day,
                is_recurring=row.is_recurring,
            )
            for row in await session.execute(stmt)
        ]

    async def bodies(
        self, session: AsyncSession, object_ids: list[uuid.UUID],
    ) -> dict[uuid.UUID, str]:
        """object id -> body for these rows."""
        if not object_ids:
            return {}
        result = await session.execute(
            select(DavObject.id, DavObject.data).where(DavObject.id.in_(object_ids))
        )
        return {row.id: row.data for row in result}

    async def events_written_since(
        self, session: AsyncSession, scope: Scope, since: datetime, *, limit: int,
    ) -> list[WrittenEvent] | None:
        """
        Every event row of the caller's written after `since`, live or
        removed -- PostIMAP stamps `updated_at` on every write and keeps a
        removed row as a tombstone until retention purges it. A to-do or
        journal entry is left out.

        Returns:
            The rows, oldest write first; None when there are more than `limit`
        """
        rows = (
            await session.execute(
                select(
                    DavObject.id, DavObject.collection_id, DavObject.uid, DavObject.deleted_at,
                    DavObject.dtstart, DavObject.dtend, DavObject.all_day, DavObject.is_recurring,
                )
                .where(
                    DavObject.kind == "calendar",
                    or_(DavObject.component.is_(None), DavObject.component == "VEVENT"),
                    scope.dav_account_filter(DavObject.account_id),
                    DavObject.updated_at > since,
                )
                .order_by(DavObject.updated_at, DavObject.id)
                .limit(limit + 1)
            )
        ).all()
        if len(rows) > limit:
            return None
        return [
            WrittenEvent(
                id=row.id, collection_id=row.collection_id, uid=row.uid,
                deleted=row.deleted_at is not None, dtstart=row.dtstart, dtend=row.dtend,
                all_day=row.all_day, is_recurring=row.is_recurring,
            )
            for row in rows
        ]

    async def list_invited(
        self, session: AsyncSession, scope: Scope, addresses: Mapping[uuid.UUID, str],
        since: datetime, until: datetime,
    ) -> list[DavObject]:
        """Live events that name a calendar's own address somewhere in their
        text and could have an occurrence between `since` and `until` -- the
        raw material for the answers a person owes, which the caller reads
        from each occurrence. The text match is on `data`, not PostIMAP's
        parsed `attendees`, because those hold the master's guests only and
        stay empty on a row whose write has not landed yet.

        Args:
            session: Active AsyncSession
            scope: The caller; only its DAV accounts' events count
            addresses: calendar id -> the address that answers for it
            since: The earliest end an occurrence may have
            until: The latest start an occurrence may have
        """
        if not addresses:
            return []
        unfolded = _unfolded_data()
        effective_dtend = func.coalesce(DavObject.dtend, DavObject.dtstart)
        result = await session.execute(
            select(DavObject).where(
                or_(*(
                    and_(
                        DavObject.collection_id == calendar_id,
                        unfolded.icontains(address, autoescape=True),
                    )
                    for calendar_id, address in addresses.items()
                )),
                DavObject.kind == "calendar",
                DavObject.deleted_at.is_(None),
                scope.dav_account_filter(DavObject.account_id),
                or_(
                    DavObject.dtstart.is_(None),
                    and_(DavObject.is_recurring.is_(True), DavObject.dtstart < until),
                    and_(DavObject.dtstart < until, effective_dtend > since),
                ),
            )
        )
        return list(result.scalars().all())

    async def search_email_hits(
        self, query: str, scope: Scope, *, limit: int,
    ) -> list[DavObject]:
        """Contacts whose summary or any email matches -- the raw rows the
        compose autocomplete flattens to one row per address."""
        pattern = f"%{query}%"
        async with self._db.session() as session:
            result = await session.execute(
                select(DavObject)
                .where(
                    *live_contacts(scope),
                    or_(
                        DavObject.summary.ilike(pattern),
                        func.array_to_string(DavObject.emails, ",").ilike(pattern),
                    ),
                )
                .order_by(DavObject.summary)
                .limit(limit)
            )
            return list(result.scalars().all())

    async def find_by_email(self, email: str, scope: Scope) -> DavObject | None:
        """The first contact carrying this address, case-insensitively --
        what a sender's avatar/name lookup resolves against. Several
        contacts sharing one address is possible; the caller only needs
        one match, so this isn't the paged `search_email_hits` above.

        Prefiltered in SQL the same way `search_email_hits` does (ILIKE on
        the emails array flattened to text), then matched exactly in
        Python -- an address book is small enough that pulling the few
        ILIKE hits into Python for an exact, case-insensitive compare is
        simpler and less fragile than composing a per-element `lower()`
        comparison against a Postgres array in SQLAlchemy."""
        needle = email.strip().lower()
        if not needle:
            return None
        async with self._db.session() as session:
            result = await session.execute(
                select(DavObject)
                .where(
                    *live_contacts(scope),
                    func.array_to_string(DavObject.emails, ",").ilike(f"%{needle}%"),
                )
                .order_by(DavObject.summary)
            )
            for obj in result.scalars().all():
                if any((addr or "").strip().lower() == needle for addr in obj.emails or []):
                    return obj
        return None

    async def list_photo_scan_rows(
        self, scope: Scope,
    ) -> list[tuple[uuid.UUID, str, list[str] | None]]:
        """Every non-deleted contact of the caller's own -- id, raw vCard body and addresses --
        not paged. The one caller (the
        sender-avatar photo index) has to match against the whole address
        book regardless of where alphabetically a contact sits. The
        addresses come from the column PostIMAP parses EMAIL into, so the
        scan never parses a card for them; the body is still needed,
        since whether a card carries a photo and whether it is a group
        are both properties only the body holds."""
        async with self._db.session() as session:
            result = await session.execute(
                select(DavObject.id, DavObject.data, DavObject.emails).where(
                    *live_contacts(scope),
                )
            )
            return [(row.id, row.data, row.emails) for row in result.all()]

    async def list_group_scan_rows(
        self, addressbook_ids: list[uuid.UUID] | None, scope: Scope,
    ) -> list[tuple[uuid.UUID, uuid.UUID, str, str]]:
        """Every non-deleted contact of the caller's own -- id, address book, already-parsed
        summary and raw vCard body -- what the groups index scans to find
        every CATEGORIES value and every group card, the same "read the
        whole book, scan off the loop with a budget" shape
        `list_photo_scan_rows` already uses for the same reason: neither
        question is answered by a column PostIMAP parses, so both need
        the card's own text, and an address book can hold thousands of
        them. The summary is the group card's display name -- already
        parsed from FN, so the scan need not re-read it out of `data`."""
        async with self._db.session() as session:
            stmt = select(
                DavObject.id, DavObject.collection_id, DavObject.summary, DavObject.data,
            ).where(*live_contacts(scope))
            if addressbook_ids is not None:
                stmt = stmt.where(DavObject.collection_id.in_(addressbook_ids))
            result = await session.execute(stmt)
            return [
                (row.id, row.collection_id, row.summary or "", row.data) for row in result.all()
            ]

    async def get_unresolved_errors(
        self, object_ids: list[uuid.UUID],
    ) -> dict[uuid.UUID, str]:
        """
        object_id -> error, for every object with an unresolved failed
        write -- a dav_notifications row with reverted_at IS NULL, the
        same "may still be sitting in the column looking applied" state
        the contract's Pending writes and conflicts section describes.
        Batched over the whole visible set rather than one query per
        object. api/invitations.py is the one caller: whether a manual
        import dead-lettered, which is genuinely still wrong until
        retried -- not the reverted case get_write_errors() below also
        covers, which is a conflict PostIMAP already resolved.
        """
        if not object_ids:
            return {}
        async with self._db.session() as session:
            result = await session.execute(
                select(DavNotification.object_id, DavNotification.error)
                .where(
                    DavNotification.object_id.in_(object_ids),
                    DavNotification.reverted_at.is_(None),
                )
                .order_by(DavNotification.created_at)
            )
            # Last write wins if an object has more than one unresolved row.
            return {row.object_id: row.error for row in result.all() if row.object_id is not None}

    async def get_write_errors(
        self, object_ids: list[uuid.UUID], session: AsyncSession | None = None,
    ) -> dict[uuid.UUID, str]:
        """
        object_id -> a message worth surfacing at the event level, for
        every object with a dav_notifications row -- both an unresolved
        failure (reverted_at IS NULL, the write may still be sitting in
        the column) and a 412 conflict PostIMAP already resolved by
        re-reading the server's copy over it (reverted_at IS NOT NULL).

        Per the contract's "Pending writes and conflicts", a 412 means
        the server won and the row's own edit is gone -- silently, unless
        something says so. get_unresolved_errors() above excludes exactly
        that case, which is the one case a user's edit was actually
        thrown away rather than merely still pending. Batched over the
        whole visible set rather than one query per object.
        """
        if not object_ids:
            return {}
        async with self._db.session_or(session) as session:
            result = await session.execute(
                select(
                    DavNotification.object_id, DavNotification.error,
                    DavNotification.reverted_at,
                )
                .where(DavNotification.object_id.in_(object_ids))
                .order_by(DavNotification.created_at)
            )
            # Last write wins if an object has more than one notification.
            messages: dict[uuid.UUID, str] = {}
            for row in result.all():
                if row.object_id is None:
                    continue
                messages[row.object_id] = (
                    "Your last change to this event was replaced by the server's own version."
                    if row.reverted_at is not None else row.error
                )
            return messages


class CalendarPrefsRepository:
    """calendar_prefs -- MailVerdict-owned, full read/write."""

    def __init__(self, db: DatabaseConnection) -> None:
        self._db = db

    async def get(self, collection_id: uuid.UUID) -> CalendarPrefs | None:
        async with self._db.session() as session:
            result = await session.execute(
                select(CalendarPrefs).where(CalendarPrefs.collection_id == collection_id)
            )
            return result.scalar_one_or_none()

    async def list_owned(
        self, scope: Scope, session: AsyncSession | None = None,
    ) -> dict[uuid.UUID, CalendarPrefs]:
        """Prefs of the calendars and address books in the caller's DAV accounts."""
        async with self._db.session_or(session) as session:
            result = await session.execute(
                select(CalendarPrefs)
                .join(DavCollection, DavCollection.id == CalendarPrefs.collection_id)
                .where(scope.dav_account_filter(DavCollection.account_id))
            )
            return {p.collection_id: p for p in result.scalars().all()}

    async def get_intake_collection_id(
        self, identity_id: uuid.UUID, scope: Scope,
    ) -> uuid.UUID | None:
        """The calendar receiving this identity's invitations, if it lives
        in one of the caller's DAV accounts."""
        async with self._db.session() as session:
            collection_id: uuid.UUID | None = await session.scalar(
                select(CalendarPrefs.collection_id)
                .join(DavCollection, DavCollection.id == CalendarPrefs.collection_id)
                .where(
                    CalendarPrefs.identity_id == identity_id,
                    CalendarPrefs.intake.is_(True),
                    scope.dav_account_filter(DavCollection.account_id),
                )
            )
            return collection_id

    async def update(self, collection_id: uuid.UUID, **fields: Any) -> CalendarPrefs:
        """
        Upsert calendar_prefs, clearing any other calendar's intake claim
        on the same identity first when this update sets intake=true --
        the partial unique index only allows one true row at a time, the
        same discipline Identity.is_default uses.
        """
        async with self._db.session() as session:
            if fields.get("intake") is True:
                identity_id = fields.get("identity_id")
                if identity_id is None:
                    existing = await session.execute(
                        select(CalendarPrefs.identity_id).where(
                            CalendarPrefs.collection_id == collection_id,
                        )
                    )
                    identity_id = existing.scalar_one_or_none()
                if identity_id is not None:
                    await session.execute(
                        pg_insert(CalendarPrefs)
                        .values(collection_id=collection_id)
                        .on_conflict_do_nothing(index_elements=["collection_id"])
                    )
                    result = await session.execute(
                        select(CalendarPrefs).where(
                            CalendarPrefs.identity_id == identity_id,
                            CalendarPrefs.intake.is_(True),
                            CalendarPrefs.collection_id != collection_id,
                        )
                    )
                    for other in result.scalars().all():
                        other.intake = False
                    await session.flush()

            stmt = (
                pg_insert(CalendarPrefs)
                .values(collection_id=collection_id, **fields)
                .on_conflict_do_update(index_elements=["collection_id"], set_=fields)
                .returning(CalendarPrefs)
            )
            result = await session.execute(stmt)
            return result.scalar_one()

    async def unlink_identity(self, identity_id: uuid.UUID) -> None:
        """Clear every calendar's link to an identity being deleted --
        the FK's ON DELETE SET NULL already does this at the database
        level; this is for a caller that wants it done inside the same
        transaction as some other change."""
        async with self._db.session() as session:
            result = await session.execute(
                select(CalendarPrefs).where(CalendarPrefs.identity_id == identity_id)
            )
            for row in result.scalars().all():
                row.identity_id = None
                row.intake = False


@dataclass(frozen=True)
class SourceMail:
    """The mail an event came from, as the caller may see it.

    Attributes:
        message_id: The id a client opens the mail by (live or in the glacier)
        from_spam: Whether that mail is in its account's junk folder or its
            latest verdict calls it spam
    """

    message_id: uuid.UUID
    from_spam: bool


@dataclass(frozen=True)
class OpenMail:
    """An invitation mail that waits for the person (open_mails()).

    Attributes:
        intake: Its calendar_intake row
        message_id: The live message
        from_addr: The message's own sender address
        from_spam: Whether it is in its account's junk folder or its latest
            verdict calls it spam
        error: For a refused import, the server's reason
    """

    intake: CalendarIntake
    message_id: uuid.UUID
    from_addr: str | None
    from_spam: bool
    error: str | None


MailRef = tuple[uuid.UUID, str, uuid.UUID | None]


async def _spam_mails(session: AsyncSession, mails: list[MailRef]) -> set[MailRef]:
    """The mails, as (account id, msg_key, folder id), that came in as spam:
    their folder's effective role is junk, or their latest verdict says
    spam."""
    if not mails:
        return set()
    junk_folders = set(
        (
            await session.execute(
                select(Folder.id)
                .outerjoin(FolderPrefs, FolderPrefs.folder_id == Folder.id)
                .where(
                    Folder.id.in_({folder for *_, folder in mails if folder is not None}),
                    effective_role() == "junk",
                )
            )
        ).scalars().all()
    )
    keys = {(account_id, msg_key) for account_id, msg_key, _ in mails}
    verdict_rows = (
        await session.execute(
            select(Verdict.account_id, Verdict.msg_key, Verdict.is_spam)
            .ext(distinct_on(Verdict.account_id, Verdict.msg_key))
            .where(tuple_(Verdict.account_id, Verdict.msg_key).in_(keys))
            .order_by(Verdict.account_id, Verdict.msg_key, desc(Verdict.created_at))
        )
    ).all()
    spam_verdicts = {(a, k) for a, k, is_spam in verdict_rows if is_spam}
    return {
        mail for mail in mails
        if mail[2] in junk_folders or (mail[0], mail[1]) in spam_verdicts
    }


def held_mail(intake: CalendarIntake) -> reminders.HeldMail:
    """A `pending_review` intake row as the held mail reminders.held_change() reads."""
    return reminders.HeldMail(
        method=intake.method, recurrence_id=intake.recurrence_id,
        sequence=intake.sequence, received=intake.created_at,
    )


def event_item(object_id: uuid.UUID) -> str:
    """The set-aside key of an answer owed on an event."""
    return f"event:{object_id}"


def mail_item(account_id: uuid.UUID, msg_key: str) -> str:
    """The set-aside key of an invitation mail (a change, a cancellation,
    or one that reached no calendar)."""
    return f"mail:{account_id}:{msg_key}"


def parse_item(item: str) -> tuple[str, uuid.UUID, str | None]:
    """An item key as ("event", object id, None) or ("mail", account id,
    msg_key).

    Raises:
        ValueError: not a key event_item() or mail_item() makes
    """
    kind, _, rest = item.partition(":")
    if kind == "event":
        return "event", uuid.UUID(rest), None
    if kind == "mail":
        account, _, msg_key = rest.partition(":")
        if msg_key:
            return "mail", uuid.UUID(account), msg_key
    raise ValueError(f"not an invitation item: {item!r}")


class InvitationSetAsideRepository:
    """invitation_set_aside -- what each person set aside ("Not now")."""

    def __init__(self, db: DatabaseConnection) -> None:
        self._db = db

    async def items(
        self, user_id: uuid.UUID, session: AsyncSession | None = None,
    ) -> set[str]:
        """Every item key this person has set aside."""
        async with self._db.session_or(session) as session:
            return set(
                (
                    await session.execute(
                        select(InvitationSetAside.item).where(
                            InvitationSetAside.user_id == user_id,
                        )
                    )
                ).scalars().all()
            )

    async def set(self, user_id: uuid.UUID, items: list[str], set_aside: bool) -> None:
        """Set these items aside, or bring them back."""
        async with self._db.session() as session:
            if set_aside:
                await session.execute(
                    pg_insert(InvitationSetAside)
                    .values([{"user_id": user_id, "item": item} for item in items])
                    .on_conflict_do_nothing(index_elements=["user_id", "item"])
                )
            else:
                await session.execute(
                    delete(InvitationSetAside).where(
                        InvitationSetAside.user_id == user_id,
                        InvitationSetAside.item.in_(items),
                    )
                )


class CalendarIntakeRepository:
    """calendar_intake -- MailVerdict-owned, the never-classify-twice gate
    for invitation emails -- and calendar_event_sources, the mail an event
    was made from by hand. Together they say which mail an event came from."""

    def __init__(self, db: DatabaseConnection) -> None:
        self._db = db

    async def get_by_account_msg_key(
        self, account_id: uuid.UUID, msg_key: str,
    ) -> CalendarIntake | None:
        async with self._db.session() as session:
            result = await session.execute(
                select(CalendarIntake).where(
                    CalendarIntake.account_id == account_id, CalendarIntake.msg_key == msg_key,
                )
            )
            return result.scalar_one_or_none()

    async def create_if_absent(self, **fields: Any) -> tuple[CalendarIntake, bool]:
        """
        Insert a row, or return the existing one -- the gate itself.
        `created` is False whenever a redelivered or resynced message
        already has a row, which is what tells the caller to stop rather
        than process the message a second time.
        """
        async with self._db.session() as session:
            stmt = (
                pg_insert(CalendarIntake)
                .values(**fields)
                .on_conflict_do_nothing(constraint="uq_calendar_intake_account_msg_key")
                .returning(CalendarIntake)
            )
            result = await session.execute(stmt)
            row = result.scalar_one_or_none()
            if row is not None:
                return row, True

            existing = await session.execute(
                select(CalendarIntake).where(
                    CalendarIntake.account_id == fields["account_id"],
                    CalendarIntake.msg_key == fields["msg_key"],
                )
            )
            return existing.scalar_one(), False

    async def update_status(
        self, intake_id: uuid.UUID, *, status: str, reason: str | None = None, **fields: Any,
    ) -> None:
        async with self._db.session() as session:
            result = await session.execute(
                select(CalendarIntake).where(CalendarIntake.id == intake_id)
            )
            row = result.scalar_one()
            row.status = status
            row.reason = reason
            for key, value in fields.items():
                setattr(row, key, value)

    async def source_mails(
        self, session: AsyncSession, scope: Scope, object_ids: list[uuid.UUID],
    ) -> dict[uuid.UUID, SourceMail]:
        """
        The mail each event came from: per object, the newest of the
        REQUESTs imported into it or applied to it as an update and the mail
        it was made from by hand, among the caller's own mail accounts,
        whose message still exists (live or in the glacier). An older one
        stands in when the newest one's mail is gone; an event no mail of
        the caller's created or changed has no entry.

        Args:
            session: Active AsyncSession
            scope: The caller; only its mail accounts' mail counts
            object_ids: The events asked about

        Returns:
            object id -> its source mail
        """
        if not object_ids:
            return {}
        invitations = (
            select(
                CalendarIntake.object_id, CalendarIntake.account_id, CalendarIntake.msg_key,
                CalendarIntake.created_at,
            )
            .where(
                CalendarIntake.object_id.in_(object_ids),
                CalendarIntake.method == "REQUEST",
                CalendarIntake.status.in_(("imported", "updated")),
                scope.account_filter(CalendarIntake.account_id),
            )
        )
        made_from = (
            select(
                CalendarEventSource.object_id, CalendarEventSource.account_id,
                CalendarEventSource.msg_key, CalendarEventSource.created_at,
            )
            .where(
                CalendarEventSource.object_id.in_(object_ids),
                scope.account_filter(CalendarEventSource.account_id),
            )
        )
        candidates = invitations.union_all(made_from).subquery()
        rows = (
            await session.execute(
                select(candidates.c.object_id, candidates.c.account_id, candidates.c.msg_key)
                .order_by(desc(candidates.c.created_at))
            )
        ).all()
        resolved: dict[uuid.UUID, tuple[uuid.UUID, uuid.UUID, str, uuid.UUID]] = {}
        for object_id, account_id, msg_key in rows:
            if object_id is None or object_id in resolved:
                continue
            message = await resolve_by_msg_key(session, account_id=account_id, msg_key=msg_key)
            if message is not None:
                resolved[object_id] = (message.id, account_id, msg_key, message.folder_id)
        spam = await _spam_mails(
            session, [(account_id, msg_key, folder_id) for _, account_id, msg_key, folder_id
                      in resolved.values()],
        )
        return {
            object_id: SourceMail(
                message_id=message_id, from_spam=(account_id, msg_key, folder_id) in spam,
            )
            for object_id, (message_id, account_id, msg_key, folder_id) in resolved.items()
        }

    async def open_mails(
        self, session: AsyncSession, scope: Scope, *, held_for: list[uuid.UUID] | None = None,
        now: datetime | None = None,
    ) -> list[OpenMail]:
        """
        Invitation mails of the caller's that still wait for them: a change
        or cancellation not applied (`pending_review`), an invitation that
        reached no calendar (`unlinked`), and one whose import the server
        refused (`imported`, its event carrying an unresolved write error).
        Only mails whose message is still live -- confirming one needs the
        message itself.

        Args:
            session: Active AsyncSession
            scope: The caller; only its mail accounts' mail counts
            held_for: Only the changes and cancellations not applied of
                these events
            now: Leaves out the rows whose own mail stopped waiting by this
                moment (`ends_at`); a row with none is always read

        Returns:
            One OpenMail per such intake row, with its write error for a
            refused import
        """
        if held_for is not None and not held_for:
            return []
        unresolved = (
            select(DavNotification.id)
            .where(
                DavNotification.object_id == CalendarIntake.object_id,
                DavNotification.reverted_at.is_(None),
            )
            .exists()
        )
        waiting: ColumnElement[bool] = (
            or_(
                CalendarIntake.status.in_(("pending_review", "unlinked")),
                and_(CalendarIntake.status == "imported", unresolved),
            )
            if held_for is None
            else and_(
                CalendarIntake.status == "pending_review", CalendarIntake.object_id.in_(held_for),
            )
        )
        intakes = (
            await session.execute(
                select(CalendarIntake)
                .where(
                    scope.account_filter(CalendarIntake.account_id),
                    CalendarIntake.method.in_(("REQUEST", "CANCEL")),
                    waiting,
                    or_(CalendarIntake.ends_at.is_(None), CalendarIntake.ends_at > now)
                    if now is not None else true(),
                )
                .order_by(CalendarIntake.created_at)
            )
        ).scalars().all()
        errors: dict[uuid.UUID, str | None] = {}
        refused = [i.object_id for i in intakes if i.status == "imported" and i.object_id]
        if refused:
            # Last write wins, as get_unresolved_errors() reads it.
            for object_id, error in (
                await session.execute(
                    select(DavNotification.object_id, DavNotification.error)
                    .where(
                        DavNotification.object_id.in_(refused),
                        DavNotification.reverted_at.is_(None),
                    )
                    .order_by(DavNotification.created_at)
                )
            ).tuples().all():
                if object_id is not None:
                    errors[object_id] = error
        live = await resolve_live_by_msg_keys(
            session, [(intake.account_id, intake.msg_key) for intake in intakes],
        )
        found: list[tuple[CalendarIntake, str | None, uuid.UUID, uuid.UUID]] = []
        for intake in intakes:
            message = live.get((intake.account_id, intake.msg_key))
            if message is not None:
                error = errors.get(intake.object_id) if intake.object_id else None
                found.append((intake, error, message.id, message.folder_id))
        if not found:
            return []
        senders = dict(
            (
                await session.execute(
                    select(Message.id, Message.from_addr).where(
                        Message.id.in_([message_id for _, _, message_id, _ in found]),
                    )
                )
            ).tuples().all()
        )
        spam = await _spam_mails(
            session, [(i.account_id, i.msg_key, folder_id) for i, _, _, folder_id in found],
        )
        return [
            OpenMail(
                intake=intake, message_id=message_id, from_addr=senders.get(message_id),
                from_spam=(intake.account_id, intake.msg_key, folder_id) in spam,
                error=error,
            )
            for intake, error, message_id, folder_id in found
        ]

    async def record_ends_at(self, ends: Mapping[uuid.UUID, datetime]) -> None:
        """Write `ends_at` onto intake rows written without it, by row id."""
        if not ends:
            return
        async with self._db.session() as session:
            await session.execute(
                update(CalendarIntake),
                [{"id": intake_id, "ends_at": at} for intake_id, at in ends.items()],
            )

    async def held_mails(
        self, session: AsyncSession, scope: Scope, object_ids: list[uuid.UUID],
    ) -> dict[uuid.UUID, list[reminders.HeldMail]]:
        """
        The organizer's changes and cancellations by mail held for the
        caller to confirm, per event: the open mails (open_mails()) of these
        events that did not come in as spam.

        Args:
            session: Active AsyncSession
            scope: The caller; only its mail accounts' mail counts
            object_ids: The events asked about

        Returns:
            object id -> its held mails; an event with none has no entry
        """
        held: dict[uuid.UUID, list[reminders.HeldMail]] = {}
        for mail in await self.open_mails(session, scope, held_for=object_ids):
            intake = mail.intake
            if mail.from_spam or intake.object_id is None:
                continue
            held.setdefault(intake.object_id, []).append(held_mail(intake))
        return held

    async def mail_key(
        self, scope: Scope, message_id: uuid.UUID,
    ) -> tuple[uuid.UUID, str]:
        """
        The durable (account_id, msg_key) of a mail the caller may name as
        an event's source.

        Args:
            scope: The caller; the mail must be in one of its accounts
            message_id: The mail, live or in the glacier

        Returns:
            (mail account id, msg_key)

        Raises:
            LookupError: no message has this id
            ScopeDenied: the message is in a mail account the caller does
                not own
        """
        async with self._db.session() as session:
            live = (
                await session.execute(
                    select(
                        Message.account_id, Message.message_id, Message.from_addr,
                        Message.subject, Message.received_at, Message.size_bytes,
                    ).where(Message.id == message_id, Message.expunged_at.is_(None))
                )
            ).one_or_none()
            glacier = None if live is not None else (
                await session.execute(
                    select(GlacierMessage.account_id, GlacierMessage.msg_key).where(
                        GlacierMessage.id == message_id, GlacierMessage.visible_at.is_not(None),
                    )
                )
            ).one_or_none()
        if live is not None:
            account_id = live.account_id
            msg_key = compute_msg_key(
                account_id=live.account_id, message_id_hdr=live.message_id,
                from_addr=live.from_addr, subject=live.subject,
                received_at=live.received_at, size_bytes=live.size_bytes,
            )
        elif glacier is not None:
            account_id, msg_key = glacier.account_id, glacier.msg_key
        else:
            raise LookupError(f"message {message_id} not found")
        scope.require_account(account_id)
        return account_id, msg_key

    async def link_source(
        self, session: AsyncSession, object_id: uuid.UUID, account_id: uuid.UUID, msg_key: str,
    ) -> None:
        """Record that an event was made from a mail (mail_key()'s answer),
        in the session of the create that made the event."""
        session.add(
            CalendarEventSource(object_id=object_id, account_id=account_id, msg_key=msg_key),
        )
        await session.flush()


class CalendarReplyRepository:
    """calendar_replies -- MailVerdict-owned, insert-only."""

    def __init__(self, db: DatabaseConnection) -> None:
        self._db = db

    async def create(
        self, *, object_id: uuid.UUID, recurrence_id: str | None,
        identity_id: uuid.UUID, partstat: str, outbox_id: uuid.UUID,
    ) -> CalendarReply:
        async with self._db.session() as session:
            reply = CalendarReply(
                object_id=object_id, recurrence_id=recurrence_id,
                identity_id=identity_id, partstat=partstat, outbox_id=outbox_id,
            )
            session.add(reply)
            await session.flush()
            await session.refresh(reply)
            return reply

    async def get_latest(
        self, object_id: uuid.UUID, recurrence_id: str | None,
    ) -> CalendarReply | None:
        """The last reply attempt for this instance, any identity -- an
        event has at most one attendee among this application's
        identities in the common case, so "any identity" and "the
        identity that RSVP'd" coincide."""
        async with self._db.session() as session:
            result = await session.execute(
                select(CalendarReply)
                .where(
                    CalendarReply.object_id == object_id,
                    CalendarReply.recurrence_id == recurrence_id,
                )
                .order_by(desc(CalendarReply.created_at))
                .limit(1)
            )
            return result.scalar_one_or_none()

    async def get_latest_for_objects(
        self, object_ids: list[uuid.UUID], session: AsyncSession | None = None,
    ) -> list[CalendarReply]:
        """The latest reply per (object_id, recurrence_id) across a whole
        batch of objects, in one query -- a month view otherwise calls
        get_latest() once per invited instance. Same "any identity"
        reasoning as get_latest() above."""
        if not object_ids:
            return []
        async with self._db.session_or(session) as session:
            result = await session.execute(
                select(CalendarReply)
                .distinct(CalendarReply.object_id, CalendarReply.recurrence_id)
                .where(CalendarReply.object_id.in_(object_ids))
                .order_by(
                    CalendarReply.object_id, CalendarReply.recurrence_id,
                    desc(CalendarReply.created_at),
                )
            )
            return list(result.scalars().all())


class CalendarLinksRevisionRepository:
    """The per-user optimistic-concurrency counter PUT /calendar/links checks."""

    def __init__(self, db: DatabaseConnection) -> None:
        self._db = db

    async def current(self, user_id: uuid.UUID) -> int:
        async with self._db.session() as session:
            revision: int | None = await session.scalar(
                select(CalendarLinksRevision.revision).where(
                    CalendarLinksRevision.user_id == user_id
                )
            )
            return revision or 0

    async def bump(self, session: AsyncSession, user_id: uuid.UUID) -> int:
        """Increment the user's counter as part of an already-open
        transaction -- callers pass their own session so this commits
        atomically with the calendar_prefs rows it is meant to guard."""
        row = await session.get(CalendarLinksRevision, user_id)
        if row is None:
            row = CalendarLinksRevision(user_id=user_id, revision=1)
            session.add(row)
        else:
            row.revision += 1
        await session.flush()
        new_revision: int = row.revision
        return new_revision
