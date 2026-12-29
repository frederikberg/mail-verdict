"""The contact list kept in a person's search file: order, paging, filters,
groups, photos, and a contact saved a moment ago."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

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
                href=f"/{self.id}/", slug="book", display_name="Book",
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


async def test_contacts_are_paged_by_name_without_case_or_accents(
    migrated_db: DatabaseConnection,
) -> None:
    book = await _Book(migrated_db).make()
    ids = {name: await book.add(name) for name in ("zoe", "Äpfel", "Bob", "apple", "Zoë")}
    await book.add("The team", extra="KIND:group\r\n")

    first = await contacts.list_contacts(migrated_db, book.scope, [book.id], limit=2)
    second = await contacts.list_contacts(
        migrated_db, book.scope, [book.id], limit=2, after=first.last,
    )
    third = await contacts.list_contacts(
        migrated_db, book.scope, [book.id], limit=2, after=second.last,
    )

    assert first.ids == [ids["Äpfel"], ids["apple"]]
    assert second.ids[0] == ids["Bob"]
    assert {second.ids[1], *third.ids} == {ids["zoe"], ids["Zoë"]}
    assert (first.total, third.last, first.catching_up) == (5, None, False)
    assert not (await contacts.list_contacts(migrated_db, book.scope, [], limit=2)).ids


async def test_a_contact_is_found_by_name_address_category_and_group(
    migrated_db: DatabaseConnection,
) -> None:
    book = await _Book(migrated_db).make()
    joe = await book.add("Joë Smith", "Joe@Example.com", extra="CATEGORIES:Friends,Work\r\n")
    ann = await book.add("Ann", "ann@example.com", extra="CATEGORIES:Work\r\n")
    team = await book.add(
        "Team", extra="KIND:group\r\nMEMBER:urn:uuid:Ann\r\nMEMBER:urn:uuid:Bob\r\n",
    )

    async def found(**filters: object) -> list[uuid.UUID]:
        page = await contacts.list_contacts(
            migrated_db, book.scope, [book.id], limit=10, **filters,  # type: ignore[arg-type]
        )
        return page.ids

    assert await found(query="JOE s") == [joe]
    assert await found(query="ann@") == [ann]
    assert await found(category="Friends") == [joe]
    assert await found(uids=["Ann", "nobody"]) == [ann]
    with_address = await contacts.contacts_with(
        migrated_db, book.scope, [book.id], ["joe@example.COM", "x@example.com"],
    )
    assert with_address == {"joe@example.COM": [joe], "x@example.com": []}
    groups = await contacts.contact_groups(migrated_db, book.scope, [book.id])
    assert groups.categories == {"Friends": 1, "Work": 2}
    assert groups.cards == [(team, "Team", 2)]


async def test_a_contact_of_ours_is_listed_before_the_server_has_it(
    migrated_db: DatabaseConnection,
) -> None:
    """Its row has no envelope until PostIMAP carried it out and read it back."""
    book = await _Book(migrated_db).make()
    new = await book.add(
        "New One", "new@example.com", landed=False,
        extra="PHOTO;VALUE=uri:https://example.com/p.png\r\n",
    )
    page = await contacts.list_contacts(migrated_db, book.scope, [book.id], query="new", limit=5)
    assert page.ids == [new]
    (photo,) = await contacts.contact_photos(migrated_db, book.scope, [book.id])
    assert (photo.contact_id, photo.emails, photo.url) == (
        new, ["new@example.com"], "https://example.com/p.png",
    )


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
