"""
DAV account and calendar API endpoints, against a real database and a
real PostIMAP (which is what actually grants the dav_* writes these
routers issue).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.calendars import addressbooks_router, links_router
from mail_verdict.api.calendars import router as calendars_router
from mail_verdict.api.dav_accounts import router as dav_accounts_router
from mail_verdict.api.event_ring import EventRing
from mail_verdict.api.identities import router as identities_router
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, DavAccount, DavCollection, Identity
from mail_verdict.postimap.actions import force_reconnect_dav_account
from mail_verdict.settings.service import init_settings_service, reset_settings_service
from tests.helpers.auth import act_as_owner_of_everything
from tests.helpers.mail_rows import insert_row


@pytest.fixture()
def client(migrated_db: DatabaseConnection) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(dav_accounts_router)
    app.include_router(calendars_router)
    app.include_router(links_router)
    app.include_router(addressbooks_router)
    app.include_router(identities_router)
    act_as_owner_of_everything(app, migrated_db)
    with TestClient(app) as c:
        # api/calendars.py resolves a calendar's default reminder against
        # the global settings.calendar category -- the global settings
        # service singleton, same as embeddings.py and pipeline.py already
        # depend on, so it needs initializing here too.
        c.portal.call(init_settings_service, migrated_db)
        yield c
        c.portal.call(reset_settings_service)


_DAV_ACCOUNTS_TARGET = "mail_verdict.api.dav_accounts.get_db_connection"
_CALENDARS_TARGET = "mail_verdict.api.calendars.get_db_connection"
_CALENDARS_EVENT_RING_TARGET = "mail_verdict.api.calendars.get_event_ring"
_IDENTITIES_TARGET = "mail_verdict.api.identities.get_db_connection"


async def _seed_dav_account(session: AsyncSession) -> uuid.UUID:
    dav_account_id = uuid.uuid4()
    await insert_row(
        session, DavAccount, id=dav_account_id, name=f"dav-{dav_account_id}",
        url="https://dav.example.com/", username="user@example.com", password="pw",
    )
    return dav_account_id


async def _seed_mail_account_and_identity(
    session: AsyncSession, email: str,
) -> tuple[uuid.UUID, uuid.UUID]:
    account_id = uuid.uuid4()
    await insert_row(
        session, Account, id=account_id, name=f"acct-{account_id}", imap_host="imap.example.com",
        imap_port=993, imap_user="user@example.com", imap_password="pw",
    )
    identity_id = uuid.uuid4()
    await insert_row(session, Identity, id=identity_id, account_id=account_id, email=email)
    await session.flush()
    return account_id, identity_id


class TestDavAccounts:
    def test_create_and_list_dav_account(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        name = f"Nextcloud-{uuid.uuid4()}"
        with patch(_DAV_ACCOUNTS_TARGET, return_value=migrated_db):
            created = client.post(
                "/dav-accounts",
                json={
                    "name": name, "discovery_url": "https://cloud.example.org/dav/",
                    "username": "alice", "password": "an-app-password",
                },
            )
            assert created.status_code == 201, created.text
            body = created.json()
            assert body["name"] == name
            assert body["discovery_url"] == "https://cloud.example.org/dav/"
            assert body["collections"] == []

            listed = client.get("/dav-accounts")
        assert listed.status_code == 200
        assert any(a["id"] == body["id"] for a in listed.json())

    def test_update_and_delete_dav_account(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        with patch(_DAV_ACCOUNTS_TARGET, return_value=migrated_db):
            created = client.post(
                "/dav-accounts",
                json={
                    "name": "ToRename", "discovery_url": "https://cloud.example.org/dav/",
                    "username": "alice", "password": "pw",
                },
            )
            dav_account_id = created.json()["id"]

            updated = client.patch(f"/dav-accounts/{dav_account_id}", json={"is_active": False})
            assert updated.status_code == 200
            assert updated.json()["is_active"] is False

            deleted = client.delete(f"/dav-accounts/{dav_account_id}")
            assert deleted.status_code == 204

            gone = client.get(f"/dav-accounts/{dav_account_id}")
        assert gone.status_code == 404

    def test_get_unknown_dav_account_is_404(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        with patch(_DAV_ACCOUNTS_TARGET, return_value=migrated_db):
            resp = client.get(f"/dav-accounts/{uuid.uuid4()}")
        assert resp.status_code == 404

    def test_password_change_on_an_active_account_forces_reconnect(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """Correcting a wrong password on an already-running
        account has to actually reconnect PostIMAP to it -- the
        documented mail-side trap (api/accounts.py's own
        credentials_changed/was_active dance), not carried across to DAV
        accounts until this."""
        with patch(_DAV_ACCOUNTS_TARGET, return_value=migrated_db):
            created = client.post(
                "/dav-accounts",
                json={
                    "name": f"Nextcloud-{uuid.uuid4()}",
                    "discovery_url": "https://cloud.example.org/dav/",
                    "username": "alice", "password": "wrong-password",
                },
            )
            dav_account_id = created.json()["id"]
            assert created.json()["is_active"] is True

            with patch(
                "mail_verdict.api.dav_accounts.force_reconnect_dav_account",
                wraps=force_reconnect_dav_account,
            ) as spy:
                updated = client.patch(
                    f"/dav-accounts/{dav_account_id}", json={"password": "correct-password"},
                )
            assert updated.status_code == 200
            spy.assert_called_once()

            after = client.get(f"/dav-accounts/{dav_account_id}")
        assert after.status_code == 200
        # The bounce ends the account active again, not stuck off.
        assert after.json()["is_active"] is True

    def test_renaming_does_not_force_reconnect(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        with patch(_DAV_ACCOUNTS_TARGET, return_value=migrated_db):
            created = client.post(
                "/dav-accounts",
                json={
                    "name": f"Nextcloud-{uuid.uuid4()}",
                    "discovery_url": "https://cloud.example.org/dav/",
                    "username": "alice", "password": "pw",
                },
            )
            dav_account_id = created.json()["id"]

            with patch(
                "mail_verdict.api.dav_accounts.force_reconnect_dav_account",
                wraps=force_reconnect_dav_account,
            ) as spy:
                updated = client.patch(
                    f"/dav-accounts/{dav_account_id}", json={"name": "Renamed"},
                )
            assert updated.status_code == 200
        spy.assert_not_called()


class TestCalendars:
    def test_create_list_and_update_calendar(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        dav_account_id = client.portal.call(self._seed, migrated_db)

        with patch(_CALENDARS_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendars",
                json={
                    "dav_account_id": str(dav_account_id), "display_name": "Work",
                    "color": "#0082C9",
                },
            )
            assert created.status_code == 201, created.text
            calendar_id = created.json()["id"]
            assert created.json()["intake"] == "none"
            assert created.json()["is_visible"] is True
            assert created.json()["is_enabled"] is True

            listed = client.get("/calendars")
            assert any(c["id"] == calendar_id for c in listed.json())

            updated = client.patch(
                f"/calendars/{calendar_id}",
                json={"color_override": "#ff0000", "is_visible": False, "is_enabled": False},
            )
        assert updated.status_code == 200
        assert updated.json()["color_override"] == "#ff0000"
        assert updated.json()["is_visible"] is False
        assert updated.json()["is_enabled"] is False

    async def _seed(self, db: DatabaseConnection) -> uuid.UUID:
        async with db.session() as session:
            dav_account_id = await _seed_dav_account(session)
            await session.commit()
        return dav_account_id

    def test_a_prefs_only_update_announces_itself_over_the_event_stream(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """calendar_prefs is MailVerdict-owned, so unlike a rename (a write
        to PostIMAP's own dav_collections, already announced through
        postimap_events) nothing tells a second open browser a calendar's
        visibility just changed, unless this endpoint says so itself."""
        dav_account_id = client.portal.call(self._seed, migrated_db)
        event_ring = EventRing()

        with (
            patch(_CALENDARS_TARGET, return_value=migrated_db),
            patch(_CALENDARS_EVENT_RING_TARGET, return_value=event_ring),
        ):
            created = client.post(
                "/calendars",
                json={
                    "dav_account_id": str(dav_account_id), "display_name": "Work",
                    "color": "#0082C9",
                },
            )
            assert created.status_code == 201, created.text
            calendar_id = created.json()["id"]
            # replay_from(0, ...) reads as "gap too large" against a ring
            # whose oldest retained id is 1 -- nothing has been added for
            # this account yet, so a real baseline needs a seed event
            # first, the same way a real client's own baseline is always
            # an id it actually received rather than a bare 0.
            client.portal.call(event_ring.add, dav_account_id, "connected", {})
            seq_before = event_ring.get_latest_seq()

            updated = client.patch(
                f"/calendars/{calendar_id}", json={"is_visible": False},
            )
        assert updated.status_code == 200, updated.text

        new_events = client.portal.call(
            event_ring.replay_from, seq_before, {str(dav_account_id)},
        )
        matching = [e for e in new_events if e["event_type"] == "calendar.collection"]
        assert len(matching) == 1, (
            f"expected exactly one calendar.collection event, got {new_events!r}"
        )
        assert matching[0]["data"] == {
            "dav_account_id": str(dav_account_id), "calendar_id": calendar_id,
        }

    def test_delete_requires_confirmation(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        dav_account_id = client.portal.call(self._seed, migrated_db)
        with patch(_CALENDARS_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendars",
                json={"dav_account_id": str(dav_account_id), "display_name": "Delete me"},
            )
            calendar_id = created.json()["id"]

            without_confirm = client.delete(f"/calendars/{calendar_id}")
            assert without_confirm.status_code == 409

            with_confirm = client.delete(f"/calendars/{calendar_id}?confirm_event_count=0")
        assert with_confirm.status_code == 204

    def test_intake_requires_an_identity(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        dav_account_id = client.portal.call(self._seed, migrated_db)
        with patch(_CALENDARS_TARGET, return_value=migrated_db):
            created = client.post(
                "/calendars",
                json={"dav_account_id": str(dav_account_id), "display_name": "No identity"},
            )
            calendar_id = created.json()["id"]

            resp = client.patch(f"/calendars/{calendar_id}", json={"intake": "import_and_link"})
        assert resp.status_code == 400

    async def _seed_task_list(self, db: DatabaseConnection) -> uuid.UUID:
        """A to-do-only collection -- what PostIMAP reports for a
        Nextcloud task list: `supported_components` names VTODO and
        nothing else. Only PostIMAP's own sync ever writes this column,
        so a real one is seeded directly rather than through POST
        /calendars, which has no way to set it."""
        async with db.session() as session:
            dav_account_id = await _seed_dav_account(session)
            collection_id = uuid.uuid4()
            await insert_row(
                session, DavCollection, id=collection_id, account_id=dav_account_id,
                kind="calendar", slug="tasks", display_name="Tasks",
                supported_components="{VTODO}",
            )
            await session.commit()
        return collection_id

    def test_a_task_list_defaults_hidden_and_can_be_shown_deliberately(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        collection_id = client.portal.call(self._seed_task_list, migrated_db)
        with patch(_CALENDARS_TARGET, return_value=migrated_db):
            listed = client.get("/calendars")
            task_list = next(c for c in listed.json() if c["id"] == str(collection_id))
            assert task_list["supported_components"] == ["VTODO"]
            assert task_list["holds_events"] is False
            assert task_list["is_enabled"] is False

            shown = client.patch(f"/calendars/{collection_id}", json={"is_enabled": True})
        assert shown.status_code == 200, shown.text
        assert shown.json()["is_enabled"] is True

    def test_a_task_list_stays_hidden_when_a_prefs_row_exists_for_another_reason(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """A prefs row written for something else must not answer the
        question nobody asked it: only an explicit is_enabled decides,
        and a row that has never carried one falls back to whether the
        collection can hold an event at all."""
        collection_id = client.portal.call(self._seed_task_list, migrated_db)
        with patch(_CALENDARS_TARGET, return_value=migrated_db):
            unrelated = client.patch(f"/calendars/{collection_id}", json={"is_visible": False})
            assert unrelated.status_code == 200, unrelated.text
            assert unrelated.json()["is_enabled"] is False

            listed = client.get("/calendars")
            task_list = next(c for c in listed.json() if c["id"] == str(collection_id))
            assert task_list["is_enabled"] is False

            # An opt-in survives a later unrelated write to the same row.
            client.patch(f"/calendars/{collection_id}", json={"is_enabled": True})
            recoloured = client.patch(
                f"/calendars/{collection_id}", json={"color_override": "#ff0000"},
            )
        assert recoloured.json()["is_enabled"] is True


class TestAddressbooks:
    async def _seed(self, db: DatabaseConnection) -> uuid.UUID:
        async with db.session() as session:
            dav_account_id = await _seed_dav_account(session)
            await session.commit()
        return dav_account_id

    def test_create_and_list_addressbook(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        dav_account_id = client.portal.call(self._seed, migrated_db)

        with patch(_CALENDARS_TARGET, return_value=migrated_db):
            created = client.post(
                "/addressbooks",
                json={"dav_account_id": str(dav_account_id), "display_name": "Contacts"},
            )
            assert created.status_code == 201, created.text
            addressbook_id = created.json()["id"]
            assert created.json()["display_name"] == "Contacts"
            assert created.json()["total_count"] == 0

            listed = client.get("/addressbooks")
        assert any(a["id"] == addressbook_id for a in listed.json())

    def test_create_with_unknown_dav_account_is_404(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        with patch(_CALENDARS_TARGET, return_value=migrated_db):
            resp = client.post(
                "/addressbooks",
                json={"dav_account_id": str(uuid.uuid4()), "display_name": "Ghost"},
            )
        assert resp.status_code == 404


class TestCalendarLinks:
    async def _seed_identity(self, db: DatabaseConnection, email: str) -> uuid.UUID:
        async with db.session() as session:
            _account_id, identity_id = await _seed_mail_account_and_identity(session, email)
            await session.commit()
        return identity_id

    async def _seed_calendar(self, db: DatabaseConnection) -> uuid.UUID:
        async with db.session() as session:
            dav_account_id = await _seed_dav_account(session)
            collection_id = uuid.uuid4()
            await insert_row(
                session, DavCollection, id=collection_id, account_id=dav_account_id,
                kind="calendar", slug="work", display_name="Work",
            )
            await session.commit()
        return collection_id

    def test_get_reports_every_identity_even_unlinked(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        identity_id = client.portal.call(self._seed_identity, migrated_db, "freddy@work.example")
        with patch(_CALENDARS_TARGET, return_value=migrated_db):
            resp = client.get("/calendar/links")
        assert resp.status_code == 200
        body = resp.json()
        row = next(r for r in body["rows"] if r["identity_id"] == str(identity_id))
        assert row["calendar_ids"] == []
        assert row["receives_invitations_calendar_id"] is None

    def test_put_links_a_calendar_and_sets_intake(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        identity_id = client.portal.call(self._seed_identity, migrated_db, "freddy@work.example")
        calendar_id = client.portal.call(self._seed_calendar, migrated_db)

        with patch(_CALENDARS_TARGET, return_value=migrated_db):
            current = client.get("/calendar/links").json()
            put = client.put(
                "/calendar/links",
                json={
                    "base_revision": current["base_revision"],
                    "rows": [
                        {
                            "identity_id": str(identity_id),
                            "calendar_ids": [str(calendar_id)],
                            "receives_invitations_calendar_id": str(calendar_id),
                        },
                    ],
                },
            )
        assert put.status_code == 200, put.text
        row = next(r for r in put.json()["rows"] if r["identity_id"] == str(identity_id))
        assert row["calendar_ids"] == [str(calendar_id)]
        assert row["receives_invitations_calendar_id"] == str(calendar_id)
        assert put.json()["base_revision"] == current["base_revision"] + 1

        with patch(_CALENDARS_TARGET, return_value=migrated_db):
            calendars = client.get("/calendars").json()
        updated_calendar = next(c for c in calendars if c["id"] == str(calendar_id))
        assert updated_calendar["identity_id"] == str(identity_id)
        assert updated_calendar["intake"] == "import_and_link"

    def test_put_with_a_calendar_and_no_intake_choice_is_rejected(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        identity_id = client.portal.call(self._seed_identity, migrated_db, "freddy@work.example")
        calendar_id = client.portal.call(self._seed_calendar, migrated_db)
        with patch(_CALENDARS_TARGET, return_value=migrated_db):
            current = client.get("/calendar/links").json()
            put = client.put(
                "/calendar/links",
                json={
                    "base_revision": current["base_revision"],
                    "rows": [
                        {
                            "identity_id": str(identity_id),
                            "calendar_ids": [str(calendar_id)],
                            "receives_invitations_calendar_id": None,
                        },
                    ],
                },
            )
        assert put.status_code == 422

    def test_put_with_a_stale_base_revision_is_409(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        with patch(_CALENDARS_TARGET, return_value=migrated_db):
            put = client.put(
                "/calendar/links", json={"base_revision": 9999, "rows": []},
            )
        assert put.status_code == 409
