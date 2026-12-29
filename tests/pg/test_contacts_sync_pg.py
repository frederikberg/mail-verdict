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
from mail_verdict.auth.scope import Scope
from mail_verdict.calendar import contact_repository
from mail_verdict.config.loader import reset_config
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    DavAccount,
    DavCollection,
    Folder,
    Identity,
    Message,
)
from tests.helpers.auth import act_as, user_scope
from tests.helpers.dav_rows import mirror
from tests.helpers.mail_rows import insert_row
from tests.helpers.sealed_pg import TEST_KEYS

_TARGET = "mail_verdict.api.contacts.get_db_connection"


@dataclass
class Book:
    """One user's mail account, DAV account and address book."""

    app: FastAPI
    test_client: TestClient
    scope: Scope
    account_id: uuid.UUID
    dav_account_id: uuid.UUID
    addressbook_id: uuid.UUID
    own_address: str

    @property
    def client(self) -> TestClient:
        """The one client, acting as this user from now on."""
        act_as(self.app, self.scope)
        return self.test_client


async def _seed_book(
    db: DatabaseConnection, user_id: uuid.UUID,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, str]:
    """An inactive mail account with an identity, and an inactive DAV account
    with one address book -- PostIMAP leaves inactive accounts alone."""
    account_id, dav_account_id, addressbook_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    own = f"me-{uuid.uuid4().hex[:8]}@example.org"
    async with db.session() as session:
        await session.execute(
            text("INSERT INTO users (id, display_name, content_version) VALUES (:id, 'P', 1)"),
            {"id": user_id},
        )
        await insert_row(
            session, Account, id=account_id, key_holder_id=user_id, name=f"acct-{account_id}",
            imap_host="imap.example.com", imap_port=993, imap_user=own, imap_password="pw",
            is_active=False,
        )
        await insert_row(
            session, Identity, id=uuid.uuid4(), user_id=user_id, account_id=account_id,
            email=f"Alias.{own}", display_name="Me", is_default=True,
        )
        await insert_row(
            session, DavAccount, id=dav_account_id, key_holder_id=user_id,
            name=f"dav-{dav_account_id}",
            url="https://dav.example.com/", username="user@example.com", password="pw",
            is_active=False,
        )
        await insert_row(
            session, DavCollection, id=addressbook_id, account_id=dav_account_id,
            kind="addressbook", slug="contacts", display_name="Contacts",
        )
        await session.commit()
    return account_id, dav_account_id, addressbook_id, own


@pytest.fixture(autouse=True)
def config(monkeypatch: pytest.MonkeyPatch, tables_url: str) -> Iterator[None]:
    """The configuration the changes feed reads its oldest token from."""
    monkeypatch.setenv("MAIL_VERDICT_DATABASE_URL", tables_url)
    reset_config()
    yield
    reset_config()


@pytest.fixture()
def app_client(migrated_db: DatabaseConnection) -> Iterator[tuple[FastAPI, TestClient]]:
    """One app and one client for the whole test: a second client would run
    its own event loop over the same connection pool."""
    app = FastAPI()
    app.include_router(contacts_router)
    with TestClient(app) as client, patch(_TARGET, return_value=migrated_db):
        yield app, client


def _book(app_client: tuple[FastAPI, TestClient], db: DatabaseConnection) -> Book:
    app, client = app_client
    user_id = uuid.uuid4()
    account_id, dav_account_id, addressbook_id, own = client.portal.call(_seed_book, db, user_id)
    TEST_KEYS.vault_of(user_id)
    scope = user_scope(user_id, [account_id], [dav_account_id])
    return Book(app, client, scope, account_id, dav_account_id, addressbook_id, own)


@pytest.fixture()
def book(app_client: tuple[FastAPI, TestClient], migrated_db: DatabaseConnection) -> Book:
    return _book(app_client, migrated_db)


@pytest.fixture()
def other_book(app_client: tuple[FastAPI, TestClient], migrated_db: DatabaseConnection) -> Book:
    return _book(app_client, migrated_db)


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
        await mirror(
            session, book.addressbook_id, card, id=contact_id,
            updated_at=updated_at or datetime.now(UTC),
        )
        await session.commit()
    return contact_id


async def _exchanged(
    db: DatabaseConnection, account_id: uuid.UUID, address: str, at: datetime,
) -> None:
    """A message from this address arrived."""
    message_id, folder_id = uuid.uuid4(), uuid.uuid4()
    async with db.session() as session:
        await insert_row(
            session, Folder, id=folder_id, account_id=account_id, imap_name=f"F{folder_id}",
            initial_sync_done=True,
        )
        await insert_row(
            session, Message, id=message_id, account_id=account_id, folder_id=folder_id,
            imap_uid=1, thread_id=message_id, message_id=f"<{message_id}@example.org>",
            from_addr=address, received_at=at,
        )


def _ids(contacts: list[dict[str, str]]) -> list[str]:
    return [contact["id"] for contact in contacts]


def _synced(book: Book, held: set[str], token: str) -> tuple[set[str], str]:
    """What a phone keeping the address book holds after one changes call:
    the answer applied to what it held, or the whole list read again on a
    410. Returns the ids held and the next token."""
    answer = book.client.get("/contacts/changes", params={"since": token})
    if answer.status_code == 410:
        listed = book.client.post("/contacts/list", json={"limit": 200}).json()
        assert listed["next_cursor"] is None
        return set(_ids(listed["contacts"])), listed["sync_token"]
    assert answer.status_code == 200, answer.text
    body = answer.json()
    return (held | set(_ids(body["changed"]))) - {str(i) for i in body["removed"]}, body[
        "sync_token"
    ]


async def _set_book_deleted(db: DatabaseConnection, book_id: uuid.UUID, deleted: bool) -> None:
    """Tombstone an address book's own row, or clear it, as PostIMAP does
    when the book leaves the server's listing and when it comes back:
    neither stamps a card of it."""
    async with db.session() as session:
        await session.execute(
            text(
                "UPDATE dav_collections SET deleted_at = CASE WHEN :deleted THEN now() END "
                "WHERE id = :id"
            ),
            {"id": book_id, "deleted": deleted},
        )
        await session.commit()


class TestTheListKnowsNames:
    """Names and addresses are sealed, so the list is sorted and searched
    outside the database."""

    def test_a_contact_just_created_is_in_its_place_and_found_before_it_is_synced(
        self, book: Book, migrated_db: DatabaseConnection,
    ) -> None:
        for name in ("Anna", "zoe", "Bernd"):
            book.client.portal.call(_insert_contact, migrated_db, book, name)
        created = book.client.post("/contacts", json={
            "addressbook_id": str(book.addressbook_id), "summary": "\u00c9mile",
            "emails": [{"email": "Emile@example.net"}],
        })
        assert created.status_code == 201, created.text

        listed = book.client.post("/contacts/list").json()
        by_address = book.client.post("/contacts/list", json={"q": "emile@EXAMPLE"}).json()

        assert [c["summary"] for c in listed["contacts"]] == ["Anna", "Bernd", "\u00c9mile", "zoe"]
        assert (_ids(by_address["contacts"]), by_address["total"]) == ([created.json()["id"]], 1)

    def test_locking_somebody_drops_the_names_that_were_kept(
        self, book: Book, migrated_db: DatabaseConnection,
    ) -> None:
        contact_id = book.client.portal.call(_insert_contact, migrated_db, book, "Ada")
        assert _ids(book.client.post("/contacts/list").json()["contacts"]) == [str(contact_id)]
        assert contact_repository._entries

        user_id = book.scope.require_user()
        TEST_KEYS.lock(user_id)
        try:
            assert not contact_repository._entries
        finally:
            TEST_KEYS.unlock(user_id)
        assert _ids(book.client.post("/contacts/list").json()["contacts"]) == [str(contact_id)]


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

        first = book.client.post("/contacts/list", json=params).json()
        assert first["total"] == 6
        for contact_id in _ids(first["contacts"]):
            assert book.client.delete(f"/contacts/{contact_id}").status_code == 204

        rest: list[str] = []
        cursor = first["next_cursor"]
        while cursor:
            page = book.client.post("/contacts/list", json={**params, "cursor": cursor}).json()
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
        listed = book.client.post(
            "/contacts/list",
            json={"addressbook_id": str(book.addressbook_id), "q": "i", "limit": 1},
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
        token = book.client.post("/contacts/list", json={"limit": 1}).json()["sync_token"]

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
        token = other_book.client.post("/contacts/list", json={"limit": 1}).json()["sync_token"]
        assert other_book.client.get(
            "/contacts/changes", params={"since": token},
        ).status_code == 200
        assert book.client.get("/contacts/changes", params={"since": token}).status_code == 410

    def test_a_token_this_server_never_minted_is_refused(self, book: Book) -> None:
        for since in ("not-a-token", base64.urlsafe_b64encode(b'{"at": 5}').decode()):
            assert book.client.get(
                "/contacts/changes", params={"since": since},
            ).status_code == 400


class TestDeletedAddressBook:
    def test_its_contacts_leave_every_list_at_once_and_the_feed_removes_them(
        self, book: Book, migrated_db: DatabaseConnection,
    ) -> None:
        """PostIMAP tombstones a deleted address book's own row and leaves its
        cards' rows live until retention purges them: the book's contacts are
        gone from the list, its total, recent, search and the sender lookup
        the moment the book is, and the changes feed reports them removed."""
        tag = uuid.uuid4().hex[:8]
        gone_address, kept_address = f"gone-{tag}@example.org", f"kept-{tag}@example.org"
        an_hour_ago = datetime.now(UTC) - timedelta(hours=1)

        async def seed() -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
            other_book_id = uuid.uuid4()
            async with migrated_db.session() as session:
                await insert_row(
                    session, DavCollection, id=other_book_id, account_id=book.dav_account_id,
                    kind="addressbook", slug="family", display_name="Family",
                )
                await session.commit()
            kept = await _insert_contact(
                migrated_db, book, f"Kept {tag}", emails=(kept_address,), updated_at=an_hour_ago,
            )
            in_family = Book(
                book.app, book.test_client, book.scope, book.account_id, book.dav_account_id,
                other_book_id, book.own_address,
            )
            gone = await _insert_contact(
                migrated_db, in_family, f"Gone {tag}", emails=(gone_address,),
                updated_at=an_hour_ago,
            )
            await _exchanged(migrated_db, book.account_id, kept_address, an_hour_ago)
            await _exchanged(migrated_db, book.account_id, gone_address, an_hour_ago)
            return other_book_id, kept, gone

        async def delete_book(book_id: uuid.UUID) -> None:
            async with migrated_db.session() as session:
                await session.execute(
                    text("UPDATE dav_collections SET deleted_at = now() WHERE id = :id"),
                    {"id": book_id},
                )
                await session.commit()

        family_id, kept, gone = book.client.portal.call(seed)
        before = book.client.post("/contacts/list").json()
        assert set(_ids(before["contacts"])) == {str(kept), str(gone)}
        recent_before = _ids(book.client.get("/contacts/recent").json()["contacts"])
        assert set(recent_before) == {str(kept), str(gone)}
        found_before = book.client.post("/contacts/search", json={"q": tag}).json()
        assert {hit["contact_id"] for hit in found_before} == {str(kept), str(gone)}
        token = before["sync_token"]

        book.client.portal.call(delete_book, family_id)

        listed = book.client.post("/contacts/list").json()
        assert _ids(listed["contacts"]) == [str(kept)]
        assert listed["total"] == 1
        assert _ids(book.client.get("/contacts/recent").json()["contacts"]) == [str(kept)]
        hits = book.client.post("/contacts/search", json={"q": tag}).json()
        assert [hit["contact_id"] for hit in hits] == [str(kept)]
        resolved = book.client.post("/contacts/resolve", json={"email": gone_address})
        assert resolved.status_code == 200 and resolved.json() is None

        held, _ = _synced(book, {str(kept), str(gone)}, token)
        assert held == {str(kept)}

    def test_its_contacts_come_back_to_a_phone_when_it_reappears(
        self, book: Book, migrated_db: DatabaseConnection,
    ) -> None:
        """A server refusing the password lists no address books, PostIMAP
        tombstones them, and clears the tombstone once the listing works
        again; the cards are never written in between. A phone that synced
        while the book was gone gets its contacts back on its next sync."""
        an_hour_ago = datetime.now(UTC) - timedelta(hours=1)
        contact = str(book.client.portal.call(
            lambda: _insert_contact(migrated_db, book, "Returning", updated_at=an_hour_ago),
        ))
        listed = book.client.post("/contacts/list").json()
        held, token = set(_ids(listed["contacts"])), listed["sync_token"]
        assert held == {contact}

        book.client.portal.call(_set_book_deleted, migrated_db, book.addressbook_id, True)
        held, token = _synced(book, held, token)
        assert held == set()

        book.client.portal.call(_set_book_deleted, migrated_db, book.addressbook_id, False)
        held, token = _synced(book, held, token)
        assert held == {contact}
        held, _ = _synced(book, held, token)
        assert held == {contact}


class TestRecent:
    def test_ordered_by_the_last_exchange_and_limited_to_the_callers_mail(
        self, book: Book, other_book: Book, migrated_db: DatabaseConnection,
    ) -> None:
        tag = uuid.uuid4().hex[:8]
        lena, ben, stranger = (f"{n}-{tag}@example.org" for n in ("lena", "ben", "x"))
        def day(n: int) -> datetime:
            return datetime(2026, 12, n, tzinfo=UTC)

        async def seed() -> tuple[uuid.UUID, ...]:
            db = migrated_db
            ids = (
                await _insert_contact(db, book, "Lena", emails=(lena.upper(),)),
                await _insert_contact(db, book, "Ben", emails=("old@example.org", ben)),
                await _insert_contact(db, other_book, "Theirs", emails=(lena,)),
            )
            await _insert_contact(db, book, "Myself", emails=(book.own_address,))
            await _insert_contact(db, book, "Never mailed", emails=(stranger,))
            await _exchanged(db, book.account_id, lena, day(1))
            await _exchanged(db, book.account_id, ben, day(10))
            await _exchanged(db, book.account_id, book.own_address, day(20))
            # Another user's mail with Lena, later than anything of the caller's.
            await _exchanged(db, other_book.account_id, lena, day(21))
            return ids

        lena_id, ben_id, other_id = book.client.portal.call(seed)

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
            json={"addressbook_id": str(book.addressbook_id), "notes": "met at the bakery"},
        )
        assert refused.status_code == 422
        assert "phone number" in refused.json()["detail"]

    def test_a_phone_number_alone_is_a_contact(self, book: Book) -> None:
        created = book.client.post(
            "/contacts",
            json={
                "addressbook_id": str(book.addressbook_id),
                "phones": [{"number": "+49 151 2345678", "type": "cell"}],
            },
        )
        assert created.status_code == 201, created.text
        assert created.json()["summary"] == "+49 151 2345678"
        named = book.client.patch(
            f"/contacts/{created.json()['id']}",
            json={"name": {"given": "Lena", "family": "Kurz"}},
        )
        assert named.status_code == 200, named.text
        assert named.json()["summary"] == "Lena Kurz"
