"""
The keys the pg layer runs with.

`TEST_KEYS` is who is unlocked in every `migrated_db` test: a key per account
that was seeded (`mail_rows.insert_row` does it) and one per person who was
asked about. `lock(user_id)` locks a person until `unlock(user_id)`. The
`owner_keys` fixture (conftest.py) opens content for a test that calls an
endpoint function directly, with no request to carry a scope.
"""

from __future__ import annotations

import os
import uuid

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import AccountKey, KeyHolder
from mail_verdict.seal.codec import SealKey
from mail_verdict.seal.keeper import NewAccount, NewProbe, held_version
from mail_verdict.seal.keys import KeyRing, KeySet, Unlocked, Vault


class SeededKeys(Unlocked):
    """Everybody is unlocked until a test locks them."""

    def __init__(self) -> None:
        super().__init__()
        self._accounts: dict[uuid.UUID, KeySet] = {}
        self._persons: dict[uuid.UUID, tuple[KeySet, bytes]] = {}
        self._locked: set[uuid.UUID] = set()

    def account_key(self, account_id: uuid.UUID) -> SealKey:
        """The account's key, made on first use and held by every vault. A
        scope still reaches only the accounts it names."""
        return self._accounts.setdefault(account_id, KeySet(SealKey.generate())).current

    def vault_of(self, user_id: uuid.UUID) -> Vault | None:
        """The person's vault, None while locked."""
        if user_id in self._locked:
            return None
        if super().vault_of(user_id) is None:
            self.hold(user_id, self._new_vault(user_id))
            self.set_ready(user_id)
        return super().vault_of(user_id)

    def _new_vault(self, user_id: uuid.UUID) -> Vault:
        person, search = self._persons.setdefault(
            user_id, (KeySet(SealKey.generate()), os.urandom(32)),
        )
        return Vault(person, self._accounts, search)

    def adopt(self, user_id: uuid.UUID, vault: Vault) -> None:
        """Seed for this person with keys that came from a keeper, so that a
        server which fetches them there can open the rows."""
        assert vault.person is not None and vault.search_file_key is not None
        before = self._persons.get(user_id)
        older = () if before is None else (before[0].current, *before[0].older)
        self._persons[user_id] = (
            KeySet(vault.person.current, (*vault.person.older, *older)), vault.search_file_key,
        )
        self._accounts.update(vault.accounts)
        # Rings already handed out follow, or rows seeded from now on would
        # carry hashes a request of the same person does not look for.
        if (held := super().vault_of(user_id)) is not None:
            held.take_over(self._new_vault(user_id))

    def seeding_ring(self, user_id: uuid.UUID) -> KeyRing:
        """What rows are seeded and read back with: PostIMAP's and the test's
        own view, which a locked person does not change."""
        self.vault_of(user_id)
        return KeyRing(self._new_vault(user_id), AnyAccount())

    def ready_people(self) -> list[uuid.UUID]:
        """Everybody a test has seeded something for, and the owner."""
        self.vault_of(OWNER_USER_ID)
        return super().ready_people()

    def lock(self, user_id: uuid.UUID) -> None:
        """Lock a person: rings already handed out stop working too."""
        self.vault_of(user_id)
        super().lock(user_id)
        self._locked.add(user_id)

    def unlock(self, user_id: uuid.UUID) -> None:
        """Undo `lock`, with the same keys."""
        self._locked.discard(user_id)
        self.vault_of(user_id)

    def ring_of_everything(self, user_id: uuid.UUID = OWNER_USER_ID) -> KeyRing:
        """A ring that reaches each account seeded before or after this call."""
        vault = self.vault_of(user_id)
        assert vault is not None
        return KeyRing(vault, AnyAccount())


class AnyAccount(frozenset[uuid.UUID]):
    """An account set that contains whatever it is asked about."""

    def __contains__(self, item: object) -> bool:
        return True


TEST_KEYS = SeededKeys()


class SeededKeyService:
    """The part of the key service that makes a new account's keys, with no
    keeper behind it: they are `TEST_KEYS`'s, and what would be wrapped is not
    a key at all. Every `migrated_db` test runs with it."""

    async def new_probe(self, user_id: uuid.UUID) -> NewProbe:
        """As `KeyService.new_probe`; the person becomes a key holder."""
        await self._hold_keys(user_id)
        probe_id, key = uuid.uuid4(), SealKey.generate()
        return NewProbe(probe_id, {
            "id": probe_id, "key_holder_id": user_id, "key_id": key.key_id,
            "wrap_id": f"probe-{probe_id}", "wrapped": os.urandom(60),
        }, KeySet(key))

    async def _hold_keys(self, user_id: uuid.UUID) -> None:
        async with get_db_connection().session() as session:
            await session.execute(
                insert(KeyHolder).values(id=user_id, generation=1, key_id=user_id.hex)
                .on_conflict_do_nothing()
            )

    async def new_account(
        self, session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID, *,
        dav: bool = False,
    ) -> NewAccount:
        """As `KeyService.new_account`; the person becomes a key holder."""
        await self._hold_keys(user_id)
        await held_version(session, user_id)
        key = TEST_KEYS.account_key(account_id)
        vault = TEST_KEYS.vault_of(user_id)
        assert vault is not None
        column = "dav_account_id" if dav else "account_id"
        rows = [
            AccountKey(**{column: account_id}, purpose=purpose, key_id=key_id,
                       wrap_id=f"{purpose}-{uuid.uuid4()}", wrapped=os.urandom(60))
            for purpose, key_id in (("seal", key.key_id), ("lookup", None))
        ]
        return NewAccount(account_id, rows, KeyRing(vault, frozenset({account_id})))
