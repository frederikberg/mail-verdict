"""
Calendar entries and contacts in pg tests, as PostIMAP mirrors them: the
sealed envelope and the readable columns are read out of the resource itself.

`mirror` seeds one; `mirrored_again` stands in for the round trip that parses
a write of the server's own. `dav_bodies` and `sent_drafts` read back what is
sealed. `written_here` is a row the server wrote and nobody has parsed yet.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.calendar import ical, vcard
from mail_verdict.database.models import DavCollection, DavObject, Outbox, OutboxAttachment
from mail_verdict.postimap.actions import create_object
from mail_verdict.seal.keys import unsealed
from tests.helpers.mail_rows import insert_row
from tests.helpers.sealed_pg import TEST_KEYS


def _parsed(data: str) -> dict[str, Any]:
    """What PostIMAP reads out of a resource, by `insert_row`'s names."""
    if "BEGIN:VCARD" in data:
        card = vcard.parse_contact(data, decode_photo=False)
        uid = next((ln[4:].strip() for ln in data.splitlines() if ln.startswith("UID:")), None)
        return {
            "uid": uid, "summary": card.summary or None, "emails": [e.email for e in card.emails],
            "component": "VCARD", "is_group": vcard.is_group(data),
        }
    master, exceptions = ical.parse_master_and_exceptions(data)
    unfolded = data.replace("\r\n ", "")
    return {
        "uid": master.uid, "summary": master.summary, "tz": master.tz,
        "organizer": master.organizer.email if master.organizer else None,
        "attendees": [
            {"email": a.email, "cn": a.cn, "partstat": a.partstat, "role": a.role, "rsvp": False}
            for a in master.attendees
        ],
        "component": "VEVENT", "dtstart": master.dtstart,
        # Only from an explicit DTEND, never from a DURATION.
        "dtend": master.dtend if "\nDTEND" in unfolded else None,
        "all_day": master.all_day, "is_recurring": master.is_recurring,
        "has_exceptions": bool(exceptions), "status": master.status.upper(),
        "sequence": master.sequence,
    }


async def mirror(
    session: AsyncSession, collection_id: uuid.UUID, data: str, **values: Any,
) -> uuid.UUID:
    """Seed one resource in a calendar or address book, as if it had come from
    the server; `values` overrides any column or part of the envelope."""
    object_id: uuid.UUID = values.pop("id", None) or uuid.uuid4()
    account_id = await session.scalar(
        select(DavCollection.account_id).where(DavCollection.id == collection_id)
    )
    row = {"etag": f'"{object_id.hex}"', **_parsed(data), **values}
    await insert_row(
        session, DavObject, id=object_id, account_id=account_id, collection_id=collection_id,
        data=data, **row,
    )
    return object_id


async def written_here(session: AsyncSession, collection_id: uuid.UUID, data: str) -> uuid.UUID:
    """A resource as the server's own create leaves it, before PostIMAP has
    read it: no envelope, no UID, no time."""
    account_id = await session.scalar(
        select(DavCollection.account_id).where(DavCollection.id == collection_id)
    )
    assert account_id is not None
    with unsealed(TEST_KEYS.ring_of_everything()):
        obj = await create_object(
            session, dav_account_id=account_id, collection_id=collection_id, data=data,
        )
    return obj.id


async def mirrored_again(session: AsyncSession, object_id: uuid.UUID) -> None:
    """Fill in what PostIMAP writes once a create or an edit has landed."""
    with unsealed(TEST_KEYS.ring_of_everything()):
        found = await session.execute(
            select(DavObject.account_id, DavObject.data).where(DavObject.id == object_id)
        )
        account_id, data = found.one()
    parts = _parsed(data)
    names = ("uid", "summary", "tz", "organizer", "attendees", "emails")
    envelope = {name: parts.pop(name, None) for name in names}
    key = TEST_KEYS.account_key(account_id)
    if envelope["uid"]:
        parts["uid_hash"] = key.blind_hash(envelope["uid"], "dav_object.uid")
    with unsealed(TEST_KEYS.ring_of_everything(), account_id):
        await session.execute(
            update(DavObject).where(DavObject.id == object_id)
            .values(envelope=envelope, etag=f'"{uuid.uuid4().hex}"', **parts)
            .execution_options(synchronize_session=False)
        )


async def dav_bodies(
    session: AsyncSession, collection_id: uuid.UUID,
) -> list[tuple[uuid.UUID, str, bool]]:
    """(id, body, deleted) of everything in a calendar or address book, by id."""
    with unsealed(TEST_KEYS.ring_of_everything()):
        rows = await session.execute(
            select(DavObject.id, DavObject.data, DavObject.deleted_at.is_not(None))
            .where(DavObject.collection_id == collection_id).order_by(DavObject.id)
        )
        return [(row[0], row[1], row[2]) for row in rows]


async def dav_body(session: AsyncSession, object_id: uuid.UUID) -> str:
    """The body one event or contact holds."""
    with unsealed(TEST_KEYS.ring_of_everything()):
        body: str = (
            await session.execute(select(DavObject.data).where(DavObject.id == object_id))
        ).scalar_one()
        return body


async def sent_drafts(
    session: AsyncSession, *, account_id: uuid.UUID | None = None, sender: str | None = None,
) -> list[dict[str, Any]]:
    """What a mail account, or an address, was told to send, oldest first."""
    query = select(Outbox.draft).order_by(Outbox.created_at)
    if account_id is not None:
        query = query.where(Outbox.account_id == account_id)
    with unsealed(TEST_KEYS.ring_of_everything()):
        drafts = list(await session.scalars(query))
    return [draft for draft in drafts if sender is None or draft["from"] == sender]


async def sent_files(
    session: AsyncSession, account_id: uuid.UUID,
) -> list[tuple[dict[str, Any], dict[str, Any], bytes]]:
    """(draft, file name and type, content) of every file a mail account was
    told to send."""
    with unsealed(TEST_KEYS.ring_of_everything()):
        rows = await session.execute(
            select(Outbox.draft, OutboxAttachment.meta, OutboxAttachment.data)
            .join(OutboxAttachment, OutboxAttachment.outbox_id == Outbox.id)
            .where(Outbox.account_id == account_id)
        )
        return [(row[0], row[1], row[2]) for row in rows]
