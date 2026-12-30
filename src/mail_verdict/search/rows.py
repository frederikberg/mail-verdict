"""Reading from the database what a person's search file is filled with."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, NamedTuple

from sqlalchemy import select, text

from mail_verdict.calendar import vcard
from mail_verdict.core.folder_roles import effective_role
from mail_verdict.correspondents.harvest import Sighting, sightings
from mail_verdict.database.envelope import Envelope
from mail_verdict.database.models import (
    AccountOwner,
    Attachment,
    DavAccountOwner,
    DavObject,
    Folder,
    FolderPrefs,
    GlacierAttachment,
    GlacierMessage,
    Message,
    MessageEmbedding,
)
from mail_verdict.search.fill import ContactEntry, MailEntry

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mail_verdict.postimap.journal import Position

logger = logging.getLogger(__name__)

# More of one message's text is not indexed: what follows is an attachment
# pasted in, not something written.
_BODY_CHARACTERS = 1_000_000
# What one batch brings into memory at most, unless a single message is larger.
_BATCH_BYTES = 16 * 1024 * 1024
# Mail here says nothing about whom the person writes with.
_NOT_EXCHANGED = frozenset({"drafts", "trash", "junk"})


class Placed(NamedTuple):
    """Where a message lies."""

    id: uuid.UUID
    folder_id: uuid.UUID
    is_seen: bool
    msg_key: bytes


async def accounts_of(
    session: AsyncSession, people: Collection[uuid.UUID],
) -> dict[uuid.UUID, tuple[uuid.UUID, bool]]:
    """The mail and DAV accounts of `people`: whose, and whether it is DAV."""
    rows = await session.execute(
        select(AccountOwner.account_id, AccountOwner.user_id, text("false"))
        .where(AccountOwner.user_id.in_(people))
        .union_all(
            select(DavAccountOwner.dav_account_id, DavAccountOwner.user_id, text("true"))
            .where(DavAccountOwner.user_id.in_(people))
        )
    )
    return {account: (user_id, is_dav) for account, user_id, is_dav in rows}


_FOLLOWED = text("""
    SELECT p.account_id FROM unnest(
        CAST(:accounts AS uuid[]), CAST(:xids AS bigint[]), CAST(:seqs AS bigint[])
    ) AS p (account_id, xid, seq)
    WHERE EXISTS (SELECT 1 FROM journal_after(p.account_id, p.xid, p.seq, 1))
""")


async def accounts_behind(
    session: AsyncSession, positions: Mapping[uuid.UUID, Position],
) -> list[uuid.UUID]:
    """Those accounts whose journal goes on after the position given."""
    return list(await session.scalars(_FOLLOWED, {
        "accounts": list(positions), "xids": [p.xid for p in positions.values()],
        "seqs": [p.seq for p in positions.values()],
    }))


async def is_first_sync_running(session: AsyncSession, account_id: uuid.UUID) -> bool:
    """Whether mail is arriving that the journal does not name yet."""
    return bool(await session.scalar(select(
        select(Folder.id).where(
            Folder.account_id == account_id, Folder.backfill_total.is_not(None),
            Folder.initial_sync_done.is_(False), Folder.deleted_at.is_(None),
        ).exists()
    )))


async def all_placed(session: AsyncSession, account_id: uuid.UUID) -> list[Placed]:
    """Every message of an account that exists, archived ones too, newest first."""
    rows = [
        *await session.execute(
            select(
                Message.id, Message.folder_id, Message.is_seen, Message.msg_key,
                Message.received_at,
            ).where(Message.account_id == account_id, Message.expunged_at.is_(None))
        ),
        *await session.execute(
            select(
                GlacierMessage.id, GlacierMessage.folder_id, GlacierMessage.is_seen,
                GlacierMessage.msg_key, GlacierMessage.received_at,
            ).where(GlacierMessage.account_id == account_id, GlacierMessage.visible_at.is_not(None))
        ),
    ]
    rows.sort(key=lambda r: r.received_at.timestamp() if r.received_at else 0.0, reverse=True)
    return [Placed(*row[:4]) for row in rows]


async def placed(session: AsyncSession, ids: Collection[uuid.UUID]) -> list[Placed]:
    """Those of these messages that exist."""
    rows = await session.execute(
        select(Message.id, Message.folder_id, Message.is_seen, Message.msg_key)
        .where(Message.id.in_(ids), Message.expunged_at.is_(None))
    )
    return [Placed(*row) for row in rows]


async def archived_under(
    session: AsyncSession, account_id: uuid.UUID, msg_keys: Collection[bytes],
) -> dict[uuid.UUID, bool]:
    """The archived copies of these messages, and whether each is shown."""
    rows = await session.execute(
        select(GlacierMessage.id, GlacierMessage.visible_at.is_not(None)).where(
            GlacierMessage.account_id == account_id, GlacierMessage.msg_key.in_(msg_keys),
        )
    )
    return {row[0]: row[1] for row in rows}


async def folder_roles(session: AsyncSession, account_id: uuid.UUID) -> dict[uuid.UUID, str | None]:
    """The role of each folder of an account."""
    rows = await session.execute(
        select(Folder.id, effective_role()).outerjoin(
            FolderPrefs, FolderPrefs.folder_id == Folder.id,
        ).where(Folder.account_id == account_id)
    )
    return {row[0]: row[1] for row in rows}


# How much a text takes up as stored, which says nothing about what is in it.
_STORED_SIZES = text("""
    SELECT id, pg_column_size(body_text) FROM messages
    WHERE id = ANY(:ids) AND body_text IS NOT NULL
    UNION ALL
    SELECT id, pg_column_size(body_text) FROM glacier_messages
    WHERE id = ANY(:ids) AND body_text IS NOT NULL
""")


async def in_batches(
    session: AsyncSession, ids: Sequence[uuid.UUID],
) -> list[list[uuid.UUID]]:
    """`ids` cut so that the texts of one batch fit in memory."""
    sizes: dict[uuid.UUID, int] = {
        row[0]: row[1] for row in await session.execute(_STORED_SIZES, {"ids": list(ids)})
    }
    batches: list[list[uuid.UUID]] = [[]]
    room = _BATCH_BYTES
    for message_id in ids:
        size = sizes.get(message_id, 0)
        if size > room and batches[-1]:
            batches.append([])
            room = _BATCH_BYTES
        batches[-1].append(message_id)
        room -= size
    return batches


async def file_names(
    session: AsyncSession, ids: Collection[uuid.UUID],
) -> dict[uuid.UUID, list[str]]:
    """The names of the files attached to these messages, archived ones too."""
    names: dict[uuid.UUID, list[str]] = {}
    for message_id, name in (
        (Attachment.message_id, Attachment.filename),
        (GlacierAttachment.glacier_message_id, GlacierAttachment.filename),
    ):
        for found, filename in await session.execute(
            select(message_id, name).where(message_id.in_(ids))
        ):
            if filename:
                names.setdefault(found, []).append(filename)
    return names


async def mail_entries(
    session: AsyncSession, account_id: uuid.UUID, ids: Collection[uuid.UUID], model: str,
) -> list[MailEntry]:
    """What is indexed of those of these messages that exist."""
    if not ids:
        return []
    roles = await folder_roles(session, account_id)
    files = await file_names(session, ids)
    entries = []
    for table, exists in (
        (Message, Message.expunged_at.is_(None)),
        (GlacierMessage, GlacierMessage.visible_at.is_not(None)),
    ):
        is_archived = table is GlacierMessage
        rows = (await session.execute(
            select(
                table.id, table.folder_id, table.msg_key, table.received_at, table.is_seen,
                table.envelope, table.body_text, table.raw_headers,
            ).where(table.account_id == account_id, table.id.in_(ids), exists)
        )).all()
        if not rows:
            continue
        found = await _vectors(
            session, account_id, model,
            MessageEmbedding.msg_key.in_([r.msg_key for r in rows]) if is_archived
            else MessageEmbedding.message_id.in_([r.id for r in rows]),
        )
        vectors = {row.msg_key if is_archived else row.message_id: row.embedding for row in found}
        for row in rows:
            envelope = Envelope.of(row.envelope)
            entries.append(MailEntry(
                id=row.id, account_id=account_id, folder_id=row.folder_id, msg_key=row.msg_key,
                received_at=row.received_at, is_seen=row.is_seen, is_archived=is_archived,
                subject=envelope.subject or "", sender=envelope.from_addr or "",
                recipients=" ".join([*envelope.to_addrs, *envelope.names.values()]),
                body="\n".join([
                    (row.body_text or "")[:_BODY_CHARACTERS], *files.get(row.id, ()),
                ]),
                vector=vectors.get(row.msg_key if is_archived else row.id),
                sightings=_sightings(
                    roles.get(row.folder_id), envelope, row.raw_headers, row.received_at,
                ),
            ))
    return entries


async def sightings_of(
    session: AsyncSession, account_id: uuid.UUID, ids: Collection[uuid.UUID],
) -> tuple[list[tuple[bytes, list[Sighting]]], list[bytes]]:
    """
    For messages that were moved: by their keys whom each was exchanged with,
    and the keys of those that turned out to be junk.
    """
    roles = await folder_roles(session, account_id)
    rows = (await session.execute(
        select(
            Message.msg_key, Message.folder_id, Message.envelope, Message.raw_headers,
            Message.received_at,
        ).where(Message.id.in_(ids), Message.expunged_at.is_(None))
    )).all()
    return (
        [
            (row.msg_key, _sightings(
                roles.get(row.folder_id), Envelope.of(row.envelope), row.raw_headers,
                row.received_at,
            )) for row in rows
        ],
        [row.msg_key for row in rows if roles.get(row.folder_id) == "junk"],
    )


def _sightings(
    role: str | None, envelope: Envelope, raw_headers: Any, at: datetime | None,
) -> list[Sighting]:
    if role in _NOT_EXCHANGED:
        return []
    return sightings(
        sent=role == "sent", from_addr=envelope.from_addr, to_addrs=envelope.to_addrs,
        cc_addrs=envelope.cc_addrs, bcc_addrs=envelope.bcc_addrs, raw_headers=raw_headers, at=at,
    )


async def _vectors(
    session: AsyncSession, account_id: uuid.UUID, model: str, which: Any,
) -> Sequence[Any]:
    return (await session.execute(
        select(MessageEmbedding.msg_key, MessageEmbedding.message_id, MessageEmbedding.embedding)
        .where(
            MessageEmbedding.account_id == account_id, MessageEmbedding.model == model,
            MessageEmbedding.status == "done", MessageEmbedding.embedding.is_not(None), which,
        )
    )).all()


async def vectors_under(
    session: AsyncSession, account_id: uuid.UUID, model: str, msg_keys: Collection[bytes],
) -> list[tuple[bytes, uuid.UUID | None, bytes]]:
    """The vectors of these messages: key, the message each is of (None for an
    archived one) and the vector."""
    found = await _vectors(session, account_id, model, MessageEmbedding.msg_key.in_(msg_keys))
    return [(row.msg_key, row.message_id, row.embedding) for row in found]


async def keys_with_vector(
    session: AsyncSession, account_id: uuid.UUID, model: str,
) -> list[tuple[bytes, uuid.UUID | None]]:
    """Every message of an account that has a vector of this model, newest
    first: its key, and the message it is of (None for an archived one)."""
    rows = await session.execute(
        select(MessageEmbedding.msg_key, MessageEmbedding.message_id).where(
            MessageEmbedding.account_id == account_id, MessageEmbedding.model == model,
            MessageEmbedding.status == "done", MessageEmbedding.embedding.is_not(None),
        ).order_by(MessageEmbedding.received_at.desc().nulls_last())
    )
    return [(row[0], row[1]) for row in rows]


async def all_contacts(
    session: AsyncSession, account_id: uuid.UUID,
) -> dict[uuid.UUID, datetime]:
    """Every contact of an account that exists, and when each last changed."""
    rows = await session.execute(
        select(DavObject.id, DavObject.updated_at).where(
            DavObject.account_id == account_id, DavObject.kind == "addressbook",
            DavObject.deleted_at.is_(None),
        )
    )
    return {row[0]: row[1] for row in rows}


async def contact_entries(
    session: AsyncSession, account_id: uuid.UUID, ids: Iterable[uuid.UUID],
) -> list[ContactEntry]:
    """What is indexed of those of these contacts that exist."""
    rows = await session.execute(
        select(
            DavObject.id, DavObject.collection_id, DavObject.envelope, DavObject.etag,
            DavObject.data, DavObject.updated_at,
        ).where(
            DavObject.account_id == account_id, DavObject.id.in_(list(ids)),
            DavObject.kind == "addressbook", DavObject.deleted_at.is_(None),
        )
    )
    return [
        ContactEntry(
            id=row.id, account_id=account_id, book_id=row.collection_id,
            updated_at=row.updated_at, **_card(row.data, row.envelope if row.etag else None),
        ) for row in rows
    ]


def _card(data: str, envelope: dict[str, Any] | None) -> dict[str, Any]:
    """`_parts_of`, or no more than the envelope says for a card nobody can
    read: one odd contact must not keep the others out."""
    try:
        return _parts_of(data, envelope)
    except Exception as exc:
        logger.warning("A contact's card could not be read", extra={"error": exc})
        known = envelope or {}
        return {
            "name": known.get("summary") or "", "emails": known.get("emails") or [],
            "is_group": False, "members": 0, "categories": [], "photo": None,
            "organization": "",
        }


def _parts_of(data: str, envelope: dict[str, Any] | None) -> dict[str, Any]:
    """A card's parts. `envelope` is what PostIMAP read from it, None while a
    change of ours has not come back yet: then the card itself is read."""
    if envelope is None or not envelope.get("summary"):
        parsed = vcard.parse_contact(data, decode_photo=False)
        envelope = {
            "summary": parsed.summary, "emails": [email.email for email in parsed.emails],
        }
    photo = vcard.detect_photo(data)
    is_group = vcard.is_group(data)
    return {
        "name": envelope.get("summary") or "",
        "emails": envelope.get("emails") or [], "is_group": is_group,
        "members": len(vcard.detect_group_members(data)) if is_group else 0,
        "categories": vcard.detect_categories(data),
        "organization": vcard.detect_organization(data),
        "photo": None if photo is None else {
            "kind": photo.kind, "version": photo.version,
            "url": None if photo.kind == "embedded" else photo.url,
        },
    }
