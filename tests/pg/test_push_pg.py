"""
push/vapid.py's key repository, database/repository.py's
PushSubscriptionRepository, and push/send.py's dispatch -- against a real
Postgres schema. webpush_async itself is monkeypatched throughout: these
tests prove this application's own logic (who gets sent to, what happens
on success/failure/gone), never a real push service.
"""

from __future__ import annotations

import base64
import uuid
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.auth.scope import ADMIN_RING_KEY
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Alert
from mail_verdict.database.repository import PushSubscriptionRepository
from mail_verdict.push.browser import endpoint_hash, open_address
from mail_verdict.push.send import dispatch_push_for_alert
from mail_verdict.push.vapid import VapidKeyRepository, VapidUnavailableError
from tests.helpers.pipeline_pg import insert_user
from tests.pg.test_bulk_actions_and_outbox import _seed_account_two_folders

pytestmark = pytest.mark.usefixtures("owner_keys", "instance_key")

_ENCRYPTION_KEY = "00" * 32
# Every device below is the instance owner's unless a test says otherwise.
_OWNER = OWNER_USER_ID
_OWNER_DEVICES = str(OWNER_USER_ID)
_OTHER_ENCRYPTION_KEY = "11" * 32


class TestVapidKeyRepository:
    @pytest.mark.asyncio
    async def test_no_encryption_key_raises(self, migrated_db: DatabaseConnection) -> None:
        repo = VapidKeyRepository(migrated_db, "")
        with pytest.raises(VapidUnavailableError):
            await repo.get_or_create()

    @pytest.mark.asyncio
    async def test_generates_once_and_persists(self, migrated_db: DatabaseConnection) -> None:
        repo = VapidKeyRepository(migrated_db, _ENCRYPTION_KEY)
        first = await repo.public_key_b64()

        # A second, independent repository instance (no shared in-memory
        # cache) must read back the same stored keypair rather than
        # generating a second one.
        second_repo = VapidKeyRepository(migrated_db, _ENCRYPTION_KEY)
        second = await second_repo.public_key_b64()
        assert first == second

    @pytest.mark.asyncio
    async def test_public_key_is_url_safe_base64_with_no_padding(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        repo = VapidKeyRepository(migrated_db, _ENCRYPTION_KEY)
        public_key = await repo.public_key_b64()
        assert "+" not in public_key
        assert "/" not in public_key
        assert "=" not in public_key
        # An uncompressed P-256 point is 65 bytes -- 0x04 plus two 32-byte
        # coordinates.
        padded = public_key + "=" * (-len(public_key) % 4)
        assert len(base64.urlsafe_b64decode(padded)) == 65

    @pytest.mark.asyncio
    async def test_a_rotated_key_regenerates_rather_than_staying_broken(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """The stored keypair was encrypted under a since-rotated
        ENCRYPTION_KEY -- there is no way back to the old private key
        from here, and every subscription it signed is unusable either
        way, so recovery is regenerating under the current key rather
        than raising forever."""
        writer = VapidKeyRepository(migrated_db, _ENCRYPTION_KEY)
        original = await writer.public_key_b64()

        reader = VapidKeyRepository(migrated_db, _OTHER_ENCRYPTION_KEY)
        regenerated = await reader.public_key_b64()
        assert regenerated != original

        # Self-healed: a fresh repository under the (now current) key
        # reads back the regenerated keypair, not the stale one, and does
        # not regenerate a second time.
        confirming = VapidKeyRepository(migrated_db, _OTHER_ENCRYPTION_KEY)
        assert await confirming.public_key_b64() == regenerated


class TestPushSubscriptionRepository:
    @pytest.mark.asyncio
    async def test_upsert_refreshes_an_existing_endpoint_rather_than_duplicating(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        repo = PushSubscriptionRepository(migrated_db)
        endpoint = f"https://push.example/{uuid.uuid4()}"
        first = await repo.upsert(_OWNER, endpoint=endpoint, p256dh="p1", auth="a1", label="First")
        second = await repo.upsert(
            _OWNER, endpoint=endpoint, p256dh="p2", auth="a2", label="Second",
        )

        assert first.id == second.id
        rows = [
            s for s in await repo.list_for_user(_OWNER)
            if s.endpoint_hash == endpoint_hash(endpoint)
        ]
        assert len(rows) == 1
        assert open_address(rows[0])["keys"] == {"p256dh": "p2", "auth": "a2"}

    @pytest.mark.asyncio
    async def test_re_registering_an_endpoint_refreshes_read_sync_both_ways(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """A helper app registered before it handled read-sync registers again
        and must start receiving them; a row re-registered as a plain browser
        must stop."""
        repo = PushSubscriptionRepository(migrated_db)
        endpoint = f"https://push.example/{uuid.uuid4()}"

        async def stored() -> bool:
            return next(
                s for s in await repo.list_for_user(_OWNER)
                if s.endpoint_hash == endpoint_hash(endpoint)
            ).read_sync

        await repo.upsert(_OWNER, endpoint=endpoint, p256dh="p", auth="a", label=None)
        assert await stored() is False
        await repo.upsert(
            _OWNER, endpoint=endpoint, p256dh="p", auth="a", label=None, read_sync=True,
        )
        assert await stored() is True
        await repo.upsert(_OWNER, endpoint=endpoint, p256dh="p", auth="a", label=None)
        assert await stored() is False

    @pytest.mark.asyncio
    async def test_update_prefs_leaves_omitted_fields_untouched(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        repo = PushSubscriptionRepository(migrated_db)
        folder_id = uuid.uuid4()
        sub = await repo.upsert(
            _OWNER, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label=None,
        )
        await repo.update_prefs(sub.id, alert_folder_ids=[folder_id])

        # Only reminders_enabled named this time -- alert_folder_ids must
        # survive untouched, not be nulled back to "every folder".
        updated = await repo.update_prefs(sub.id, reminders_enabled=False)
        assert updated is not None
        assert updated.alert_folder_ids == [folder_id]
        assert updated.reminders_enabled is False

    @pytest.mark.asyncio
    async def test_update_prefs_can_explicitly_reset_folder_ids_to_every_folder(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        repo = PushSubscriptionRepository(migrated_db)
        sub = await repo.upsert(
            _OWNER, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label=None,
        )
        await repo.update_prefs(sub.id, alert_folder_ids=[uuid.uuid4()])
        updated = await repo.update_prefs(sub.id, alert_folder_ids=None)
        assert updated is not None
        assert updated.alert_folder_ids is None

    @pytest.mark.asyncio
    async def test_update_prefs_against_a_missing_id_returns_none(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        repo = PushSubscriptionRepository(migrated_db)
        assert await repo.update_prefs(uuid.uuid4(), reminders_enabled=False) is None

    @pytest.mark.asyncio
    async def test_delete_reports_whether_a_row_existed(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        repo = PushSubscriptionRepository(migrated_db)
        sub = await repo.upsert(
            _OWNER, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label=None,
        )
        assert await repo.delete(sub.id) is True
        assert await repo.delete(sub.id) is False

    @pytest.mark.asyncio
    async def test_mark_seen_clears_a_prior_failure(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        repo = PushSubscriptionRepository(migrated_db)
        sub = await repo.upsert(
            _OWNER, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label=None,
        )
        await repo.mark_failed(sub.id)
        failed = await repo.get(sub.id)
        assert failed is not None and failed.failed_at is not None

        await repo.mark_seen(sub.id)
        seen = await repo.get(sub.id)
        assert seen is not None and seen.failed_at is None and seen.last_seen_at is not None

    @pytest.mark.asyncio
    async def test_list_for_alert_mail_matches_null_scope_or_the_given_folder(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        repo = PushSubscriptionRepository(migrated_db)
        folder_a, folder_b = uuid.uuid4(), uuid.uuid4()
        every_folder = await repo.upsert(
            _OWNER, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label="all",
        )
        scoped_a = await repo.upsert(
            _OWNER, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label="a",
        )
        await repo.update_prefs(scoped_a.id, alert_folder_ids=[folder_a])
        scoped_b = await repo.upsert(
            _OWNER, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label="b",
        )
        await repo.update_prefs(scoped_b.id, alert_folder_ids=[folder_b])

        matched = await repo.list_for_alert(_OWNER_DEVICES, kind="mail", folder_id=folder_a)
        matched_ids = {s.id for s in matched}
        assert every_folder.id in matched_ids
        assert scoped_a.id in matched_ids
        assert scoped_b.id not in matched_ids

    @pytest.mark.asyncio
    async def test_list_for_alert_mail_with_no_folder_only_matches_every_folder_scope(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        repo = PushSubscriptionRepository(migrated_db)
        every_folder = await repo.upsert(
            _OWNER, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label="all",
        )
        scoped = await repo.upsert(
            _OWNER, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label="s",
        )
        await repo.update_prefs(scoped.id, alert_folder_ids=[uuid.uuid4()])

        matched = await repo.list_for_alert(_OWNER_DEVICES, kind="mail", folder_id=None)
        matched_ids = {s.id for s in matched}
        assert every_folder.id in matched_ids
        assert scoped.id not in matched_ids

    @pytest.mark.asyncio
    async def test_list_for_alert_mail_null_scope_only_matches_an_arrival_folder(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        """A null-scope subscription (never opened the alert settings)
        must not be pushed mail landing in a folder that isn't one mail
        arrives in -- the inbox here, as opposed to the junk folder
        seeded beside it -- or enabling push announces a reader's own
        outgoing and junk mail back at them. An explicitly-scoped
        subscription is unaffected: it already said which folders it
        wants."""
        async with migrated_db.session() as session:
            account_id, inbox_id, junk_id = await _seed_account_two_folders(session)
            await session.commit()

        repo = PushSubscriptionRepository(migrated_db)
        null_scope = await repo.upsert(
            _OWNER, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label="null",
        )
        scoped_to_junk = await repo.upsert(
            _OWNER, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label="junk",
        )
        await repo.update_prefs(scoped_to_junk.id, alert_folder_ids=[junk_id])

        for_inbox = {
            s.id for s in await repo.list_for_alert(_OWNER_DEVICES, kind="mail", folder_id=inbox_id)
        }
        for_junk = {
            s.id for s in await repo.list_for_alert(_OWNER_DEVICES, kind="mail", folder_id=junk_id)
        }

        assert null_scope.id in for_inbox
        assert null_scope.id not in for_junk
        assert scoped_to_junk.id in for_junk
        assert scoped_to_junk.id not in for_inbox

    @pytest.mark.asyncio
    async def test_list_for_alert_reminder_is_gated_on_reminders_enabled(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        repo = PushSubscriptionRepository(migrated_db)
        enabled = await repo.upsert(
            _OWNER, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label="e",
        )
        disabled = await repo.upsert(
            _OWNER, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label="d",
        )
        await repo.update_prefs(enabled.id, reminders_enabled=True)
        await repo.update_prefs(disabled.id, reminders_enabled=False)

        matched = await repo.list_for_alert(_OWNER_DEVICES, kind="reminder", folder_id=None)
        matched_ids = {s.id for s in matched}
        assert enabled.id in matched_ids
        assert disabled.id not in matched_ids


def _fake_alert(*, kind: str = "mail") -> Alert:
    return Alert(
        id=uuid.uuid4(), kind=kind, deliver_at=None, title="Hello", body="from someone",
        url="/?message=1", dedupe_key=f"mail:{uuid.uuid4()}",
    )


@pytest.fixture()
def vapid_repo(migrated_db: DatabaseConnection) -> VapidKeyRepository:
    return VapidKeyRepository(migrated_db, _ENCRYPTION_KEY)


class TestDispatchPushForAlert:
    @pytest_asyncio.fixture()
    async def user_id(self, migrated_db: DatabaseConnection) -> uuid.UUID:
        """A user of its own, so the alert's audience holds only this test's
        devices: every subscription another test left on the shared database
        would otherwise be sent to as well, and a send queued behind enough of
        them waits out the pool's timeout."""
        return await insert_user(migrated_db)

    @pytest.mark.asyncio
    async def test_sends_to_every_matching_subscription_and_marks_seen(
        self, migrated_db: DatabaseConnection, user_id: uuid.UUID, vapid_repo: VapidKeyRepository,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo = PushSubscriptionRepository(migrated_db)
        sub = await repo.upsert(
            user_id, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label=None,
        )

        sent: list[str] = []

        async def fake_webpush(**kwargs: object) -> None:
            sent.append(kwargs["subscription_info"]["endpoint"])  # type: ignore[index]

        monkeypatch.setattr(
            "mail_verdict.push.send.webpush_async", AsyncMock(side_effect=fake_webpush),
        )

        await dispatch_push_for_alert(
            migrated_db, vapid_repo, _fake_alert(), str(user_id), folder_id=None, relay=None,
        )

        assert sent == [open_address(sub)["endpoint"]]
        seen = await repo.get(sub.id)
        assert seen is not None and seen.last_seen_at is not None and seen.failed_at is None

    @pytest.mark.asyncio
    async def test_a_410_response_deletes_the_subscription(
        self, migrated_db: DatabaseConnection, user_id: uuid.UUID, vapid_repo: VapidKeyRepository,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from pywebpush import WebPushException

        repo = PushSubscriptionRepository(migrated_db)
        sub = await repo.upsert(
            user_id, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label=None,
        )

        class _Resp:
            status_code = 410

        async def fake_webpush(**kwargs: object) -> None:
            raise WebPushException("gone", response=_Resp())

        monkeypatch.setattr(
            "mail_verdict.push.send.webpush_async", AsyncMock(side_effect=fake_webpush),
        )

        await dispatch_push_for_alert(
            migrated_db, vapid_repo, _fake_alert(), str(user_id), folder_id=None, relay=None,
        )

        assert await repo.get(sub.id) is None

    @pytest.mark.asyncio
    async def test_an_other_failure_stamps_failed_at_and_keeps_the_row(
        self, migrated_db: DatabaseConnection, user_id: uuid.UUID, vapid_repo: VapidKeyRepository,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from pywebpush import WebPushException

        repo = PushSubscriptionRepository(migrated_db)
        sub = await repo.upsert(
            user_id, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label=None,
        )

        class _Resp:
            status_code = 503

        async def fake_webpush(**kwargs: object) -> None:
            raise WebPushException("unavailable", response=_Resp())

        monkeypatch.setattr(
            "mail_verdict.push.send.webpush_async", AsyncMock(side_effect=fake_webpush),
        )

        await dispatch_push_for_alert(
            migrated_db, vapid_repo, _fake_alert(), str(user_id), folder_id=None, relay=None,
        )

        row = await repo.get(sub.id)
        assert row is not None
        assert row.failed_at is not None

    @pytest.mark.asyncio
    async def test_no_encryption_key_is_a_silent_noop(
        self, migrated_db: DatabaseConnection, user_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo = PushSubscriptionRepository(migrated_db)
        await repo.upsert(
            user_id, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label=None,
        )
        never_called = AsyncMock()
        monkeypatch.setattr("mail_verdict.push.send.webpush_async", never_called)

        no_key_repo = VapidKeyRepository(migrated_db, "")
        await dispatch_push_for_alert(
            migrated_db, no_key_repo, _fake_alert(), str(user_id), folder_id=None,
            relay=None,
        )

        never_called.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_subscription_scoped_to_a_different_folder_is_skipped(
        self, migrated_db: DatabaseConnection, user_id: uuid.UUID, vapid_repo: VapidKeyRepository,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Not asserted by counting calls: the migrated_db fixture is
        shared across this file's whole session, and an earlier test's
        "every folder" subscription would still be called for any
        folder_id. What is provable regardless of that accumulation is
        that THIS test's own folder-scoped subscription is excluded."""
        repo = PushSubscriptionRepository(migrated_db)
        other_folder = uuid.uuid4()
        sub = await repo.upsert(
            user_id, endpoint=f"https://push.example/{uuid.uuid4()}",
            p256dh="p", auth="a", label=None,
        )
        await repo.update_prefs(sub.id, alert_folder_ids=[other_folder])

        called_endpoints: list[str] = []

        async def fake_webpush(**kwargs: object) -> None:
            called_endpoints.append(kwargs["subscription_info"]["endpoint"])  # type: ignore[index]

        monkeypatch.setattr(
            "mail_verdict.push.send.webpush_async", AsyncMock(side_effect=fake_webpush),
        )

        target_folder = uuid.uuid4()
        await dispatch_push_for_alert(
            migrated_db, vapid_repo, _fake_alert(kind="mail"), str(user_id),
            folder_id=target_folder, relay=None,
        )

        assert open_address(sub)["endpoint"] not in called_endpoints


class TestADeviceIsItsUsers:
    """A device belongs to whoever registered it last, and an alert is
    pushed to its own audience's devices alone (alerts/audience.py)."""

    @staticmethod
    async def _device(repo: PushSubscriptionRepository, user_id: uuid.UUID) -> uuid.UUID:
        sub = await repo.upsert(
            user_id, endpoint=f"https://push.example/{uuid.uuid4()}", p256dh="p", auth="a",
            label=None,
        )
        return sub.id

    @pytest.mark.asyncio
    async def test_a_users_devices_are_listed_and_pushed_to_them_alone(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        a, b = await insert_user(migrated_db), await insert_user(migrated_db)
        repo = PushSubscriptionRepository(migrated_db)
        a_device, b_device = await self._device(repo, a), await self._device(repo, b)

        assert [s.id for s in await repo.list_for_user(a)] == [a_device]
        for_a = {s.id for s in await repo.list_for_alert(str(a), kind="mail", folder_id=None)}
        assert for_a == {a_device}
        assert b_device not in for_a

    @pytest.mark.asyncio
    async def test_an_instance_alert_reaches_admin_devices_only(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        admin, user = await insert_user(migrated_db, role="admin"), await insert_user(migrated_db)
        repo = PushSubscriptionRepository(migrated_db)
        admin_device, owner_device = await self._device(repo, admin), await self._device(
            repo, OWNER_USER_ID,
        )
        user_device = await self._device(repo, user)

        matched = {
            s.id for s in await repo.list_for_alert(
                ADMIN_RING_KEY, kind="provider_unavailable", folder_id=None,
            )
        }
        native = {s.id for s in await repo.list_native(str(user))}

        assert {admin_device, owner_device} <= matched
        assert user_device not in matched
        assert native == set()

    @pytest.mark.asyncio
    async def test_a_browser_someone_else_signs_in_on_becomes_theirs(
        self, migrated_db: DatabaseConnection,
    ) -> None:
        a, b = await insert_user(migrated_db), await insert_user(migrated_db)
        repo = PushSubscriptionRepository(migrated_db)
        endpoint = f"https://push.example/{uuid.uuid4()}"

        first = await repo.upsert(a, endpoint=endpoint, p256dh="p", auth="a", label=None)
        again = await repo.upsert(b, endpoint=endpoint, p256dh="p", auth="a", label=None)

        assert again.user_id == b and await repo.get(first.id) is None
        assert await repo.list_for_user(a) == []

    @pytest.mark.asyncio
    async def test_dispatch_reaches_only_the_audiences_devices(
        self, migrated_db: DatabaseConnection, vapid_repo: VapidKeyRepository,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        a, b = await insert_user(migrated_db), await insert_user(migrated_db)
        repo = PushSubscriptionRepository(migrated_db)
        await self._device(repo, a)
        b_sub = await repo.get(await self._device(repo, b))
        assert b_sub is not None
        sent: list[str] = []

        async def fake_webpush(**kwargs: object) -> None:
            sent.append(kwargs["subscription_info"]["endpoint"])  # type: ignore[index]

        monkeypatch.setattr(
            "mail_verdict.push.send.webpush_async", AsyncMock(side_effect=fake_webpush),
        )

        await dispatch_push_for_alert(
            migrated_db, vapid_repo, _fake_alert(), str(a), folder_id=None, relay=None,
        )

        assert len(sent) == 1
        assert open_address(b_sub)["endpoint"] not in sent
