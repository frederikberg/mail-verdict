"""
The contact list: sorted, paged, counted and searched over a person's search
file, since the database cannot read a name. Each function takes the live
address books to look in (`books`), whose cards the caller then loads by id;
a contact saved a moment ago is in the answer.

`catching_up` on an answer: the file does not hold every contact yet.
All of them raise SearchUnavailable when no search process answers.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple

from mail_verdict.correspondents.index import own_addresses
from mail_verdict.search.client import ask_about_people

if TYPE_CHECKING:
    from mail_verdict.auth.scope import Scope
    from mail_verdict.database.connection import DatabaseConnection

# A place in the list: how the name sorts, and the contact's id.
Place = tuple[str, uuid.UUID]


class ContactPage(NamedTuple):
    """One page of the list."""

    ids: list[uuid.UUID]
    # Without paging.
    total: int
    # Where the next page starts; None on the last one.
    last: Place | None
    catching_up: bool


class GroupCard(NamedTuple):
    """A card that lists contacts."""

    id: uuid.UUID
    name: str
    members: int


class ContactGroups(NamedTuple):
    """How contacts are grouped."""

    # Name to number of contacts.
    categories: dict[str, int]
    cards: list[GroupCard]
    catching_up: bool


class ContactPhoto(NamedTuple):
    """Where a contact's photo is: `kind`, `url` and `version` as
    `vcard.detect_photo` gives them, without the picture of an embedded one."""

    contact_id: uuid.UUID
    emails: list[str]
    kind: str
    url: str | None
    version: str | None


async def list_contacts(
    db: DatabaseConnection, scope: Scope, books: Iterable[uuid.UUID], *, query: str | None = None,
    uids: Sequence[str] | None = None, category: str | None = None, after: Place | None = None,
    limit: int,
) -> ContactPage:
    """
    One page of contacts by name, groups left out.

    Args:
        db: Database connection
        scope: Whose contacts
        books: The live address books to look in
        query: Part of a name or address
        uids: Only these, by the UID in the card: a group card's members
        category: Only contacts of this category
        after: `ContactPage.last` of the page before
        limit: Contacts on a page
    """
    found = await ask_about_people(
        db, scope, "contacts", books=_texts(books), query=query,
        uids=list(uids) if uids is not None else None, category=category,
        after=[after[0], str(after[1])] if after else None, limit=limit,
    )
    if found.answer is None:
        return ContactPage([], 0, None, found.catching_up)
    last = found.answer["last"]
    return ContactPage(
        [uuid.UUID(i) for i in found.answer["ids"]], found.answer["total"],
        (last[0], uuid.UUID(last[1])) if last else None, found.catching_up,
    )


async def contacts_with(
    db: DatabaseConnection, scope: Scope, books: Iterable[uuid.UUID], addresses: Sequence[str],
) -> dict[str, list[uuid.UUID]]:
    """For each address, as given, the contacts carrying it, by name."""
    found = await ask_about_people(
        db, scope, "contacts_with", books=_texts(books), addresses=list(addresses),
    )
    theirs = found.answer["contacts"] if found.answer else {}
    return {a: [uuid.UUID(i) for i in theirs.get(a, [])] for a in addresses}


async def contact_groups(
    db: DatabaseConnection, scope: Scope, books: Iterable[uuid.UUID],
) -> ContactGroups:
    """The categories contacts are in and the group cards, by name."""
    found = await ask_about_people(db, scope, "contact_groups", books=_texts(books))
    if found.answer is None:
        return ContactGroups({}, [], found.catching_up)
    return ContactGroups(
        dict(found.answer["categories"]),
        [GroupCard(uuid.UUID(i), name, count) for i, name, count in found.answer["cards"]],
        found.catching_up,
    )


async def contact_photos(
    db: DatabaseConnection, scope: Scope, books: Iterable[uuid.UUID],
) -> list[ContactPhoto]:
    """Every contact with a photo and an address, by name."""
    found = await ask_about_people(db, scope, "contact_photos", books=_texts(books))
    return [
        ContactPhoto(uuid.UUID(row["id"]), row["emails"], **row["photo"])
        for row in (found.answer["photos"] if found.answer else [])
    ]


async def recent_contacts(
    db: DatabaseConnection, scope: Scope, books: Iterable[uuid.UUID], *, limit: int,
) -> list[tuple[uuid.UUID, datetime]]:
    """The contacts mail was last exchanged with, by any address of theirs but
    the person's own, newest first, with when that was."""
    async with db.session() as session:
        own = await own_addresses(session, scope)
    found = await ask_about_people(
        db, scope, "recent_contacts", books=_texts(books), own=sorted(own), limit=limit,
    )
    return [
        (uuid.UUID(i), datetime.fromtimestamp(at, UTC))
        for i, at in (found.answer["contacts"] if found.answer else [])
    ]


def _texts(ids: Iterable[uuid.UUID]) -> list[str]:
    return [str(i) for i in ids]
