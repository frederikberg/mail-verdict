"""
Live updates: what PostIMAP changed, told to the clients that are connected.

An update says that something changed and never what it holds, so nobody's keys
are open here. One that nobody hears is not missed: a client that reconnects
asks again for what it shows. Whatever has to act on a change reads the journal
instead (background/journal.py).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import select

from mail_verdict.api.event_ring import EventRing
from mail_verdict.api.events import broadcast_resync
from mail_verdict.background.registry import Background
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import CalendarReply, DavCollection, DavObject, Outbox
from mail_verdict.postimap.listener import PostimapEvent


def register(background: Background) -> None:
    """Plug live updates in."""
    db, event_ring = background.services.db, background.services.event_ring
    if event_ring is None:
        return

    async def tell(event: PostimapEvent) -> None:
        await _tell(db, event_ring, event)

    async def resync() -> None:
        await broadcast_resync(db, event_ring)

    background.on_change(tell)
    background.on_reconnect(resync)


async def _tell(db: DatabaseConnection, event_ring: EventRing, event: PostimapEvent) -> None:
    """Forward one change to whoever may see it."""
    account = uuid.UUID(event.account_id)
    if event.type == "message":
        await _tell_message(event_ring, account, event)
    elif event.type == "folder":
        if event.op == "sync_complete":
            await event_ring.add(
                account, "folder.synced",
                {"folder_id": event.folder_id, "backfill": event.backfill},
            )
        else:
            await event_ring.add(account, "folder.changed", {"folder_id": event.folder_id})
    elif event.type == "account":
        await event_ring.add(account, "account.changed", {"id": event.id, "op": event.op})
    elif event.type == "outbox":
        await event_ring.add(account, "outbox.updated", await _outbox_event_payload(db, event))
    elif event.type == "notification":
        await event_ring.add(
            account, "notification.new", {"id": event.id, "account_id": event.account_id},
        )
    elif event.type == "dav_notification":
        await event_ring.add(account, "notification.new", {
            "id": event.id, "account_id": event.account_id, "dav_account_id": event.account_id,
        })
    elif event.type == "dav_account":
        await event_ring.add(account, "calendar.account", {"dav_account_id": event.account_id})
    elif event.type == "dav_collection":
        is_contacts = await _dav_collection_kind(db, event.id) == "addressbook"
        await event_ring.add(
            account, "contact.collection" if is_contacts else "calendar.collection",
            {
                "dav_account_id": event.account_id,
                "addressbook_id" if is_contacts else "calendar_id": event.id,
            },
        )
    elif event.type == "dav_object":
        await _tell_dav_object(db, event_ring, account, event)


async def _tell_message(event_ring: EventRing, account: uuid.UUID, event: PostimapEvent) -> None:
    data = {"id": event.id, "account_id": event.account_id, "folder_id": event.folder_id}
    if event.op == "insert":
        await event_ring.add(account, "mail.new", data)
    elif event.op == "delete":
        await event_ring.add(account, "mail.deleted", data)
    elif event.op == "update":
        updated: dict[str, Any] = {**data, "changed": list(event.changed)}
        if event.old_folder_id:
            # A move names both ends, so a client re-reads only the lists
            # showing either folder.
            updated["old_folder_id"] = event.old_folder_id
        await event_ring.add(account, "mail.updated", updated)


async def _tell_dav_object(
    db: DatabaseConnection, event_ring: EventRing, account: uuid.UUID, event: PostimapEvent,
) -> None:
    context = await _dav_object_event_context(db, event)
    data = {"id": event.id, "dav_account_id": event.account_id, "op": event.op}
    if context.kind == "addressbook":
        await event_ring.add(
            account, "contact.object", {**data, "addressbook_id": event.collection_id},
        )
        return
    await event_ring.add(account, "calendar.object", {
        **data, "calendar_id": event.collection_id,
        "dtstart": context.dtstart.isoformat() if context.dtstart else None,
        "dtend": context.dtend.isoformat() if context.dtend else None,
        "is_recurring": context.is_recurring,
    })


async def _outbox_event_payload(db: DatabaseConnection, event: PostimapEvent) -> dict[str, Any]:
    """
    Build the outbox.updated SSE payload, re-reading the row's current status/kind.

    The raw NOTIFY only names which columns changed, never their new values
    -- the UI's send/fail/dead toasts and the Sent-folder refresh all key
    off the current status, so it's re-read here rather than forwarded raw.

    itip="reply" marks a row calendar_events.py's respond_to_event inserted
    for an RSVP send -- calendar_replies.outbox_id is the one place that
    link is recorded. The UI reads this to refresh the invitation card and
    the calendar event instead of showing a mail send toast for a message
    the person never composed.

    Args:
        db: The initialized DatabaseConnection
        event: The parsed outbox PostimapEvent

    Returns:
        SSE payload with id and changed, plus status and kind when the row
        still exists (error_class too for a dead one), plus itip="reply" when
        it is an RSVP reply's own send
    """
    data: dict[str, Any] = {"id": event.id, "changed": list(event.changed)}
    try:
        outbox_id = uuid.UUID(event.id)
    except ValueError:
        return data

    async with db.session() as session:
        result = await session.execute(
            select(Outbox.status, Outbox.kind, Outbox.error_class).where(Outbox.id == outbox_id)
        )
        row = result.one_or_none()
        is_itip_reply = await session.scalar(
            select(CalendarReply.id).where(CalendarReply.outbox_id == outbox_id).limit(1)
        )
    if row is not None:
        data["status"] = row.status
        data["kind"] = row.kind
        if row.status == "dead":
            data["error_class"] = row.error_class
    if is_itip_reply is not None:
        data["itip"] = "reply"
    return data


async def _dav_collection_kind(db: DatabaseConnection, collection_id: str) -> str | None:
    """
    Whether a dav_collections row is a calendar or an address book --
    what tells a dav_collection/dav_object event apart as calendar.* or
    contact.* on the wire. None if the id doesn't parse or the row is
    already gone (a delete event's own collection can outlive the row it
    named, so a missing kind is not an error here).
    """
    try:
        collection_uuid = uuid.UUID(collection_id)
    except ValueError:
        return None

    async with db.session() as session:
        kind: str | None = await session.scalar(
            select(DavCollection.kind).where(DavCollection.id == collection_uuid)
        )
    return kind


class _DavObjectEventContext(NamedTuple):
    """What a dav_object event needs from the database to build its SSE payload."""

    kind: str | None
    dtstart: datetime | None
    dtend: datetime | None
    is_recurring: bool | None


async def _dav_object_event_context(
    db: DatabaseConnection, event: PostimapEvent,
) -> _DavObjectEventContext:
    """
    The collection kind (calendar vs. address book) plus, for a calendar
    object, its dtstart/dtend/is_recurring -- one round trip, joining the
    object onto its collection, rather than a second query for the object
    on top of _dav_collection_kind's.

    Every field is None when the collection id doesn't parse, the
    collection row is already gone (a delete event can outlive the
    collection it named, as in _dav_collection_kind), or the object row
    itself is gone (deleted and since purged) -- calendar.object then
    carries null for dtstart/dtend/is_recurring, and a listener falls back
    to treating the change as covering every month.
    """
    empty = _DavObjectEventContext(None, None, None, None)
    if not event.collection_id:
        return empty

    try:
        collection_uuid = uuid.UUID(event.collection_id)
        object_uuid = uuid.UUID(event.id)
    except ValueError:
        return empty

    async with db.session() as session:
        row = (
            await session.execute(
                select(
                    DavCollection.kind, DavObject.dtstart, DavObject.dtend,
                    DavObject.is_recurring,
                )
                .select_from(DavCollection)
                .outerjoin(
                    DavObject,
                    (DavObject.id == object_uuid)
                    & (DavObject.collection_id == DavCollection.id),
                )
                .where(DavCollection.id == collection_uuid)
            )
        ).one_or_none()

    if row is None:
        return empty
    return _DavObjectEventContext(
        row.kind, row.dtstart, row.dtend, row.is_recurring,
    )
