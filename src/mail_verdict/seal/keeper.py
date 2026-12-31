"""
Brings people's keys from the keeper into this process, and keeps them right.

The keeper (keeper/, its own service) holds each unlocked person's key in
memory. Postgres holds the data keys and account keys, wrapped with it. Every
process of this server that opens content runs one `KeyService`, which every
few seconds, and at once when something about keys changed,

- reads from the database whose keys there are and which version is current,
- repeats those versions to every copy of the keeper, which is how a copy that
  missed a key change drops the old key,
- fetches the keys of everybody who is unlocked there and not here, or whose
  keys changed, and hands them to `seal/keys.py`'s `Unlocked`,
- drops the keys of everybody whose key changed and is not unlocked under the
  new version, of mailboxes their person set aside (auth/parking.py), and of
  people who are gone, whose keys the keeper drops too.

So a restarted process has everybody's keys again before its first request,
without a device taking part. Keys are kept when the keeper loses them (all
copies restarted) or cannot be reached: nobody is locked out by that, and
`missing_in_keeper` names whose devices should unlock the keeper again.

Rows are only ever written here for new keys: a new person's (`create_person`)
and a new account's (`new_account`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

import asyncpg  # type: ignore[import-untyped]
from mail_verdict_keeper.client import (
    KeeperClient,
    LockedError,
    OutdatedError,
    RefusedError,
    RejectedError,
    UnreachableError,
    Version,
    seal_secret,
)
from mail_verdict_keeper.gate import SharedSecretGate, TokenGate
from mail_verdict_keeper.memory import Arena
from mail_verdict_keeper.recipient import Recipient
from mail_verdict_keeper.sealing import b64, unb64
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.config.loader import KeeperConfig
from mail_verdict.content import CURRENT_VERSION
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import AccountKey, KeyHolder, Opener, PersonKey
from mail_verdict.seal.codec import KEY_ID_LEN, SealKey, search_file_key
from mail_verdict.seal.errors import PersonLocked
from mail_verdict.seal.keys import KeyRing, KeySet, Unlocked, Vault, unsealed

logger = logging.getLogger(__name__)

# PostIMAP announces every change of a key row here.
_ROWS_CHANGED = "postimap_keys"
# This server announces here that somebody was unlocked, which changes no row.
_UNLOCKED = "mail_verdict_keys"

# The kinds the keeper is told. `account` is the one the sync service may ask for.
_ACCOUNT, _PERSON = "account", "person"
_SEAL, _LOOKUP = "seal", "lookup"
# In place of a key id: the person was removed.
_REMOVED = "removed"

_ARENA_SLOTS = 512
_FETCHES_AT_ONCE = 8

_KEY_ROWS = text("""
    SELECT h.id AS person, h.generation, h.key_id AS person_key_id, u.content_version,
           u.parked_at IS NOT NULL AS is_parked,
           k.account_id, k.kind, k.purpose, k.key_id, k.wrap_id, k.wrapped, k.retired
    FROM key_holders h
    JOIN users u ON u.id = h.id
    LEFT JOIN (
        SELECT user_id AS person, CAST(NULL AS uuid) AS account_id, 'person' AS kind,
               purpose, key_id, wrap_id, wrapped, retired_at IS NOT NULL AS retired
        FROM person_keys
        UNION ALL
        SELECT a.key_holder_id, a.id, 'account',
               ak.purpose, ak.key_id, ak.wrap_id, ak.wrapped, ak.retired_at IS NOT NULL
        FROM account_keys ak
        JOIN (SELECT id, key_holder_id FROM accounts
              UNION ALL SELECT id, key_holder_id FROM dav_accounts) a
          ON a.id = COALESCE(ak.account_id, ak.dav_account_id)
    ) k ON k.person = h.id
""")


class _WrappedKey(NamedTuple):
    """One key as stored."""

    account_id: uuid.UUID | None
    kind: str
    purpose: str
    key_id: bytes | None
    wrap_id: str
    wrapped: bytes
    retired: bool


@dataclass
class _Person:
    """What the database says about one person's keys."""

    version: Version
    content_version: int
    is_parked: bool
    keys: list[_WrappedKey] = field(default_factory=list)

    @property
    def fingerprint(self) -> tuple[Version, frozenset[tuple[str, bool]]]:
        """Differs whenever a vault made from an earlier state is out of date."""
        return self.version, frozenset((key.wrap_id, key.retired) for key in self.keys)


@dataclass(frozen=True)
class NewAccount:
    """The keys of a mail or DAV account that is about to be written.

    In the transaction they were made in, inside `with new.unsealed():`, insert
    the account, its owner row, and `rows` after them.
    """

    account_id: uuid.UUID
    rows: Sequence[AccountKey]
    _ring: KeyRing

    @contextmanager
    def unsealed(self) -> Iterator[None]:
        """Act as the person with the new account in reach, writing for it."""
        with unsealed(self._ring, self.account_id):
            yield


@dataclass(frozen=True)
class NewProbe:
    """The one-off key of a sign-in test, for before an account exists: the
    `sign_in_probes` columns that carry it wrapped, and the key itself, which
    opens this one row and nothing of the person's."""

    probe_id: uuid.UUID
    columns: dict[str, Any]
    _key: KeySet

    @contextmanager
    def unsealed(self) -> Iterator[None]:
        """Write or read the row."""
        vault = Vault(self._key, {self.probe_id: self._key})
        with unsealed(KeyRing(vault, frozenset({self.probe_id})), self.probe_id):
            yield


class KeyService:
    """Keeps an `Unlocked` in step with the keeper and the database."""

    def __init__(
        self,
        db: DatabaseConnection,
        client: KeeperClient,
        unlocked: Unlocked,
        *,
        dsn: str,
        interval_seconds: float,
        listener: asyncio.Server | None = None,
        prepare: Callable[[uuid.UUID], Awaitable[None]] | None = None,
        upgrade: Callable[[uuid.UUID], Awaitable[bool]] | None = None,
        on_change: Callable[[uuid.UUID, bool], Awaitable[None]] | None = None,
        on_missing: Callable[[uuid.UUID], Awaitable[None]] | None = None,
        reports_set_back: bool = False,
    ) -> None:
        """
        Args:
            db: Database connection, to the primary
            client: The keeper's copies
            unlocked: Whom this process holds keys of; filled here
            dsn: asyncpg-style address of the same database, for LISTEN
            interval_seconds: Longest time between two rounds
            listener: What shows this process's public key (`connect_keeper`)
            prepare: Awaited with a person's keys open before anything else
                sees them: loads what is kept in memory while they are here
            upgrade: Brings one person's stored content up to date and says
                whether it is (content/upgrade.py). None in a process that
                waits for another one to do it
            on_change: Told that a person was locked (True) or unlocked
            on_missing: Told that the keeper lost the keys of a person this
                process still holds: one of their devices should unlock
            reports_set_back: Whether this process logs who is left out of
                unlocking because the database names an older version of
                their key than was seen before; one process of a server does
        """
        self._db, self._client, self._unlocked = db, client, unlocked
        self._dsn, self._interval = dsn, interval_seconds
        self._listener, self._prepare = listener, prepare
        self._upgrade, self._on_change, self._on_missing = upgrade, on_change, on_missing
        self._reports_set_back = reports_set_back
        self._reported_set_back: set[uuid.UUID] = set()
        self._built: dict[uuid.UUID, Any] = {}
        # Keys of accounts whose rows were not seen yet: a round that read the
        # rows before the account was committed must not take them away.
        self._just_made: dict[uuid.UUID, dict[uuid.UUID, KeySet]] = {}
        self._upgrading: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._round = asyncio.Lock()
        self._wake = asyncio.Event()
        self._listening: asyncpg.Connection | None = None
        self._task: asyncio.Task[None] | None = None
        self.missing_in_keeper: frozenset[uuid.UUID] = frozenset()
        # People who were removed, each with a version above their last one.
        self._removed: dict[uuid.UUID, Version] = {}
        # Everybody with keys the keeper is without, held here or not; None
        # while no copy of it can say.
        self.without_keys: frozenset[uuid.UUID] | None = None

    @property
    def client(self) -> KeeperClient:
        """The keeper, for what is asked of it about ways in (auth/ways_in.py)."""
        return self._client

    async def start(self) -> None:
        """Fetch the keys of everybody who is unlocked, then stay in step."""
        await self._attempt()
        self._task = asyncio.create_task(self._loop(), name="key-service")

    async def stop(self) -> None:
        """Stop, and drop every key."""
        for task in (self._task, *self._upgrading.values()):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._task = None
        if self._listening is not None:
            await self._listening.close()
        for user_id in list(self._built):
            self._unlocked.lock(user_id)
        if self._listener is not None:
            self._listener.close()
        await self._client.http.aclose()

    async def refresh(self) -> None:
        """One round, now."""
        async with self._round:
            people = await self._read()
            for gone in self._built.keys() - people.keys():
                self._overtake(gone, self._built[gone][0])
                await self._lock(gone)
            # A mailbox set aside is at rest. The keeper is not told to refuse
            # it: one of its ways in brings it back.
            resting = {p for p, state in people.items() if state.is_parked}
            for person in self._built.keys() & resting:
                await self._lock(person)
            answers = await self._client.tell({
                **{str(p): s.version for p, s in people.items()},
                **{str(p): v for p, v in self._removed.items() if p not in people},
            })
            states = [reply["persons"] for reply in answers.values()]
            open_ids = {
                p for p in people.keys() - resting
                if any(s.get(str(p)) == "open" for s in states)
            }
            knows = any(reply["filled"] for reply in answers.values())
            self.without_keys = (
                frozenset(people.keys() - resting - open_ids) if knows else None
            )
            if knows:
                missing = frozenset(self._built.keys() - open_ids)
                newly, self.missing_in_keeper = missing - self.missing_in_keeper, missing
                if self._on_missing is not None:
                    for person in newly:
                        await self._on_missing(person)
                for person in self._built.keys() - open_ids:
                    if self._built[person][0] != people[person].version:
                        await self._lock(person)
            at_once = asyncio.Semaphore(_FETCHES_AT_ONCE)

            async def bring(person: uuid.UUID) -> None:
                async with at_once:
                    await self._fetch(person, people[person])

            await asyncio.gather(*(
                bring(p) for p in open_ids if self._built.get(p) != people[p].fingerprint
            ))
            for person in self._built.keys() & people.keys():
                self._note_ready(person, people[person].content_version)
            if self._reports_set_back and states:
                await self._report_set_back(people, states)

    async def _report_set_back(
        self, people: dict[uuid.UUID, _Person], states: list[dict[str, str]],
    ) -> None:
        """Log, once per person, who is left out of unlocking: the client
        tells no copy a version below one it has sent, so no answer names them,
        and a copy that has heard a newer one says `outdated`."""
        behind = set()
        for person in people:
            said = [s[str(person)] for s in states if str(person) in s]
            if not said or "outdated" in said:
                behind.add(person)
        self._reported_set_back &= behind
        unreported = behind - self._reported_set_back
        if not unreported:
            return
        # A change committed since `people` was read looks the same: read again.
        now = await self._read()
        for person in unreported:
            told = people[person].version.generation
            if person in now and now[person].version.generation <= told:
                logger.error(
                    "A person is left out of unlocking: the database names an older version "
                    "of their key than was seen before",
                    extra={"user_id": str(person)},
                )
                self._reported_set_back.add(person)

    async def forget(self, people: dict[uuid.UUID, Version]) -> None:
        """Have every copy of the keeper drop the keys of people whose rows were
        just deleted, under the versions those rows had. A copy that cannot be
        reached hears it from the others, or in a later round."""
        for person, version in people.items():
            self._overtake(person, version)
        await self.announce()
        await self.refresh()

    def _overtake(self, person: uuid.UUID, version: Version) -> None:
        """Tell the keeper from now on of a version above the last one, which
        goes with no key: it drops the key it holds and refuses every older
        version, one from a backup included."""
        self._removed[person] = Version(version.generation + 1, _REMOVED)

    async def announce(self) -> None:
        """Somebody was unlocked: have every process look at once."""
        async with self._db.session() as session:
            await session.execute(text("SELECT pg_notify(:c, '')"), {"c": _UNLOCKED})

    async def create_person(
        self, user_id: uuid.UUID, opener_id: uuid.UUID, kind: str, secret: bytes,
    ) -> None:
        """Make the keys of a person who has none, with a first way in.

        Args:
            user_id: The person; the `users` row exists
            opener_id: Id of the new way in
            kind: Its `openers.kind`
            secret: Its secret, 15 to 64 bytes
        """
        person, opener = str(user_id), str(opener_id)
        made = await self._client.call("/create", {
            "person": person, "generation": 1, "opener": opener, "tag": [],
            **await self._sealed_secret(person, opener, secret),
        })
        version = Version(made["generation"], made["key_id"])
        names = new_key_names()
        reply = await self._client.request(
            "/keys/new", person, version, items=key_items(_PERSON, names),
        )
        entry = made["opener"]
        async with self._db.session() as session:
            session.add(KeyHolder(id=user_id, generation=version.generation,
                                  key_id=version.key_id))
            session.add_all(
                PersonKey(user_id=user_id, **row) for row in key_rows(names, reply["wrapped"])
            )
            session.add(Opener(
                id=opener_id, user_id=user_id, kind=kind, public=unb64(entry["public"]),
                sealed=unb64(entry["sealed"]), tag=unb64(entry["tag"]),
            ))
        await self.announce()
        await self.refresh()

    async def unlock(self, user_id: uuid.UUID, opener_id: uuid.UUID, secret: bytes) -> None:
        """Unlock a person with the secret of one of their ways in.

        Raises:
            RejectedError: The secret does not open that way in
            UnreachableError: No copy of the keeper answers
        """
        async with self._db.session() as session:
            holder = await session.get(KeyHolder, user_id)
            opener = await session.get(Opener, opener_id)
        if holder is None or opener is None or opener.user_id != user_id:
            raise RejectedError(422, "no such way in")
        await self._client.request(
            "/unlock", str(user_id), Version(holder.generation, holder.key_id), tag=[],
            entry={
                "id": str(opener.id), "public": b64(opener.public),
                "sealed": b64(opener.sealed), "tag": b64(opener.tag),
            },
            **await self._sealed_secret(str(user_id), str(opener_id), secret),
        )
        await self.announce()
        await self.refresh()

    async def new_account(
        self, session: AsyncSession, user_id: uuid.UUID, account_id: uuid.UUID, *,
        dav: bool = False,
    ) -> NewAccount:
        """Make the keys of an account that is about to be created.

        They are wrapped with the person's key of this moment, so `session` is
        the one the account is written in: until its transaction ends, a change
        of that key waits, and then finds the account.

        Raises:
            PersonLocked: The person is not unlocked
        """
        names = new_key_names()
        wrapped, keys = await self._make(session, user_id, account_id, names)
        vault = self._unlocked.vault_of(user_id)
        if vault is None:
            raise PersonLocked("the person's keys are locked")
        account = _key_set(keys)
        assert account is not None
        holds = Vault(
            KeyRing(vault, frozenset()).person_keys(), {**vault.accounts, account_id: account},
            vault.search_file_key, vault.broken,
        )
        vault.take_over(holds)
        self._just_made.setdefault(user_id, {})[account_id] = account
        column = "dav_account_id" if dav else "account_id"
        return NewAccount(
            account_id,
            [
                AccountKey(**{column: account_id}, **row)
                for row in key_rows(names, wrapped)
            ],
            KeyRing(vault, frozenset({account_id})),
        )

    async def new_probe(self, user_id: uuid.UUID) -> NewProbe:
        """Make the key a sign-in test is written with.

        Raises:
            PersonLocked: The person is not unlocked
        """
        probe_id, key_id = uuid.uuid4(), os.urandom(KEY_ID_LEN)
        names = [(_SEAL, key_id, f"probe-{probe_id}")]
        async with self._db.session() as session:
            wrapped, [(_, secret)] = await self._make(session, user_id, probe_id, names)
        [row] = key_rows(names, wrapped)
        # The sync service makes the same key of it. No hash is made with it.
        key = SealKey.from_secrets(key_id, secret, secret)
        return NewProbe(
            probe_id,
            {"id": probe_id, "key_holder_id": user_id, "key_id": key_id,
             "wrap_id": row["wrap_id"], "wrapped": row["wrapped"]},
            KeySet(key),
        )

    async def _make(
        self, session: AsyncSession, user_id: uuid.UUID, owner_id: uuid.UUID,
        names: Sequence[tuple[str, bytes | None, str]],
    ) -> tuple[list[dict[str, str]], list[tuple[_WrappedKey, bytes]]]:
        """New keys for something of a person's that both services read: as
        the keeper wrapped them, and opened."""
        version = await held_version(session, user_id)
        if version is None or self._unlocked.vault_of(user_id) is None:
            raise PersonLocked("the person's keys are locked")
        try:
            reply = await self._client.request(
                "/keys/new", str(user_id), version, items=key_items(_ACCOUNT, names),
            )
            wrapped = {item["id"]: unb64(item["key"]) for item in reply["wrapped"]}
            return reply["wrapped"], await self._open(user_id, version, [
                _WrappedKey(owner_id, _ACCOUNT, purpose, key_id, wrap_id, wrapped[wrap_id], False)
                for purpose, key_id, wrap_id in names
            ])
        except LockedError as error:
            raise PersonLocked("the person's keys are locked") from error

    async def _sealed_secret(self, person: str, opener: str, secret: bytes) -> dict[str, Any]:
        transport = await self._client.transport()
        return seal_secret(self._client.arena, transport, person, opener, secret)

    async def _loop(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._interval)
            self._wake.clear()
            await self._attempt()

    async def _attempt(self) -> None:
        """One round that reports a failure instead of raising it: the next
        round tries again, and everybody keeps the keys that are here."""
        try:
            await self._listen()
            await self.refresh()
        except Exception:
            logger.exception("Could not bring the keys in step with the keeper")

    async def _listen(self) -> None:
        if self._listening is not None and not self._listening.is_closed():
            return
        self._listening = await asyncpg.connect(self._dsn)
        for channel in (_ROWS_CHANGED, _UNLOCKED):
            await self._listening.add_listener(channel, lambda *_: self._wake.set())

    async def _read(self) -> dict[uuid.UUID, _Person]:
        async with self._db.session() as session:
            rows = (await session.execute(_KEY_ROWS)).all()
        people: dict[uuid.UUID, _Person] = {}
        for row in rows:
            person = people.setdefault(
                row.person, _Person(Version(row.generation, row.person_key_id),
                                    row.content_version, row.is_parked),
            )
            if row.wrap_id is not None:
                person.keys.append(_WrappedKey(
                    row.account_id, row.kind, row.purpose, row.key_id, row.wrap_id,
                    row.wrapped, row.retired,
                ))
        return people

    async def _fetch(self, user_id: uuid.UUID, person: _Person) -> None:
        """Fetch one person's keys and hold them."""
        try:
            opened = await self._open_what_opens(user_id, person)
        except LockedError, OutdatedError, UnreachableError, RefusedError, RejectedError:
            # The next round reads the row again; what is held stays held.
            logger.warning("Could not fetch a person's keys", extra={"user_id": str(user_id)},
                           exc_info=True)
            return
        own = _key_set([k for k in opened if k[0].account_id is None])
        if own is None:
            logger.error("A person has no complete keys", extra={"user_id": str(user_id)})
            return
        current = next(
            secret for key, secret in opened
            if key.account_id is None and key.purpose == _SEAL and not key.retired
        )
        accounts = {}
        for account_id in {k.account_id for k, _ in opened if k.account_id is not None}:
            keys = _key_set([k for k in opened if k[0].account_id == account_id])
            if keys is not None:
                accounts[account_id] = keys
        made = self._just_made.get(user_id, {})
        for seen in made.keys() & accounts.keys():
            del made[seen]
        held = {**made, **accounts}
        broken = {k.account_id for k in person.keys if k.account_id is not None} - held.keys()
        vault = Vault(own, held, search_file_key(current), frozenset(broken))
        if self._prepare is not None:
            with unsealed(KeyRing(vault, frozenset(accounts))):
                await self._prepare(user_id)
        was_locked = self._unlocked.vault_of(user_id) is None
        self._unlocked.hold(user_id, vault)
        self._built[user_id] = person.fingerprint
        if was_locked and self._on_change is not None:
            await self._on_change(user_id, False)

    async def _open_what_opens(
        self, user_id: uuid.UUID, person: _Person,
    ) -> list[tuple[_WrappedKey, bytes]]:
        """A person's keys. The keeper opens all that it is shown or nothing,
        so where it refuses it is asked account by account: a key that does not
        open costs its account and not the person."""
        try:
            return await self._open(user_id, person.version, person.keys)
        except RejectedError as error:
            if error.status != 422:
                raise
        opened = await self._open(
            user_id, person.version, [k for k in person.keys if k.account_id is None],
        )
        for account_id in {k.account_id for k in person.keys if k.account_id is not None}:
            try:
                opened += await self._open(
                    user_id, person.version, [k for k in person.keys if k.account_id == account_id],
                )
            except RejectedError as error:
                if error.status != 422:
                    raise
                logger.error("The keys of an account do not open",
                             extra={"account_id": str(account_id)})
        return opened

    async def _open(
        self, user_id: uuid.UUID, version: Version, keys: Sequence[_WrappedKey],
    ) -> list[tuple[_WrappedKey, bytes]]:
        """The secrets themselves, as the keeper unwraps them."""
        secrets = await self._client.keys(str(user_id), version, [
            {"kind": key.kind, "id": key.wrap_id, "key": b64(bytes(key.wrapped))} for key in keys
        ])
        opened = []
        for key, secret in zip(keys, secrets, strict=True):
            with secret.dropping():
                opened.append((key, bytes(secret.view)))
        return opened

    async def _lock(self, user_id: uuid.UUID) -> None:
        self._unlocked.lock(user_id)
        self._built.pop(user_id, None)
        self._just_made.pop(user_id, None)
        if self._on_change is not None:
            await self._on_change(user_id, True)

    def _note_ready(self, user_id: uuid.UUID, content_version: int) -> None:
        """Let queued work run, once the content has this release's format."""
        if content_version >= CURRENT_VERSION:
            self._unlocked.set_ready(user_id)
        elif self._upgrade is not None and user_id not in self._upgrading:
            self._upgrading[user_id] = asyncio.create_task(
                self._bring_up_to_date(self._upgrade, user_id), name="content-upgrade",
            )

    async def _bring_up_to_date(
        self, upgrade: Callable[[uuid.UUID], Awaitable[bool]], user_id: uuid.UUID,
    ) -> None:
        """Whether it worked is read from the database in the next round,
        which starts it again where it did not."""
        try:
            if await upgrade(user_id):
                await self.announce()
        except PersonLocked:
            pass
        except Exception:
            logger.exception("Bringing a person's content up to date failed",
                             extra={"user_id": str(user_id)})
        finally:
            del self._upgrading[user_id]


async def held_version(session: AsyncSession, user_id: uuid.UUID) -> Version | None:
    """The version of a person's key, which stays the current one until this
    transaction ends. Whatever is stored wrapped or tagged with that key is
    stored in such a transaction. Asked before anything else is locked in it,
    or it could wait for a key change that waits for it."""
    holder = await session.get(KeyHolder, user_id, with_for_update={"read": True})
    return None if holder is None else Version(holder.generation, holder.key_id)


def new_key_names() -> list[tuple[str, bytes | None, str]]:
    """Purpose, key id and wrap id of an owner's two new keys."""
    return [
        (_SEAL, os.urandom(KEY_ID_LEN), f"{_SEAL}-{uuid.uuid4()}"),
        (_LOOKUP, None, f"{_LOOKUP}-{uuid.uuid4()}"),
    ]


def key_items(kind: str, names: Sequence[tuple[str, bytes | None, str]]) -> list[dict[str, str]]:
    return [{"kind": kind, "id": wrap_id} for _, _, wrap_id in names]


def key_rows(
    names: Sequence[tuple[str, bytes | None, str]], wrapped: Sequence[dict[str, str]],
) -> list[dict[str, Any]]:
    """The columns `person_keys` and `account_keys` share, for new keys."""
    by_id = {item["id"]: unb64(item["key"]) for item in wrapped}
    return [
        {"purpose": purpose, "key_id": key_id, "wrap_id": wrap_id, "wrapped": by_id[wrap_id]}
        for purpose, key_id, wrap_id in names
    ]


def _key_set(opened: Sequence[tuple[_WrappedKey, bytes]]) -> KeySet | None:
    """One owner's keys, or None when a current one or the lookup key is missing."""
    lookup = next((secret for key, secret in opened if key.purpose == _LOOKUP), None)
    if lookup is None:
        return None
    current, older = None, []
    for key, secret in opened:
        if key.purpose != _SEAL or key.key_id is None:
            continue
        made = SealKey.from_secrets(bytes(key.key_id), secret, lookup)
        if key.retired:
            older.append(made)
        else:
            current = made
    return None if current is None else KeySet(current, tuple(older))


async def connect_keeper(
    config: KeeperConfig, port_index: int,
) -> tuple[KeeperClient, asyncio.Server | None]:
    """
    The keeper as one process of this server reaches it.

    Args:
        config: The `keeper` section
        port_index: Which of `recipient_ports` this process shows its key at

    Returns:
        The client, and on Kubernetes the listener showing this process's
        public key, which the caller closes
    """
    arena = Arena(_ARENA_SLOTS)
    if not config.token_file:
        gate = SharedSecretGate(Path(config.secrets_dir), "app")
        return KeeperClient(gate, config.addresses, arena, Recipient(arena)), None
    recipient = Recipient(arena, config.recipient_ports[port_index])
    client = KeeperClient(
        TokenGate(Path(config.token_file)), config.addresses, arena, recipient,
    )
    return client, await recipient.serve()


_service: KeyService | None = None


def set_key_service(service: KeyService | None) -> None:
    """Configure the process's key service."""
    global _service
    _service = service


def get_key_service() -> KeyService:
    """The process's key service."""
    if _service is None:
        raise RuntimeError("the key service is not running")
    return _service


__all__ = [
    "KeyService", "NewAccount", "connect_keeper", "get_key_service", "held_version",
    "set_key_service",
]
