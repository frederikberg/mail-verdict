"""
Correspondents: kept in the search file from the mail it indexes, offered by
the compose autocomplete.

The database is shared by the whole pg layer and the owner's file holds all of
their mail, so every address below is unique to its test.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from mail_verdict.api.contacts import router as contacts_router
from mail_verdict.correspondents.index import suggest, written_to
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, Folder, Identity, Message
from mail_verdict.processes.search import set_search_client
from tests.helpers.auth import act_as, owner_scope
from tests.helpers.mail_rows import insert_row

pytestmark = pytest.mark.usefixtures("owner_keys")


def _tag() -> str:
    return uuid.uuid4().hex[:10]


async def _seed_account(db: DatabaseConnection, own_address: str) -> dict[str, uuid.UUID]:
    """An inactive account (PostIMAP leaves it alone) with INBOX, Sent and
    Junk, and an identity sending as `own_address`."""
    ids = {key: uuid.uuid4() for key in ("account", "inbox", "sent", "junk")}
    async with db.session() as session:
        await insert_row(
            session, Account, id=ids["account"], name=f"acct-{ids['account']}",
            imap_host="imap.example.com", imap_port=993, imap_user=own_address,
            imap_password="pw", is_active=False,
        )
        for key, imap_name, special_use in (
            ("inbox", "INBOX", None), ("sent", "Sent", "sent"), ("junk", "Junk", "junk"),
        ):
            await insert_row(
                session, Folder, id=ids[key], account_id=ids["account"], imap_name=imap_name,
                special_use=special_use,
            )
        await insert_row(
            session, Identity, id=uuid.uuid4(), account_id=ids["account"],
            email=f"Alias.{own_address}", display_name="Me", is_default=True,
        )
    return ids


async def _message(
    db: DatabaseConnection, account_id: uuid.UUID, folder_id: uuid.UUID, uid: int, *,
    from_addr: str, to: list[str] | None = None, headers: dict[str, Any] | None = None,
) -> None:
    async with db.session() as session:
        await insert_row(
            session, Message,
            id=uuid.uuid4(), account_id=account_id, folder_id=folder_id, imap_uid=uid,
            thread_id=uuid.uuid4(), message_id=f"<{uuid.uuid4()}@example.com>",
            subject="Hello", from_addr=from_addr,
            to_addrs=to or [], raw_headers=headers or {},
            received_at=datetime(2026, 11, 20, 9, 0, tzinfo=UTC),
        )


class TestCorrespondents:
    @pytest.mark.asyncio
    async def test_people_mailed_with_are_suggested_and_bulk_senders_are_not(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        tag = _tag()
        own = f"me-{tag}@example.com"
        ids = await _seed_account(migrated_db, own)
        account = ids["account"]
        await _message(
            migrated_db, account, ids["sent"], 1, from_addr=own,
            to=[f"anna-{tag}@example.com", f"alias.{own}"],
            headers={"to": f'"Anna {tag}" <anna-{tag}@example.com>, Me <alias.{own}>'},
        )
        await _message(
            migrated_db, account, ids["inbox"], 1, from_addr=f"Ben {tag} <ben-{tag}@example.com>",
        )
        await _message(
            migrated_db, account, ids["inbox"], 2, from_addr=f"News {tag} <news-{tag}@example.com>",
            headers={"list-unsubscribe": "<https://example.com/u>"},
        )
        await _message(
            migrated_db, account, ids["inbox"], 3, from_addr=f"noreply-{tag}@example.com",
        )
        await _message(migrated_db, account, ids["junk"], 1, from_addr=f"spam-{tag}@example.com")


        found = await suggest(
            migrated_db, owner_scope([account]), tag, exclude=[], limit=20,
        )
        assert [(s.address, s.name) for s in found] == [
            (f"anna-{tag}@example.com", f"Anna {tag}"),
            (f"ben-{tag}@example.com", f"Ben {tag}"),
        ]

    @pytest.mark.asyncio
    async def test_a_message_counts_once_wherever_it_moves_and_not_at_all_as_junk(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        tag = _tag()
        ids = await _seed_account(migrated_db, f"me-{tag}@example.com")
        scope = owner_scope([ids["account"]])
        person, spammer = f"carla-{tag}@example.com", f"spam-{tag}@example.com"
        await _message(migrated_db, ids["account"], ids["inbox"], 1, from_addr=person)
        await _message(migrated_db, ids["account"], ids["inbox"], 2, from_addr=spammer)

        async def counts() -> dict[str, int]:
            found = await suggest(migrated_db, scope, tag, exclude=[], limit=5)
            return {s.address: s.received_count for s in found}

        assert await counts() == {person: 1, spammer: 1}

        # What filing a message does; the search file hears of it.
        async with migrated_db.session() as session:
            for uid, folder in ((1, "sent"), (2, "junk")):
                await session.execute(
                    text(
                        "UPDATE messages SET folder_id = :to, imap_uid = NULL "
                        "WHERE account_id = :account AND imap_uid = :uid"
                    ),
                    {"to": ids[folder], "account": ids["account"], "uid": uid},
                )
        await _message(migrated_db, ids["account"], ids["inbox"], 3, from_addr=person)
        assert await counts() == {person: 2}

    @pytest.mark.asyncio
    async def test_only_mail_sent_makes_somebody_written_to(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        tag = _tag()
        own = f"me-{tag}@example.com"
        ids = await _seed_account(migrated_db, own)
        wrote, written = f"in-{tag}@example.com", f"out-{tag}@example.com"
        await _message(migrated_db, ids["account"], ids["inbox"], 1, from_addr=wrote)
        await _message(migrated_db, ids["account"], ids["sent"], 1, from_addr=own, to=[written])
        assert await written_to(
            migrated_db, owner_scope([ids["account"]]), [wrote, written, "x@example.com"],
        ) == {written}

        # Nobody to ask: unknown, so that the assistant asks the person.
        set_search_client(None)
        assert await written_to(migrated_db, owner_scope([ids["account"]]), [written]) == set()

    @pytest.mark.asyncio
    async def test_another_users_correspondents_stay_theirs(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        tag = _tag()
        mine = await _seed_account(migrated_db, f"me-{tag}@example.com")
        theirs = await _seed_account(migrated_db, f"them-{tag}@example.com")
        await _message(
            migrated_db, theirs["account"], theirs["inbox"], 1, from_addr=f"dora-{tag}@example.com",
        )

        owner_reads = await suggest(
            migrated_db, owner_scope([theirs["account"]]), tag, exclude=[], limit=5,
        )
        assert [s.address for s in owner_reads] == [f"dora-{tag}@example.com"]
        assert await suggest(
            migrated_db, owner_scope([mine["account"]]), tag, exclude=[], limit=5,
        ) == []


@pytest.fixture()
def app() -> FastAPI:
    app = FastAPI()
    app.include_router(contacts_router)
    return app


@pytest.fixture()
def client(app: FastAPI, migrated_db: DatabaseConnection) -> Iterator[TestClient]:
    with patch("mail_verdict.api.contacts.get_db_connection", return_value=migrated_db):
        with TestClient(app) as c:
            yield c


class TestSearchRoute:
    def test_recent_hits_come_only_when_asked(
        self, app: FastAPI, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        tag = _tag()

        async def _setup() -> dict[str, uuid.UUID]:
            ids = await _seed_account(migrated_db, f"me-{tag}@example.com")
            await _message(
                migrated_db, ids["account"], ids["inbox"], 1,
                from_addr=f"Erik {tag} <erik-{tag}@example.com>",
            )
            return ids

        assert client.portal is not None
        ids = client.portal.call(_setup)
        act_as(app, owner_scope([ids["account"]]))

        plain = client.get("/contacts/search", params={"q": tag})
        with_recent = client.get("/contacts/search", params={"q": tag, "recent": "true"})

        assert plain.status_code == 200
        assert plain.json() == []
        assert with_recent.status_code == 200
        (hit,) = with_recent.json()
        assert hit["source"] == "recent"
        assert hit["contact_id"] is None
        assert hit["email"] == f"erik-{tag}@example.com"
        assert hit["name"] == f"Erik {tag}"
        assert hit["last_exchanged_at"] is not None
