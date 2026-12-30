"""
A message is sent once, however many times the request that sends it
arrives: a repeated POST /outbox carrying the same idempotency_key
collapses onto the first one, and a draft already on its way out cannot
be sent a second time. Both hold against a real database, through the
same endpoint the composer calls, whatever the client did or failed to do.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.outbox import router as outbox_router
from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, Folder, Message, Outbox, PendingSend
from mail_verdict.outbox.pending import clear_taken_back_once
from mail_verdict.settings.service import init_settings_service, reset_settings_service
from tests.helpers.auth import act_as_owner_of_everything
from tests.helpers.mail_rows import insert_row

# Functions of the server are called with no request that would open content.
pytestmark = pytest.mark.usefixtures("owner_keys")

_OUTBOX_TARGET = "mail_verdict.api.outbox.get_db_connection"


@pytest.fixture()
def client(migrated_db: DatabaseConnection) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(outbox_router)
    act_as_owner_of_everything(app, migrated_db)
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _reset_settings_after() -> Iterator[None]:
    yield
    reset_settings_service()


async def _seed_account_with_draft(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID]:
    """An inactive account -- PostIMAP never picks up an inactive account's
    outbox, so every row these tests write stays exactly as written -- with
    one draft in its Drafts folder to send from."""
    account_id = uuid.uuid4()
    drafts_id = uuid.uuid4()
    draft_id = uuid.uuid4()
    await insert_row(
        session, Account, id=account_id, name=f"acct-{account_id}", imap_host="imap.example.com",
        imap_port=993, imap_user="user@example.com", imap_password="pw", is_active=False,
    )
    await insert_row(
        session, Folder, id=drafts_id, account_id=account_id, imap_name="Drafts",
        special_use="drafts",
    )
    await insert_row(
        session, Message,
        id=draft_id, account_id=account_id, folder_id=drafts_id, imap_uid=1,
        thread_id=uuid.uuid4(), message_id=f"<{draft_id}@example.com>",
        subject="A draft", is_draft=True, received_at=datetime.now(timezone.utc),
    )
    return account_id, draft_id


async def _setup(
    migrated_db: DatabaseConnection, undo_send_seconds: float,
) -> tuple[uuid.UUID, uuid.UUID]:
    async with migrated_db.session() as session:
        ids = await _seed_account_with_draft(session)
        await session.commit()
    settings_service = await init_settings_service(migrated_db)
    await settings_service.update_for_user(
        "outbox", OWNER_USER_ID, {"undo_send_seconds": undo_send_seconds}, is_admin=True,
    )
    return ids


async def _count_sends(migrated_db: DatabaseConnection, account_id: uuid.UUID) -> int:
    """Every send this account has anywhere: still inside its undo window,
    or already handed to PostIMAP."""
    async with migrated_db.session() as session:
        staged = await session.scalar(
            select(func.count()).select_from(PendingSend).where(
                PendingSend.account_id == account_id, PendingSend.cancelled_at.is_(None),
            )
        )
        queued = await session.scalar(
            select(func.count()).select_from(Outbox).where(
                Outbox.account_id == account_id, Outbox.kind == "send",
            )
        )
    return int(staged or 0) + int(queued or 0)


def _send_body(account_id: uuid.UUID, **extra: object) -> dict[str, object]:
    return {
        "account_id": str(account_id), "kind": "send",
        "to": ["them@example.com"], "subject": "Once only", "body_text": "hi", **extra,
    }


class TestRepeatedRequestCollapses:
    @pytest.mark.parametrize("undo_send_seconds", [30.0, 0.0])
    def test_the_same_idempotency_key_twice_creates_one_send(
        self, client: TestClient, migrated_db: DatabaseConnection, undo_send_seconds: float,
    ) -> None:
        """Staged for an undo window or handed straight to PostIMAP, the
        second request returns the first one's row rather than a new one."""
        account_id, _draft_id = client.portal.call(_setup, migrated_db, undo_send_seconds)
        key = str(uuid.uuid4())
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            first = client.post("/outbox", json=_send_body(account_id, idempotency_key=key))
            second = client.post("/outbox", json=_send_body(account_id, idempotency_key=key))

        assert first.status_code == 201, first.text
        assert second.status_code == 201, second.text
        assert second.json()["id"] == first.json()["id"]
        assert client.portal.call(_count_sends, migrated_db, account_id) == 1

    def test_different_keys_are_different_sends(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """The key is what identifies a repeat -- two distinct messages with
        identical content are still two messages."""
        account_id, _draft_id = client.portal.call(_setup, migrated_db, 30.0)
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            for _ in range(2):
                resp = client.post(
                    "/outbox", json=_send_body(account_id, idempotency_key=str(uuid.uuid4())),
                )
                assert resp.status_code == 201, resp.text

        assert client.portal.call(_count_sends, migrated_db, account_id) == 2

    def test_a_key_reused_for_a_different_kind_is_refused(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """A draft save and a send are never the same request -- collapsing
        a send onto an earlier draft save would silently not send it."""
        account_id, _draft_id = client.portal.call(_setup, migrated_db, 30.0)
        key = str(uuid.uuid4())
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            draft = client.post(
                "/outbox", json={**_send_body(account_id, idempotency_key=key), "kind": "draft"},
            )
            send = client.post("/outbox", json=_send_body(account_id, idempotency_key=key))

        assert draft.status_code == 201, draft.text
        assert send.status_code == 409, send.text
        assert client.portal.call(_count_sends, migrated_db, account_id) == 0


async def _outbox(
    migrated_db: DatabaseConnection, outbox_id: str, assignments: str,
) -> None:
    """What PostIMAP writes on a row it is done with."""
    async with migrated_db.session() as session:
        await session.execute(
            text(f"UPDATE outbox SET {assignments} WHERE id = :id"), {"id": outbox_id},
        )
        await session.commit()


class TestARepeatSaysWhetherItIsTheSameMail:
    """The answer to a first request was lost, the person changed the mail and
    sent it again under the same key: only the first version is anywhere."""

    @pytest.mark.parametrize("undo_send_seconds", [30.0, 0.0])
    @pytest.mark.parametrize("change", [
        {"subject": "Once only!"}, {"body_text": "hi, and one more thing"},
        {"to": ["them@example.com", "her@example.com"]}, {"cc": ["boss@example.com"]},
        {"body_html": "<p><b>hi</b></p>"},
    ])
    def test_a_changed_mail_is_told_apart_and_not_sent(
        self, client: TestClient, migrated_db: DatabaseConnection, undo_send_seconds: float,
        change: dict[str, object],
    ) -> None:
        account_id, draft_id = client.portal.call(_setup, migrated_db, undo_send_seconds)
        body = _send_body(account_id, idempotency_key=str(uuid.uuid4()))
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            first = client.post("/outbox", json=body)
            # What was not typed may differ: the draft it came from was saved meanwhile.
            same = client.post("/outbox", json={**body, "replaces_message_id": str(draft_id)})
            changed = client.post("/outbox", json={**body, **change})

        assert [r.status_code for r in (first, same, changed)] == [201, 201, 201]
        assert [r.json()["repeated"] for r in (first, same, changed)] == [
            None, "same", "different",
        ]
        assert changed.json()["id"] == first.json()["id"]
        assert changed.json()["subject"] == "Once only"
        assert client.portal.call(_count_sends, migrated_db, account_id) == 1

    def test_a_changed_file_is_told_apart(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """A picture inside the text gets another name each time, which is no change."""
        account_id, _ = client.portal.call(_setup, migrated_db, 0.0)
        key = str(uuid.uuid4())

        def post(content: bytes, picture: str) -> str | None:
            body = _send_body(
                account_id, idempotency_key=key, body_html=f'<p><img src="cid:{picture}"></p>',
                inline_attachment_content_ids=[None, picture],
            )
            with patch(_OUTBOX_TARGET, return_value=migrated_db):
                answer = client.post("/outbox", data={"data": json.dumps(body)}, files=[
                    ("attachments", ("a.txt", content, "text/plain")),
                    ("attachments", ("p.png", b"png", "image/png")),
                ])
            assert answer.status_code == 201, answer.text
            repeated: str | None = answer.json()["repeated"]
            return repeated

        assert [post(b"one", "a"), post(b"one", "b"), post(b"two", "c")] == [
            None, "same", "different",
        ]

    def test_long_after_it_was_sent_and_its_content_is_gone(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        account_id, _ = client.portal.call(_setup, migrated_db, 0.0)
        body = _send_body(account_id, idempotency_key=str(uuid.uuid4()))
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            first = client.post("/outbox", json=body).json()
            client.portal.call(
                _outbox, migrated_db, first["id"],
                "status = 'sent', draft = NULL, cleared_at = now()",
            )
            same = client.post("/outbox", json=body)
            changed = client.post("/outbox", json={**body, "subject": "Later"})
            listed = client.get("/outbox", params={"account_id": str(account_id)})

        assert (same.json()["status"], same.json()["repeated"]) == ("sent", "same")
        assert (changed.json()["status"], changed.json()["repeated"]) == ("sent", "different")
        assert client.portal.call(_count_sends, migrated_db, account_id) == 1
        # A row without content is no mail to show.
        assert listed.json() == []

    def test_a_given_up_mail_without_content_cannot_be_opened(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        account_id, _ = client.portal.call(_setup, migrated_db, 0.0)
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            sent = client.post("/outbox", json=_send_body(account_id)).json()
            client.portal.call(
                _outbox, migrated_db, sent["id"],
                "status = 'dead', draft = NULL, cleared_at = now()",
            )
            assert client.get(f"/outbox/{sent['id']}").status_code == 404

    def test_a_mail_taken_back_elsewhere_is_not_answered_as_sent(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        account_id, _ = client.portal.call(_setup, migrated_db, 30.0)
        body = _send_body(account_id, idempotency_key=str(uuid.uuid4()))
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            first = client.post("/outbox", json=body).json()
            assert first["cancelled_at"] is None
            client.post(f"/outbox/pending/{first['id']}/cancel")
            again = client.post("/outbox", json=body)
            assert again.json()["cancelled_at"] is not None

            # Kept for its Undo for a while, then gone; the key still sends nothing.
            async def later() -> int:
                async with migrated_db.session() as session:
                    await session.execute(
                        text("UPDATE pending_sends SET cancelled_at = now() - interval '15 days' "
                             "WHERE id = :id"), {"id": first["id"]},
                    )
                    await session.commit()
                return await clear_taken_back_once(migrated_db, timedelta(days=14))

            assert client.portal.call(later) >= 1
            assert client.post("/outbox", json=body).status_code == 409
        assert client.portal.call(_count_sends, migrated_db, account_id) == 0

    def test_what_was_taken_back_lately_and_what_still_waits_is_kept(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        account_id, _ = client.portal.call(_setup, migrated_db, 30.0)
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            waiting = client.post("/outbox", json=_send_body(account_id)).json()
            undone = client.post("/outbox", json=_send_body(account_id)).json()
            client.post(f"/outbox/pending/{undone['id']}/cancel")

        async def left() -> int:
            await clear_taken_back_once(migrated_db, timedelta(days=14))
            async with migrated_db.session() as session:
                return int(await session.scalar(
                    select(func.count()).select_from(PendingSend).where(
                        PendingSend.id.in_([waiting["id"], undone["id"]]),
                    )
                ) or 0)

        assert client.portal.call(left) == 2


class TestADraftIsSentOnce:
    @pytest.mark.parametrize("undo_send_seconds", [30.0, 0.0])
    def test_sending_the_same_draft_twice_is_refused(
        self, client: TestClient, migrated_db: DatabaseConnection, undo_send_seconds: float,
    ) -> None:
        """The shape that actually went out twice: two sends naming the same
        draft, with nothing else in common -- no shared key, since a client
        that loses its own guard cannot be relied on to send one."""
        account_id, draft_id = client.portal.call(_setup, migrated_db, undo_send_seconds)
        body = _send_body(account_id, replaces_message_id=str(draft_id))
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            first = client.post("/outbox", json=body)
            second = client.post("/outbox", json=body)

        assert first.status_code == 201, first.text
        assert second.status_code == 409, second.text
        assert client.portal.call(_count_sends, migrated_db, account_id) == 1

    def test_a_draft_whose_send_was_undone_can_be_sent_again(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        account_id, draft_id = client.portal.call(_setup, migrated_db, 30.0)
        body = _send_body(account_id, replaces_message_id=str(draft_id))
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            first = client.post("/outbox", json=body)
            cancel = client.post(f"/outbox/pending/{first.json()['id']}/cancel")
            again = client.post("/outbox", json=body)

        assert cancel.status_code == 204, cancel.text
        assert again.status_code == 201, again.text
        assert client.portal.call(_count_sends, migrated_db, account_id) == 1

    def test_a_draft_whose_send_died_can_be_sent_again(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """A dead send never reached anyone and never removed the draft --
        sending it again is the only way forward, not a duplicate."""
        account_id, draft_id = client.portal.call(_setup, migrated_db, 0.0)
        body = _send_body(account_id, replaces_message_id=str(draft_id))
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            first = client.post("/outbox", json=body)

        async def _mark_dead() -> None:
            async with migrated_db.session() as session:
                await session.execute(
                    text("UPDATE outbox SET status = 'dead' WHERE id = :id"),
                    {"id": first.json()["id"]},
                )
                await session.commit()

        client.portal.call(_mark_dead)
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            again = client.post("/outbox", json=body)

        assert again.status_code == 201, again.text

    def test_saving_the_draft_again_is_not_a_send(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """Only a send is refused -- two draft saves naming the same draft
        are an ordinary edit, left to PostIMAP's own supersede handling."""
        account_id, draft_id = client.portal.call(_setup, migrated_db, 30.0)
        body = {**_send_body(account_id, replaces_message_id=str(draft_id)), "kind": "draft"}
        with patch(_OUTBOX_TARGET, return_value=migrated_db):
            for _ in range(2):
                resp = client.post("/outbox", json=body)
                assert resp.status_code == 201, resp.text
