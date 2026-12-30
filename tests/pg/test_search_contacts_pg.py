"""What a person's search file knows of their contacts: groups, photos, and
with whom mail was exchanged, a contact saved a moment ago among them."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from mail_verdict.api import contacts as contacts_api
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    DavAccount,
    DavCollection,
    DavObject,
    Folder,
    Message,
)
from mail_verdict.processes.search import set_search_client
from mail_verdict.search import contacts
from tests.helpers.auth import owner_scope
from tests.helpers.mail_rows import insert_row

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("owner_keys")]


def _card(name: str, *emails: str, extra: str = "") -> str:
    lines = "".join(f"EMAIL:{email}\r\n" for email in emails)
    return (
        f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{name}\r\nFN:{name}\r\n{lines}{extra}END:VCARD\r\n"
    )


class _Book:
    def __init__(self, db: DatabaseConnection) -> None:
        self.db, self.account_id, self.id = db, uuid.uuid4(), uuid.uuid4()

    async def make(self) -> _Book:
        async with self.db.session() as session:
            await insert_row(
                session, DavAccount, id=self.account_id, name="Dav", is_active=False,
            )
            await insert_row(
                session, DavCollection, id=self.id, account_id=self.account_id, kind="addressbook",
                slug="book", display_name="Book",
            )
        return self

    async def add(self, name: str, *emails: str, extra: str = "", landed: bool = True) -> uuid.UUID:
        contact_id = uuid.uuid4()
        async with self.db.session() as session:
            await insert_row(
                session, DavObject, id=contact_id, account_id=self.account_id,
                collection_id=self.id, data=_card(name, *emails, extra=extra),
                kind="addressbook",
                **({"etag": "1", "uid": name, "summary": name, "emails": list(emails),
                    "is_group": "KIND:group" in extra} if landed else {"envelope": None}),
            )
        return contact_id

    @property
    def scope(self) -> Scope:
        return owner_scope(dav_account_ids=[self.account_id])


async def test_groups_are_counted_by_category_and_by_card(
    migrated_db: DatabaseConnection,
) -> None:
    book = await _Book(migrated_db).make()
    await book.add("Joe", "joe@example.com", extra="CATEGORIES:Friends,Work\r\n")
    await book.add("Ann", "ann@example.com", extra="CATEGORIES:Work\r\n")
    team = await book.add(
        "Team", extra="KIND:group\r\nMEMBER:urn:uuid:Ann\r\nMEMBER:urn:uuid:Bob\r\n",
    )

    groups = await contacts.contact_groups(migrated_db, book.scope, [book.id])

    assert (groups.categories, groups.catching_up) == ({"Friends": 1, "Work": 2}, False)
    assert groups.cards == [(team, "Team", 2)]
    assert not (await contacts.contact_groups(migrated_db, book.scope, [])).categories


async def test_a_photo_of_ours_is_known_before_the_server_has_it(
    migrated_db: DatabaseConnection,
) -> None:
    """Its row has no envelope until PostIMAP carried it out and read it back."""
    book = await _Book(migrated_db).make()
    new = await book.add(
        "New One", "new@example.com", landed=False,
        extra="PHOTO;VALUE=uri:https://example.com/p.png\r\n",
    )
    (photo,), _ = await contacts.contact_photos(migrated_db, book.scope, [book.id])
    assert (photo.contact_id, photo.emails, photo.url) == (
        new, ["new@example.com"], "https://example.com/p.png",
    )


async def test_a_card_nobody_can_read_does_not_keep_the_others_out(
    migrated_db: DatabaseConnection,
) -> None:
    book = await _Book(migrated_db).make()
    async with migrated_db.session() as session:
        await insert_row(
            session, DavObject, id=uuid.uuid4(), account_id=book.account_id,
            collection_id=book.id, kind="addressbook", data="no card at all", envelope=None,
        )
    await book.add("Joe", extra="CATEGORIES:Work\r\n")
    groups = await contacts.contact_groups(migrated_db, book.scope, [book.id])
    assert (groups.categories, groups.catching_up) == ({"Work": 1}, False)


async def test_recent_contacts_are_those_mail_was_exchanged_with(
    migrated_db: DatabaseConnection,
) -> None:
    book = await _Book(migrated_db).make()
    account_id, folder_id = uuid.uuid4(), uuid.uuid4()
    ann = await book.add("Ann", "old@example.com", "ann@example.com")
    bob = await book.add("Bob", "bob@example.com")
    await book.add("Silent", "silent@example.com")
    async with migrated_db.session() as session:
        await insert_row(
            session, Account, id=account_id, name="Mail", is_active=False,
            imap_user="me@example.com",
        )
        await insert_row(
            session, Folder, id=folder_id, account_id=account_id, imap_name="INBOX",
            special_use="inbox", initial_sync_done=True,
        )
        for day, sender in ((1, "Bob <BOB@example.com>"), (2, "ann@example.com")):
            await insert_row(
                session, Message, id=uuid.uuid4(), account_id=account_id, folder_id=folder_id,
                imap_uid=day, thread_id=uuid.uuid4(), message_id=f"<{uuid.uuid4()}@x>",
                from_addr=sender, received_at=datetime(2026, 1, day, tzinfo=UTC),
            )
    scope = owner_scope([account_id], [book.account_id])
    found = await contacts.recent_contacts(migrated_db, scope, [book.id], limit=5)
    assert found == [
        (ann, datetime(2026, 1, 2, tzinfo=UTC)), (bob, datetime(2026, 1, 1, tzinfo=UTC)),
    ]


async def test_without_search_processes_suggestions_offer_the_address_book(
    migrated_db: DatabaseConnection,
) -> None:
    book = await _Book(migrated_db).make()
    ann = await book.add("Ann", "ann@example.com")
    account_id = uuid.uuid4()
    async with migrated_db.session() as session:
        await insert_row(session, Account, id=account_id, name="Mail", is_active=False)
    set_search_client(None)

    with patch.object(contacts_api, "get_db_connection", return_value=migrated_db):
        hits = await contacts_api.search_contacts(
            "ann", scope=owner_scope([account_id], [book.account_id]), recent=True,
        )

    assert [(hit.contact_id, hit.email) for hit in hits] == [(ann, "ann@example.com")]


@pytest.mark.parametrize(
    ("route", "arguments"),
    [
        (contacts_api.list_recent_contacts, {"limit": 5}),
        (contacts_api.get_contact_groups, {"addressbook_id": None}),
        (contacts_api.get_photo_index, {"account_id": None}),
    ],
)
async def test_without_search_processes_what_only_they_know_is_unavailable(
    migrated_db: DatabaseConnection, route: Callable[..., Awaitable[object]],
    arguments: dict[str, Any],
) -> None:
    book = await _Book(migrated_db).make()
    set_search_client(None)

    with (
        patch.object(contacts_api, "get_db_connection", return_value=migrated_db),
        pytest.raises(HTTPException) as refused,
    ):
        await route(scope=book.scope, **arguments)

    assert (refused.value.status_code, refused.value.detail) == (503, "search_unavailable")


async def test_a_contact_is_found_by_its_organization_and_in_any_spelling(
    migrated_db: DatabaseConnection,
) -> None:
    book = await _Book(migrated_db).make()
    works = await book.add("Lena Fischer", extra="ORG:Müller\\; Söhne GmbH;Büro Süd\r\n")
    named = await book.add("Jonas Müller", "jm@example.com")
    await book.add("Ann", "ann@example.com", extra="ORG:Example\r\n")

    async def found(typed: str) -> set[uuid.UUID]:
        page = await contacts_api.list_contacts(q=typed, scope=book.scope)
        return {contact.id for contact in page.contacts}

    assert await found("mueller") == await found("MÜLLER") == {works, named}
    assert await found("soehne gmbh") == await found("büro") == {works}
    assert await found("zenith") == set()
