"""
Correspondents: harvested from mirrored mail by the periodic walk, offered
by the compose autocomplete -- against a real Postgres with PostIMAP's own
schema, so the harvest's SQL reads the columns as PostIMAP stores them.

The database is shared by the whole pg layer and the harvest reads every
folder in it, so every address below is unique to its test.
"""

from __future__ import annotations

import json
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
from mail_verdict.correspondents.index import harvest_once, suggest
from mail_verdict.database.connection import DatabaseConnection
from tests.helpers.auth import act_as, user_scope


def _tag() -> str:
    return uuid.uuid4().hex[:10]


async def _seed_account(db: DatabaseConnection, own_address: str) -> dict[str, uuid.UUID]:
    """An inactive account (PostIMAP leaves it alone) with INBOX, Sent and
    Junk, and an identity sending as `own_address`."""
    ids = {key: uuid.uuid4() for key in ("account", "inbox", "sent", "junk")}
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO accounts (id, name, imap_host, imap_port, imap_user, imap_password, "
                "is_active) VALUES (:id, :name, 'imap.example.com', 993, :user, "
                "'\\x00' || convert_to('pw', 'UTF8'), false)"
            ),
            {"id": ids["account"], "name": f"acct-{ids['account']}", "user": own_address},
        )
        for key, imap_name, special_use in (
            ("inbox", "INBOX", None), ("sent", "Sent", "sent"), ("junk", "Junk", "junk"),
        ):
            await session.execute(
                text(
                    "INSERT INTO folders (id, account_id, imap_name, special_use) "
                    "VALUES (:id, :account_id, :imap_name, :special_use)"
                ),
                {
                    "id": ids[key], "account_id": ids["account"], "imap_name": imap_name,
                    "special_use": special_use,
                },
            )
        await session.execute(
            text(
                "INSERT INTO identities (id, account_id, email, display_name, is_default) "
                "VALUES (:id, :account_id, :email, 'Me', true)"
            ),
            {"id": uuid.uuid4(), "account_id": ids["account"], "email": f"Alias.{own_address}"},
        )
    return ids


async def _message(
    db: DatabaseConnection, account_id: uuid.UUID, folder_id: uuid.UUID, uid: int, *,
    from_addr: str, to: list[str] | None = None, headers: dict[str, Any] | None = None,
) -> None:
    async with db.session() as session:
        await session.execute(
            text(
                "INSERT INTO messages (id, account_id, folder_id, imap_uid, thread_id, subject, "
                "from_addr, to_addrs, raw_headers, received_at) "
                "VALUES (:id, :account_id, :folder_id, :uid, :thread_id, 'Hello', :from_addr, "
                "CAST(:to AS jsonb), CAST(:headers AS jsonb), :at)"
            ),
            {
                "id": uuid.uuid4(), "account_id": account_id, "folder_id": folder_id,
                "uid": uid, "thread_id": uuid.uuid4(), "from_addr": from_addr,
                "to": json.dumps(to or []), "headers": json.dumps(headers or {}),
                "at": datetime(2026, 11, 20, 9, 0, tzinfo=UTC),
            },
        )


async def _harvest_all(db: DatabaseConnection) -> None:
    """Run ticks until the shared database's backlog is read."""
    while await harvest_once(db):
        pass


class TestHarvest:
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

        await _harvest_all(migrated_db)

        found = await suggest(
            migrated_db, user_scope(uuid.uuid4(), [account]), tag, exclude=[], limit=20,
        )
        assert [(s.address, s.name) for s in found] == [
            (f"anna-{tag}@example.com", f"Anna {tag}"),
            (f"ben-{tag}@example.com", f"Ben {tag}"),
        ]

    @pytest.mark.asyncio
    async def test_a_second_harvest_counts_only_new_mail(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        tag = _tag()
        ids = await _seed_account(migrated_db, f"me-{tag}@example.com")
        person = f"carla-{tag}@example.com"
        await _message(migrated_db, ids["account"], ids["inbox"], 1, from_addr=person)
        await _harvest_all(migrated_db)
        await _harvest_all(migrated_db)
        await _message(migrated_db, ids["account"], ids["inbox"], 2, from_addr=person)
        await _harvest_all(migrated_db)

        found = await suggest(
            migrated_db, user_scope(uuid.uuid4(), [ids["account"]]), tag, exclude=[], limit=5,
        )
        assert [(s.address, s.received_count) for s in found] == [(person, 2)]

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
        await _harvest_all(migrated_db)

        owner_reads = await suggest(
            migrated_db, user_scope(uuid.uuid4(), [theirs["account"]]), tag, exclude=[], limit=5,
        )
        assert [s.address for s in owner_reads] == [f"dora-{tag}@example.com"]
        assert await suggest(
            migrated_db, user_scope(uuid.uuid4(), [mine["account"]]), tag, exclude=[], limit=5,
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
            await _harvest_all(migrated_db)
            return ids

        assert client.portal is not None
        ids = client.portal.call(_setup)
        act_as(app, user_scope(uuid.uuid4(), [ids["account"]]))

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
