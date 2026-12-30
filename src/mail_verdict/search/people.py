"""How contacts are grouped, and the people mail was exchanged with, from one person's search
file."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from typing import Any

import apsw

from mail_verdict.search.file import marks, query
from mail_verdict.search.text import fold, place_of, spellings

# A contact in one of these address books that is not a group.
_LISTED = "book IN ({books}) AND NOT is_group"


def groups(connection: apsw.Connection, books: Sequence[uuid.UUID]) -> dict[str, Any]:
    """The categories in use with how many contacts are in each, and the group
    cards with how many contacts each lists, both by name."""
    values = [book.bytes for book in books]
    return {
        "categories": connection.execute(
            "SELECT value, count(DISTINCT contact.id) FROM contact, json_each(categories) "
            f"WHERE {_LISTED.format(books=marks(books))} GROUP BY value ORDER BY value", values,
        ).fetchall(),
        "cards": [
            [_id(row[0]), *row[1:]] for row in connection.execute(
                "SELECT id, name, members FROM contact "
                f"WHERE is_group AND book IN ({marks(books)}) ORDER BY sort, id", values,
            )
        ],
    }


def photos(connection: apsw.Connection, books: Sequence[uuid.UUID]) -> list[dict[str, Any]]:
    """The contacts that have a photo and an address: `id`, `emails`, `photo`."""
    return [
        {"id": _id(row[0]), "emails": json.loads(row[1]), "photo": json.loads(row[2])}
        for row in connection.execute(
            "SELECT id, emails, photo FROM contact WHERE photo IS NOT NULL AND emails <> '[]' "
            f"AND {_LISTED.format(books=marks(books))} ORDER BY sort, id",
            [book.bytes for book in books],
        )
    ]


def contacts_of(
    connection: apsw.Connection, books: Sequence[uuid.UUID], text: str,
) -> list[str]:
    """The contacts whose organization contains `text`, in any spelling."""
    return [
        _id(row[0]) for row in connection.execute(
            "SELECT id, organization FROM contact WHERE organization <> '' "
            f"AND {_LISTED.format(books=marks(books))}", [book.bytes for book in books],
        ) if place_of(text, row[1]) is not None
    ]


def names_of(
    connection: apsw.Connection, books: Sequence[uuid.UUID], addresses: Sequence[str],
) -> dict[str, str]:
    """What the contacts call these addresses, by address in lower case. Of
    two contacts with one address, the first by name is taken."""
    found: dict[str, str] = {}
    for email, name in connection.execute(
        "SELECT e.email, contact.name FROM contact_email e "
        "JOIN contact ON contact.id = e.contact "
        f"WHERE e.email IN ({marks(addresses)}) AND contact.name <> '' "
        f"AND {_LISTED.format(books=marks(books))} ORDER BY contact.sort, contact.id",
        (*(address.lower() for address in addresses), *(book.bytes for book in books)),
    ):
        found.setdefault(email, name)
    return found


def recent_contacts(
    connection: apsw.Connection, books: Sequence[uuid.UUID], accounts: Sequence[uuid.UUID],
    own: Sequence[str], limit: int,
) -> list[tuple[str, float]]:
    """The contacts mail was last exchanged with by any of their addresses but
    the person's own, newest first, with when that was."""
    return [
        (_id(row[0]), row[1]) for row in connection.execute(
            "SELECT contact.id, max(s.at) AS last FROM correspondent p "
            "JOIN sighting s ON s.correspondent = p.n "
            "JOIN contact_email e ON e.email = p.address JOIN contact ON contact.id = e.contact "
            f"WHERE p.account IN ({marks(accounts)}) AND p.address NOT IN ({marks(own)}) "
            f"AND s.at IS NOT NULL AND {_LISTED.format(books=marks(books))} "
            "GROUP BY contact.id ORDER BY last DESC, contact.id LIMIT ?",
            (
                *(a.bytes for a in accounts), *own, *(book.bytes for book in books), limit,
            ),
        )
    ]


def correspondents(
    connection: apsw.Connection, accounts: Sequence[uuid.UUID], text: str,
    exclude: Sequence[str], limit: int,
) -> list[list[Any]]:
    """
    The people mail was exchanged with whose address or name contains `text`:
    those where an address or a word of the name begins with it first, then
    those somebody wrote to, then by the last exchange.

    Returns:
        Address, name, how often written to, how often received from, and when
        last, best first
    """
    named: dict[str, list[str]] = {}
    numbers: dict[str, list[int]] = {}
    for n, address, name in connection.execute(
        f"SELECT n, address, name FROM correspondent WHERE account IN ({marks(accounts)}) "
        "ORDER BY coalesce(named_at, 0)", [a.bytes for a in accounts],
    ):
        if place_of(text, fold(address)) or (name and place_of(text, fold(name))):
            numbers.setdefault(address, []).append(n)
            named.setdefault(address, []).extend([name] if name else [])
    left_out = set(exclude)
    found = []
    for address, theirs in numbers.items():
        if address in left_out:
            continue
        sent, received, last = query(
            connection,
            "SELECT count(*) FILTER (WHERE sent), count(*) FILTER (WHERE NOT sent), max(at) "
            f"FROM sighting WHERE correspondent IN ({marks(theirs)})", theirs,
        ).fetchone()
        if sent or received:
            names = named[address]
            begins = any(
                fold(address).startswith(typed)
                or any(f" {typed}" in f" {fold(name)}" for name in names)
                for typed, _ in spellings(text)
            )
            found.append((begins, sent > 0, last or 0, [
                address, names[-1] if names else None, sent, received, last,
            ]))
    found.sort(key=lambda row: row[:3], reverse=True)
    return [row[3] for row in found[:limit]]


def written_to(
    connection: apsw.Connection, accounts: Sequence[uuid.UUID], addresses: Sequence[str],
) -> list[str]:
    """Those of `addresses`, lower-case, that mail was ever sent to."""
    return [
        row[0] for row in connection.execute(
            f"SELECT DISTINCT address FROM correspondent WHERE account IN ({marks(accounts)}) "
            f"AND address IN ({marks(addresses)}) AND EXISTS "
            "(SELECT 1 FROM sighting WHERE correspondent = n AND sent)",
            (*(a.bytes for a in accounts), *addresses),
        )
    ]


def _id(raw: bytes) -> str:
    return str(uuid.UUID(bytes=raw))
