"""
What takes opening every contact's card is kept in the search file: how
contacts are grouped, who has a photo, where they work, and with whom mail was
last exchanged.
Each function takes the live address books to look in (`books`); a contact saved
a moment ago is in the answer. The list itself, its order and its search read
the rows (calendar/contact_repository.py): a phone keeps its first page for
good, so it may never be short.

`catching_up`: the file does not hold every contact yet. All of them raise
SearchUnavailable when no search process answers.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple

from mail_verdict.correspondents.index import own_addresses
from mail_verdict.processes.search import SearchUnavailable
from mail_verdict.search.client import ask_about_people

if TYPE_CHECKING:
    from mail_verdict.auth.scope import Scope
    from mail_verdict.database.connection import DatabaseConnection

_NAMES_SECONDS = 1.0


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
) -> tuple[list[ContactPhoto], bool]:
    """Every contact with a photo and an address, by name, and `catching_up`."""
    found = await ask_about_people(db, scope, "contact_photos", books=_texts(books))
    return [
        ContactPhoto(uuid.UUID(row["id"]), row["emails"], **row["photo"])
        for row in (found.answer["photos"] if found.answer else [])
    ], found.catching_up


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


async def contacts_of(
    db: DatabaseConnection, scope: Scope, books: Iterable[uuid.UUID], query: str,
) -> set[uuid.UUID]:
    """The contacts of an organization with `query` in its name; none while no
    search process answers, since their names are found without one."""
    try:
        found = await ask_about_people(
            db, scope, "contacts_of", own_changes=False, books=_texts(books), query=query,
        )
    except SearchUnavailable:
        return set()
    return {uuid.UUID(i) for i in found.answer["contacts"]} if found.answer else set()


async def contact_names(
    db: DatabaseConnection, scope: Scope, books: Iterable[uuid.UUID], addresses: Iterable[str],
) -> dict[str, str]:
    """What the contacts call these addresses, by address in lower case. A
    mail list asks this, so it never waits long and never fails: without a
    search process to answer at once, nobody is named."""
    try:
        async with asyncio.timeout(_NAMES_SECONDS):
            found = await ask_about_people(
                db, scope, "contact_names", own_changes=False, books=_texts(books),
                addresses=sorted(set(addresses)),
            )
    except SearchUnavailable, TimeoutError:
        return {}
    return dict(found.answer["names"]) if found.answer else {}


def _texts(ids: Iterable[uuid.UUID]) -> list[str]:
    return [str(i) for i in ids]
