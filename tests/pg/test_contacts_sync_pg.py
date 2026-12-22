"""
What a phone keeping the whole address book needs from the contact API:
paging that a deletion between two pages cannot shift, the list's size,
what changed and what was removed since a sync token, the contacts last
mailed with, whether a photo is still the one it holds, and structured
names and addresses -- against a real Postgres with PostIMAP's own schema
and triggers (`updated_at` is stamped by PostIMAP's trigger on every write).

The database is shared by the whole pg layer, so every request acts as a
user owning only what its own test seeded.
"""

from __future__ import annotations

import base64
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from mail_verdict.api.contacts import router as contacts_router
from mail_verdict.config.loader import reset_config
from mail_verdict.database.connection import DatabaseConnection
from tests.helpers.auth import act_as, user_scope

_TARGET = "mail_verdict.api.contacts.get_db_connection"


@dataclass
class Book:
    """One user's mail account, DAV account and address book, and a client
    acting as that user."""

    client: TestClient
    account_id: uuid.UUID
    dav_account_id: uuid.UUID
    addressbook_id: uuid.UUID
    own_address: str


async def _seed_book(db: DatabaseConnection) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, str]:
    """An inactive mail account with an identity, and an inactive DAV account
    with one address book -- PostIMAP leaves inactive accounts alone."""
    account_id, dav_account_id, addressbook_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    own = f"me-{uuid.uuid4().hex[:8]}@example.org"
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO accounts (id, name, imap_host, imap_port, imap_user, imap_password, "
                "is_active) VALUES (:id, :name, 'imap.example.com', 993, :user, "
                "'\\x00' || convert_to('pw', 'UTF8'), false)"
            ),
            {"id": account_id, "name": f"acct-{account_id}", "user": own},
        )
        await session.execute(
            text(
                "INSERT INTO identities (id, account_id, email, display_name, is_default) "
                "VALUES (:id, :account_id, :email, 'Me', true)"
            ),
            {"id": uuid.uuid4(), "account_id": account_id, "email": f"Alias.{own}"},
        )
        await session.execute(
            text(
                "INSERT INTO dav_accounts (id, name, url, username, password, is_active) "
                "VALUES (:id, :name, 'https://dav.example.com/', 'user@example.com', "
                "'\\x00' || convert_to('pw', 'UTF8'), false)"
            ),
            {"id": dav_account_id, "name": f"dav-{dav_account_id}"},
        )
        await session.execute(
            text(
                "INSERT INTO dav_collections (id, account_id, kind, slug, display_name) "
                "VALUES (:id, :account_id, 'addressbook', 'contacts', 'Contacts')"
            ),
            {"id": addressbook_id, "account_id": dav_account_id},
        )
        await session.commit()
    return account_id, dav_account_id, addressbook_id, own


def _book(db: DatabaseConnection) -> Iterator[Book]:
    app = FastAPI()
    app.include_router(contacts_router)
    with TestClient(app) as client:
        account_id, dav_account_id, addressbook_id, own = client.portal.call(_seed_book, db)
        act_as(app, user_scope(uuid.uuid4(), [account_id], [dav_account_id]))
        with patch(_TARGET, return_value=db):
            yield Book(client, account_id, dav_account_id, addressbook_id, own)


@pytest.fixture(autouse=True)
def config(monkeypatch: pytest.MonkeyPatch, postgres_url: str) -> Iterator[None]:
    """The configuration the changes feed reads its oldest token from."""
    monkeypatch.setenv("MAIL_VERDICT_DATABASE_URL", postgres_url)
    reset_config()
    yield
    reset_config()


@pytest.fixture()
def book(migrated_db: DatabaseConnection) -> Iterator[Book]:
    yield from _book(migrated_db)


@pytest.fixture()
def other_book(migrated_db: DatabaseConnection) -> Iterator[Book]:
    yield from _book(migrated_db)


async def _insert_contact(
    db: DatabaseConnection, book: Book, name: str, *, emails: tuple[str, ...] = (),
    updated_at: datetime | None = None,
) -> uuid.UUID:
    """A contact row as PostIMAP mirrors one, its parsed columns filled."""
    contact_id = uuid.uuid4()
    card = "BEGIN:VCARD\r\nVERSION:3.0\r\n" + f"UID:{contact_id}\r\nFN:{name}\r\n" + "".join(
        f"EMAIL:{address}\r\n" for address in emails
    ) + "END:VCARD\r\n"
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO dav_objects (id, account_id, collection_id, kind, data, uid, "
                "summary, emails, updated_at) VALUES (:id, :account, :book, 'addressbook', "
                ":data, :uid, :summary, CAST(:emails AS text[]), coalesce(:updated, now()))"
            ),
            {
                "id": contact_id, "account": book.dav_account_id, "book": book.addressbook_id,
                "data": card, "uid": str(contact_id), "summary": name,
                "emails": "{" + ",".join(emails) + "}", "updated": updated_at,
            },
        )
        await session.commit()
    return contact_id


async def _exchanged(
    db: DatabaseConnection, account_id: uuid.UUID, address: str, at: datetime,
) -> None:
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO correspondents (account_id, address, sent_count, received_count, "
                "last_received_at) VALUES (:account, :address, 0, 1, :at)"
            ),
            {"account": account_id, "address": address, "at": at},
        )
        await session.commit()


def _ids(contacts: list[dict[str, str]]) -> list[str]:
    return [contact["id"] for contact in contacts]


class TestPaging:
    def test_a_contact_deleted_between_two_pages_shifts_nothing(
        self, book: Book, migrated_db: DatabaseConnection,
    ) -> None:
        """Three contacts share one name, so a page boundary falls inside the
        tie; deleting the first page's rows before the second is read must
        not make the second skip anyone."""
        names = ["Ada", "Ada", "Ada", "Bea", "Cem", "Dov"]
        seeded = [book.client.portal.call(_insert_contact, migrated_db, book, n) for n in names]
        params = {"addressbook_id": str(book.addressbook_id), "limit": 2}

        first = book.client.get("/contacts", params=params).json()
        assert first["total"] == 6
        for contact_id in _ids(first["contacts"]):
            assert book.client.delete(f"/contacts/{contact_id}").status_code == 204

        rest: list[str] = []
        cursor = first["next_cursor"]
        while cursor:
            page = book.client.get("/contacts", params={**params, "cursor": cursor}).json()
            assert page["total"] is None and page["sync_token"] is None
            rest += _ids(page["contacts"])
            cursor = page["next_cursor"]
        assert sorted(_ids(first["contacts"]) + rest) == sorted(str(i) for i in seeded)
        assert len(rest) == 4

    def test_the_total_counts_what_the_filters_keep(
        self, book: Book, migrated_db: DatabaseConnection,
    ) -> None:
        for name in ("Ilse Kurz", "Ivo Lang", "Jan Maas"):
            book.client.portal.call(_insert_contact, migrated_db, book, name)
        listed = book.client.get(
            "/contacts", params={"addressbook_id": str(book.addressbook_id), "q": "i", "limit": 1},
        ).json()
        assert listed["total"] == 2
        assert len(listed["contacts"]) == 1


class TestChanges:
    def test_edits_additions_and_removals_since_the_token_come_back(
        self, book: Book, migrated_db: DatabaseConnection,
    ) -> None:
        an_hour_ago = datetime.now(UTC) - timedelta(hours=1)

        async def seed(name: str) -> uuid.UUID:
            return await _insert_contact(migrated_db, book, name, updated_at=an_hour_ago)

        untouched, edited, deleted = (
            book.client.portal.call(seed, name) for name in ("Untouched", "Edited", "Deleted")
        )
        token = book.client.get("/contacts", params={"limit": 1}).json()["sync_token"]

        assert book.client.patch(f"/contacts/{edited}", json={"title": "Editor"}).status_code == 200
        assert book.client.delete(f"/contacts/{deleted}").status_code == 204
        added = book.client.post(
            "/contacts",
            json={"addressbook_id": str(book.addressbook_id), "summary": "Added"},
        ).json()["id"]

        changes = book.client.get("/contacts/changes", params={"since": token})
        assert changes.status_code == 200, changes.text
        body = changes.json()
        changed = {c["id"]: c for c in body["changed"]}
        assert set(changed) == {str(edited), added}
        assert changed[str(edited)]["title"] == "Editor"
        assert body["removed"] == [str(deleted)]
        assert str(untouched) not in changes.text

        again = book.client.get("/contacts/changes", params={"since": body["sync_token"]})
        assert again.status_code == 200
        assert str(untouched) not in again.text

    def test_a_token_minted_over_other_accounts_is_answered_with_a_full_reread(
        self, book: Book, other_book: Book,
    ) -> None:
        token = other_book.client.get("/contacts", params={"limit": 1}).json()["sync_token"]
        assert other_book.client.get(
            "/contacts/changes", params={"since": token},
        ).status_code == 200
        assert book.client.get("/contacts/changes", params={"since": token}).status_code == 410

    def test_a_token_this_server_never_minted_is_refused(self, book: Book) -> None:
        for since in ("not-a-token", base64.urlsafe_b64encode(b'{"at": 5}').decode()):
            assert book.client.get(
                "/contacts/changes", params={"since": since},
            ).status_code == 400


class TestRecent:
    def test_ordered_by_the_last_exchange_and_limited_to_the_callers_mail(
        self, book: Book, other_book: Book, migrated_db: DatabaseConnection,
    ) -> None:
        tag = uuid.uuid4().hex[:8]
        lena, ben, stranger = (f"{n}-{tag}@example.org" for n in ("lena", "ben", "x"))
        call = book.client.portal.call
        lena_id = call(_insert_contact, migrated_db, book, "Lena", emails=(lena.upper(),))
        ben_id = call(_insert_contact, migrated_db, book, "Ben", emails=("old@example.org", ben))
        call(_insert_contact, migrated_db, book, "Myself", emails=(book.own_address,))
        call(_insert_contact, migrated_db, book, "Never mailed", emails=(stranger,))
        other_id = call(_insert_contact, migrated_db, other_book, "Theirs", emails=(lena,))

        call(_exchanged, migrated_db, book.account_id, lena, datetime(2026, 12, 1, tzinfo=UTC))
        call(_exchanged, migrated_db, book.account_id, ben, datetime(2026, 12, 10, tzinfo=UTC))
        call(_exchanged, migrated_db, book.account_id, book.own_address,
             datetime(2026, 12, 20, tzinfo=UTC))
        # Another user's mail with Lena, later than anything of the caller's.
        call(_exchanged, migrated_db, other_book.account_id, lena,
             datetime(2026, 12, 21, tzinfo=UTC))

        recent = book.client.get("/contacts/recent").json()["contacts"]
        assert _ids(recent) == [str(ben_id), str(lena_id)]
        assert recent[0]["last_exchanged_at"].startswith("2026-12-10")

        theirs = other_book.client.get("/contacts/recent").json()["contacts"]
        assert str(other_id) in _ids(theirs)
        assert not {str(ben_id), str(lena_id)} & set(_ids(theirs))


class TestPhotoFreshness:
    def test_the_version_follows_the_picture_and_answers_a_conditional_request(
        self, book: Book,
    ) -> None:
        def photo(payload: bytes) -> str:
            return "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff" + payload).decode()

        created = book.client.post(
            "/contacts",
            json={
                "addressbook_id": str(book.addressbook_id), "summary": "Pictured",
                "photo_data_url": photo(b"first"),
            },
        ).json()
        url, version = created["photo"]["url"], created["photo"]["version"]
        assert version

        fetched = book.client.get(url.removeprefix("/api"))
        assert fetched.status_code == 200
        assert fetched.headers["etag"] == f'"{version}"'
        unchanged = book.client.get(
            url.removeprefix("/api"), headers={"If-None-Match": fetched.headers["etag"]},
        )
        assert unchanged.status_code == 304

        replaced = book.client.patch(
            f"/contacts/{created['id']}", json={"photo_data_url": photo(b"second")},
        ).json()
        assert replaced["photo"]["version"] != version
        stale = book.client.get(
            url.removeprefix("/api"), headers={"If-None-Match": fetched.headers["etag"]},
        )
        assert stale.status_code == 200
        assert stale.content.endswith(b"second")


class TestStructuredFields:
    def test_a_contact_made_from_its_parts_reads_back_whole(self, book: Book) -> None:
        created = book.client.post(
            "/contacts",
            json={
                "addressbook_id": str(book.addressbook_id),
                "name": {"given": "Clara", "family": "Neumann"},
                "addresses": [{
                    "label": "home", "street": "Domplatz 2", "postal_code": "52062",
                    "city": "Aachen", "country": "Germany",
                }],
            },
        )
        assert created.status_code == 201, created.text
        body = book.client.get(f"/contacts/{created.json()['id']}").json()
        assert body["summary"] == "Clara Neumann"
        assert body["name"]["given"] == "Clara" and body["name"]["family"] == "Neumann"
        [address] = body["addresses"]
        assert address["text"] == "Domplatz 2, Aachen, 52062, Germany"
        assert (address["street"], address["postal_code"], address["city"]) == (
            "Domplatz 2", "52062", "Aachen",
        )

    def test_a_contact_with_nothing_to_show_is_refused(self, book: Book) -> None:
        refused = book.client.post(
            "/contacts",
            json={"addressbook_id": str(book.addressbook_id), "phones": [{"number": "123"}]},
        )
        assert refused.status_code == 422
