"""
A keyed message action is applied once, however many times its request
arrives: a repeat carrying the same idempotency_key is answered with the
first response and writes nothing, through the same endpoints the web and
iPhone clients call.

Each test proves "nothing written" by changing the row back underneath the
repeat -- a move repeated for real would move it again, a replay leaves it
where the test put it.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.api.mails import account_router, router
from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Message, MessageActionSubmission
from mail_verdict.mail_actions.submissions import prune_submissions_once, scoped_key
from tests.helpers.auth import act_as_owner_of_everything
from tests.helpers.mail_rows import insert_row

_MAILS_TARGET = "mail_verdict.api.mails.get_db_connection"


@pytest.fixture()
def client(migrated_db: DatabaseConnection) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(router)
    app.include_router(account_router)
    act_as_owner_of_everything(app, migrated_db)
    with TestClient(app) as c:
        yield c


async def _seed(session: AsyncSession) -> dict[str, uuid.UUID]:
    """An inactive account -- PostIMAP leaves its rows exactly as written --
    with two plain folders and one message in the first."""
    ids = {
        "account": uuid.uuid4(), "source": uuid.uuid4(), "target": uuid.uuid4(),
        "archive": uuid.uuid4(), "message": uuid.uuid4(),
    }
    await session.execute(
        text(
            "INSERT INTO accounts (id, name, imap_host, imap_port, imap_user, imap_password, "
            "is_active) VALUES (:id, :name, 'imap.example.com', 993, 'user@example.com', "
            "'\\x00' || convert_to('pw', 'UTF8'), false)"
        ),
        {"id": ids["account"], "name": f"acct-{ids['account']}"},
    )
    for key, name in (("source", "Projects"), ("target", "Receipts"), ("archive", "Kept")):
        await session.execute(
            text(
                "INSERT INTO folders (id, account_id, imap_name) "
                "VALUES (:id, :account_id, :name)"
            ),
            {"id": ids[key], "account_id": ids["account"], "name": name},
        )
    await insert_row(
        session, Message,
        id=ids["message"], account_id=ids["account"], folder_id=ids["source"], imap_uid=1,
        thread_id=uuid.uuid4(), message_id=f"<{ids['message']}@example.com>",
        subject="Once", received_at=datetime.now(timezone.utc),
    )
    return ids


async def _setup(migrated_db: DatabaseConnection) -> dict[str, uuid.UUID]:
    async with migrated_db.session() as session:
        return await _seed(session)


async def _folder_of(migrated_db: DatabaseConnection, message_id: uuid.UUID) -> uuid.UUID:
    async with migrated_db.session() as session:
        folder_id = await session.scalar(select(Message.folder_id).where(Message.id == message_id))
    assert folder_id is not None
    return folder_id


async def _put_back(
    migrated_db: DatabaseConnection, message_id: uuid.UUID, folder_id: uuid.UUID,
) -> None:
    async with migrated_db.session() as session:
        await session.execute(
            text("UPDATE messages SET folder_id = :folder_id WHERE id = :id"),
            {"folder_id": folder_id, "id": message_id},
        )


def _stored_key(client_key: str) -> uuid.UUID:
    """What the owner's request with this key is stored under."""
    return scoped_key(OWNER_USER_ID, uuid.UUID(client_key))


async def _submission_count(migrated_db: DatabaseConnection, key: str) -> int:
    async with migrated_db.session() as session:
        count = await session.scalar(
            select(func.count()).select_from(MessageActionSubmission).where(
                MessageActionSubmission.idempotency_key == _stored_key(key),
            )
        )
    return int(count or 0)


class TestSingleMessageAction:
    def test_the_same_key_twice_moves_once_and_replays_the_response(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        ids = client.portal.call(_setup, migrated_db)
        body = {
            "action": "move", "target_folder_id": str(ids["target"]),
            "idempotency_key": str(uuid.uuid4()),
        }
        with patch(_MAILS_TARGET, return_value=migrated_db):
            first = client.post(f"/messages/{ids['message']}/action", json=body)
            assert first.status_code == 200, first.text
            assert client.portal.call(_folder_of, migrated_db, ids["message"]) == ids["target"]
            client.portal.call(_put_back, migrated_db, ids["message"], ids["source"])
            second = client.post(f"/messages/{ids['message']}/action", json=body)

        assert second.status_code == 200, second.text
        assert second.json() == first.json()
        assert client.portal.call(_folder_of, migrated_db, ids["message"]) == ids["source"]

    def test_no_key_acts_every_time(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """The field is optional: a client that sends none keeps today's behaviour."""
        ids = client.portal.call(_setup, migrated_db)
        body = {"action": "move", "target_folder_id": str(ids["target"])}
        with patch(_MAILS_TARGET, return_value=migrated_db):
            assert client.post(f"/messages/{ids['message']}/action", json=body).status_code == 200
            client.portal.call(_put_back, migrated_db, ids["message"], ids["source"])
            assert client.post(f"/messages/{ids['message']}/action", json=body).status_code == 200

        assert client.portal.call(_folder_of, migrated_db, ids["message"]) == ids["target"]

    def test_a_key_reused_for_a_different_request_is_refused(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        ids = client.portal.call(_setup, migrated_db)
        key = str(uuid.uuid4())
        with patch(_MAILS_TARGET, return_value=migrated_db):
            flag = client.post(
                f"/messages/{ids['message']}/action",
                json={"action": "flag", "idempotency_key": key},
            )
            move = client.post(
                f"/messages/{ids['message']}/action",
                json={
                    "action": "move", "target_folder_id": str(ids["target"]),
                    "idempotency_key": key,
                },
            )

        assert flag.status_code == 200, flag.text
        assert move.status_code == 409, move.text
        assert client.portal.call(_folder_of, migrated_db, ids["message"]) == ids["source"]

    def test_a_failed_request_leaves_its_key_unused(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """A 4xx did nothing, so there is nothing to replay -- the key's claim
        is released rather than answering every retry with the old error."""
        ids = client.portal.call(_setup, migrated_db)
        key = str(uuid.uuid4())
        with patch(_MAILS_TARGET, return_value=migrated_db):
            resp = client.post(
                f"/messages/{ids['message']}/action",
                json={"action": "move", "target_folder_id": str(uuid.uuid4()),
                      "idempotency_key": key},
            )

        assert resp.status_code == 400, resp.text
        assert client.portal.call(_submission_count, migrated_db, key) == 0

    def test_a_repeat_while_the_first_is_still_running_is_told_to_retry(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        ids = client.portal.call(_setup, migrated_db)
        key = str(uuid.uuid4())
        body = {"action": "move", "target_folder_id": str(ids["target"]), "idempotency_key": key}
        with patch(_MAILS_TARGET, return_value=migrated_db):
            first = client.post(f"/messages/{ids['message']}/action", json=body)
            client.portal.call(_put_back, migrated_db, ids["message"], ids["source"])
            client.portal.call(_reopen_claim, migrated_db, key, timedelta(0))
            second = client.post(f"/messages/{ids['message']}/action", json=body)

        assert first.status_code == 200, first.text
        assert second.status_code == 503, second.text
        assert second.headers.get("retry-after") == "1"
        assert client.portal.call(_folder_of, migrated_db, ids["message"]) == ids["source"]

    def test_a_long_running_request_is_not_taken_over_while_its_heartbeat_continues(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """Age alone says nothing: a request claimed an hour ago whose
        heartbeat is current is still running, and a repeat must wait."""
        ids = client.portal.call(_setup, migrated_db)
        key = str(uuid.uuid4())
        body = {"action": "move", "target_folder_id": str(ids["target"]), "idempotency_key": key}
        with patch(_MAILS_TARGET, return_value=migrated_db):
            client.post(f"/messages/{ids['message']}/action", json=body)
            client.portal.call(_put_back, migrated_db, ids["message"], ids["source"])
            client.portal.call(
                _reopen_claim, migrated_db, key, timedelta(seconds=5), timedelta(hours=1),
            )
            repeat = client.post(f"/messages/{ids['message']}/action", json=body)

        assert repeat.status_code == 503, repeat.text
        assert client.portal.call(_folder_of, migrated_db, ids["message"]) == ids["source"]

    def test_an_abandoned_claim_is_taken_over(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """A process killed mid-action leaves a claim with no response; a
        retry long after it applies the action rather than waiting forever."""
        ids = client.portal.call(_setup, migrated_db)
        key = str(uuid.uuid4())
        body = {"action": "move", "target_folder_id": str(ids["target"]), "idempotency_key": key}
        with patch(_MAILS_TARGET, return_value=migrated_db):
            client.post(f"/messages/{ids['message']}/action", json=body)
            client.portal.call(_put_back, migrated_db, ids["message"], ids["source"])
            client.portal.call(_reopen_claim, migrated_db, key, timedelta(hours=1))
            retry = client.post(f"/messages/{ids['message']}/action", json=body)

        assert retry.status_code == 200, retry.text
        assert client.portal.call(_folder_of, migrated_db, ids["message"]) == ids["target"]


async def _reopen_claim(
    migrated_db: DatabaseConnection, key: str, silent_for: timedelta,
    claimed_for: timedelta | None = None,
) -> None:
    """Turn a finished submission back into a claim whose heartbeat has been
    silent for `silent_for` -- the state a request still running, or one
    killed mid-action, leaves. `claimed_for` ages the claim itself."""
    claimed = claimed_for if claimed_for is not None else silent_for
    async with migrated_db.session() as session:
        await session.execute(
            text(
                "UPDATE message_action_submissions SET response = NULL, completed_at = NULL, "
                "heartbeat_at = now() - make_interval(secs => :silent), "
                "created_at = now() - make_interval(secs => :claimed) WHERE idempotency_key = :key"
            ),
            {
                "silent": silent_for.total_seconds(), "claimed": claimed.total_seconds(),
                "key": _stored_key(key),
            },
        )


class TestExpectedFolder:
    def test_a_message_moved_elsewhere_is_left_alone(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """A queued action sent after the message was filed somewhere else
        must not pull it back out -- it answers applied=false, and a repeat
        of the same key says the same rather than acting later."""
        ids = client.portal.call(_setup, migrated_db)
        # Queued while the message sat in source; filed into target from
        # another device before the queue was sent.
        client.portal.call(_put_back, migrated_db, ids["message"], ids["target"])
        body = {
            "action": "move", "target_folder_id": str(ids["archive"]),
            "expected_folder_id": str(ids["source"]), "idempotency_key": str(uuid.uuid4()),
        }
        with patch(_MAILS_TARGET, return_value=migrated_db):
            first = client.post(f"/messages/{ids['message']}/action", json=body)
            repeat = client.post(f"/messages/{ids['message']}/action", json=body)

        assert first.status_code == 200, first.text
        assert first.json()["applied"] is False
        assert repeat.json() == first.json()
        assert client.portal.call(_folder_of, migrated_db, ids["message"]) == ids["target"]

    @pytest.mark.parametrize("action", ["mark_read", "flag"])
    def test_a_flag_change_is_guarded_too(
        self, client: TestClient, migrated_db: DatabaseConnection, action: str,
    ) -> None:
        ids = client.portal.call(_setup, migrated_db)
        with patch(_MAILS_TARGET, return_value=migrated_db):
            resp = client.post(
                f"/messages/{ids['message']}/action",
                json={"action": action, "expected_folder_id": str(ids["target"])},
            )

        assert resp.json()["applied"] is False
        row = client.portal.call(_flags_of, migrated_db, ids["message"])
        assert row == (False, False)

    def test_a_message_still_where_it_was_seen_is_moved(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        ids = client.portal.call(_setup, migrated_db)
        with patch(_MAILS_TARGET, return_value=migrated_db):
            resp = client.post(
                f"/messages/{ids['message']}/action",
                json={
                    "action": "move", "target_folder_id": str(ids["target"]),
                    "expected_folder_id": str(ids["source"]),
                },
            )

        assert resp.json()["applied"] is True
        assert resp.json()["folder_id"] == str(ids["target"]), "where an undo will look for it"
        assert client.portal.call(_folder_of, migrated_db, ids["message"]) == ids["target"]

    def test_an_expunged_message_is_not_found(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """Writing to an expunged row would only come back from the mail
        server as a write failure about mail that is not there."""
        ids = client.portal.call(_setup, migrated_db)
        client.portal.call(_expunge, migrated_db, ids["message"])
        with patch(_MAILS_TARGET, return_value=migrated_db):
            resp = client.post(f"/messages/{ids['message']}/action", json={"action": "flag"})

        assert resp.status_code == 404, resp.text
        assert client.portal.call(_flags_of, migrated_db, ids["message"]) == (False, False)

    def test_bulk_skips_what_moved_and_moves_the_rest(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        ids = client.portal.call(_setup, migrated_db)
        other = client.portal.call(_add_message, migrated_db, ids, ids["source"])
        path = f"/accounts/{ids['account']}/messages/bulk-action"
        with patch(_MAILS_TARGET, return_value=migrated_db):
            resp = client.post(path, json={
                "action": "move", "target_folder_id": str(ids["target"]),
                "ids": [str(ids["message"]), str(other)],
                "expected_folder_ids": {
                    str(ids["message"]): str(ids["source"]), str(other): str(uuid.uuid4()),
                },
            })

        assert resp.status_code == 200, resp.text
        assert resp.json()["affected_count"] == 1
        assert resp.json()["skipped_ids"] == [str(other)]
        assert resp.json()["target_folder_id"] == str(ids["target"])
        assert client.portal.call(_folder_of, migrated_db, ids["message"]) == ids["target"]
        assert client.portal.call(_folder_of, migrated_db, other) == ids["source"]

    def test_a_conversation_moves_whole_up_to_when_its_list_was_read(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """The bound is the list's own read time, never a row's mirror time:
        a conversation's older messages can be mirrored after its newest
        (delayed delivery, a message filed there by another client), and
        they belong to the row the reader archived. A reply mirrored after
        the list was read does not."""
        ids = client.portal.call(_setup, migrated_db)
        older = client.portal.call(
            _add_message, migrated_db, ids, ids["source"], ids["message"], "older-mirrored-later",
        )
        path = f"/accounts/{ids['account']}/messages"
        with patch(_MAILS_TARGET, return_value=migrated_db):
            listed = client.get(path, params={"folder_id": str(ids["source"]), "threaded": True})
            assert listed.status_code == 200, listed.text
            page = listed.json()
            [row] = page["messages"]
            assert row["id"] == str(ids["message"]) and row["thread_count"] == 2
            reply = client.portal.call(
                _add_message, migrated_db, ids, ids["source"], ids["message"], "after-read",
            )
            resp = client.post(f"{path}/bulk-action", json={
                "action": "move", "target_folder_id": str(ids["target"]),
                "ids": [row["id"]], "expand_threads": True,
                "expected_folder_ids": {row["id"]: str(ids["source"])},
                "expand_threads_through": page["as_of"],
            })

        assert resp.status_code == 200, resp.text
        assert client.portal.call(_folder_of, migrated_db, ids["message"]) == ids["target"]
        assert client.portal.call(_folder_of, migrated_db, older) == ids["target"], (
            "an older message mirrored after the conversation's newest was left behind"
        )
        assert client.portal.call(_folder_of, migrated_db, reply) == ids["source"]

    def test_a_retry_finding_its_action_already_applied_answers_applied(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """A claim taken over after the first run committed its move but died
        before answering: the message is already where the action files it,
        which is the action done -- not a message that moved elsewhere."""
        ids = client.portal.call(_setup, migrated_db)
        client.portal.call(_put_back, migrated_db, ids["message"], ids["target"])
        path = f"/accounts/{ids['account']}/messages/bulk-action"
        with patch(_MAILS_TARGET, return_value=migrated_db):
            single = client.post(f"/messages/{ids['message']}/action", json={
                "action": "move", "target_folder_id": str(ids["target"]),
                "expected_folder_id": str(ids["source"]),
            })
            bulk = client.post(path, json={
                "action": "move", "target_folder_id": str(ids["target"]),
                "ids": [str(ids["message"])],
                "expected_folder_ids": {str(ids["message"]): str(ids["source"])},
            })

        assert single.json()["applied"] is True
        assert single.json()["folder_id"] == str(ids["target"])
        assert bulk.json()["skipped_ids"] == []


class TestGuardedWrites:
    """The guards inside the write statements themselves -- what holds when a
    message moves between the endpoint's read and its write, which no request
    through the endpoint can reach."""

    @pytest.mark.asyncio
    async def test_a_move_from_a_folder_leaves_a_message_that_is_elsewhere(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        from mail_verdict.postimap.actions import move_messages_from

        async with migrated_db.session() as session:
            ids = await _seed(session)
        async with migrated_db.session() as session:
            moved = await move_messages_from(
                session, [ids["message"]], ids["target"], ids["archive"],
            )
        assert moved == []
        assert await _folder_of(migrated_db, ids["message"]) == ids["source"]

    @pytest.mark.asyncio
    async def test_flags_guarded_to_a_folder_leave_a_message_that_is_elsewhere(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        from mail_verdict.postimap.actions import set_flags_bulk

        async with migrated_db.session() as session:
            ids = await _seed(session)
        async with migrated_db.session() as session:
            changed = await set_flags_bulk(
                session, [ids["message"]], expected_folder_id=ids["target"], is_flagged=True,
            )
        assert changed == 0
        assert await _flags_of(migrated_db, ids["message"]) == (False, False)

    @pytest.mark.asyncio
    async def test_an_expunge_guarded_to_a_folder_leaves_a_message_that_is_elsewhere(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        from mail_verdict.postimap.actions import expunge_bulk

        async with migrated_db.session() as session:
            ids = await _seed(session)
        async with migrated_db.session() as session:
            expunged = await expunge_bulk(
                session, [ids["message"]], expected_folder_id=ids["target"],
            )
        async with migrated_db.session() as session:
            gone = await session.scalar(
                select(Message.expunged_at).where(Message.id == ids["message"])
            )
        assert (expunged, gone) == (0, None)


async def _flags_of(migrated_db: DatabaseConnection, message_id: uuid.UUID) -> tuple[bool, bool]:
    async with migrated_db.session() as session:
        row = (await session.execute(
            select(Message.is_seen, Message.is_flagged).where(Message.id == message_id)
        )).one()
    return bool(row[0]), bool(row[1])


async def _expunge(migrated_db: DatabaseConnection, message_id: uuid.UUID) -> None:
    async with migrated_db.session() as session:
        await session.execute(
            text("UPDATE messages SET expunged_at = now() WHERE id = :id"), {"id": message_id},
        )


async def _mirrored_at(migrated_db: DatabaseConnection, message_id: uuid.UUID) -> Any:
    async with migrated_db.session() as session:
        return await session.scalar(select(Message.created_at).where(Message.id == message_id))


async def _add_message(
    migrated_db: DatabaseConnection, ids: dict[str, uuid.UUID], folder_id: uuid.UUID,
    thread_of: uuid.UUID | None = None, shape: str = "plain",
) -> uuid.UUID:
    """Another message, in `thread_of`'s conversation when given. `shape`:
    "older-mirrored-later" -- dated before the conversation's newest message
    yet mirrored after it; "after-read" -- dated and mirrored after it, at
    the database's clock now."""
    message_id = uuid.uuid4()
    received, created = {
        "plain": ("now()", "now()"),
        "older-mirrored-later": ("now() - interval '1 day'", "clock_timestamp()"),
        "after-read": ("clock_timestamp()", "clock_timestamp()"),
    }[shape]
    async with migrated_db.session() as session:
        thread_id = (
            await session.scalar(select(Message.thread_id).where(Message.id == thread_of))
            if thread_of else uuid.uuid4()
        )
        uid = int(await session.scalar(
            text("SELECT coalesce(max(imap_uid), 0) + 1 FROM messages WHERE folder_id = :f"),
            {"f": folder_id},
        ))
        await session.execute(
            text(
                "INSERT INTO messages (id, account_id, folder_id, imap_uid, thread_id, message_id, "
                f"subject, received_at, created_at) VALUES (:id, :account_id, :folder_id, :uid, "
                f":thread_id, :msg_id, 'Another', {received}, {created})"
            ),
            {
                "id": message_id, "account_id": ids["account"], "folder_id": folder_id,
                "uid": uid, "thread_id": thread_id, "msg_id": f"<{message_id}@example.com>",
            },
        )
    return message_id


class TestBulkAction:
    def test_the_same_key_twice_moves_once_and_replays_the_response(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        ids = client.portal.call(_setup, migrated_db)
        body = {
            "action": "move", "target_folder_id": str(ids["target"]),
            "ids": [str(ids["message"])], "idempotency_key": str(uuid.uuid4()),
        }
        path = f"/accounts/{ids['account']}/messages/bulk-action"
        with patch(_MAILS_TARGET, return_value=migrated_db):
            first = client.post(path, json=body)
            assert first.status_code == 200, first.text
            assert first.json()["affected_count"] == 1
            client.portal.call(_put_back, migrated_db, ids["message"], ids["source"])
            second = client.post(path, json=body)

        assert second.status_code == 200, second.text
        assert second.json() == first.json()
        assert client.portal.call(_folder_of, migrated_db, ids["message"]) == ids["source"]

    def test_an_unsuccessful_response_is_not_replayed(
        self, client: TestClient, migrated_db: DatabaseConnection,
    ) -> None:
        """Bulk answers 200 with success=false when it did nothing (no Archive
        folder, here) -- that leaves the key unused, like an error does."""
        ids = client.portal.call(_setup, migrated_db)
        key = str(uuid.uuid4())
        path = f"/accounts/{ids['account']}/messages/bulk-action"
        with patch(_MAILS_TARGET, return_value=migrated_db):
            resp = client.post(
                path,
                json={"action": "archive", "ids": [str(ids["message"])], "idempotency_key": key},
            )

        assert resp.status_code == 200, resp.text
        assert resp.json()["success"] is False
        assert client.portal.call(_submission_count, migrated_db, key) == 0


class TestClaims:
    @pytest.mark.asyncio
    async def test_a_request_only_releases_its_own_claim(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """A request whose claim was taken over, and that then fails, must
        not delete the claim the running request now holds -- a third
        request would otherwise run the action again."""
        from mail_verdict.mail_actions.submissions import _release

        key, holder = uuid.uuid4(), uuid.uuid4()
        async with migrated_db.session() as session:
            session.add(
                MessageActionSubmission(
                    idempotency_key=key, fingerprint="f", claim_token=holder,
                    user_id=OWNER_USER_ID,
                ),
            )
        await _release(migrated_db, key, uuid.uuid4())
        assert await _claim_count(migrated_db, key) == 1
        await _release(migrated_db, key, holder)
        assert await _claim_count(migrated_db, key) == 0


async def _claim_count(migrated_db: DatabaseConnection, key: uuid.UUID) -> int:
    async with migrated_db.session() as session:
        count = await session.scalar(
            select(func.count()).select_from(MessageActionSubmission).where(
                MessageActionSubmission.idempotency_key == key,
            )
        )
    return int(count or 0)


class TestPruning:
    @pytest.mark.asyncio
    async def test_only_submissions_past_retention_are_pruned(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        old_key, new_key = uuid.uuid4(), uuid.uuid4()
        async with migrated_db.session() as session:
            session.add_all([
                MessageActionSubmission(
                    idempotency_key=old_key, fingerprint="a", response={}, claim_token=uuid.uuid4(),
                    user_id=OWNER_USER_ID,
                ),
                MessageActionSubmission(
                    idempotency_key=new_key, fingerprint="b", response={}, claim_token=uuid.uuid4(),
                    user_id=OWNER_USER_ID,
                ),
            ])
        async with migrated_db.session() as session:
            await session.execute(
                text(
                    "UPDATE message_action_submissions SET created_at = now() - interval '8 days' "
                    "WHERE idempotency_key = :key"
                ),
                {"key": old_key},
            )

        await prune_submissions_once(migrated_db, timedelta(days=7))

        async with migrated_db.session() as session:
            remaining = set(
                (await session.scalars(
                    select(MessageActionSubmission.idempotency_key).where(
                        MessageActionSubmission.idempotency_key.in_([old_key, new_key]),
                    )
                )).all()
            )
        assert remaining == {new_key}


class TestLandingReadState:
    @pytest.mark.asyncio
    async def test_marking_read_on_landing_skips_a_message_that_left_again(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """An undo can move a message back out of Archive and mark it unread
        before the listener gets to the event that landed it there -- that
        late reaction must not mark it read again in its old folder."""
        from mail_verdict.postimap.actions import mark_seen_if_live

        async with migrated_db.session() as session:
            ids = await _seed(session)
        async with migrated_db.session() as session:
            left = await mark_seen_if_live(session, [ids["message"]], in_folder_id=ids["target"])
        async with migrated_db.session() as session:
            still = await mark_seen_if_live(session, [ids["message"]], in_folder_id=ids["source"])

        assert (left, still) == (0, 1)
