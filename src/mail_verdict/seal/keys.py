"""
Whose keys the running code may use.

A `KeyRing` is one person's unlocked keys, as far as one Scope reaches. A
column type is handed a value and nothing else, so the ring travels in a
context variable, which asyncio tasks, threads started with
`asyncio.to_thread` and SQLAlchemy's greenlets all inherit:

- a request binds its Scope's ring in `api/deps.py`'s current_scope();
- background work opens `with scope.unsealed(account_id):` around the part
  that touches content;
- code that bound nothing gets NoKeysBound, never the stored bytes.

A task started inside such a block keeps the ring after the block ended.
Locking therefore empties the person's vault itself, which every ring made
from it reads through; it does not rely on rings being given back.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import uuid
import weakref
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

from mail_verdict.seal.codec import SealKey
from mail_verdict.seal.errors import AccountNotNamed, ForeignValue, NoKeysBound, PersonLocked

# Which key seals a column: the mail account's (shared with the sync service)
# or the person's own data key (rows only this server reads).
KeyedBy = Literal["account", "person"]


@dataclass(frozen=True, slots=True)
class KeySet:
    """The seal keys of one account or one person. New values are sealed and
    hashed with `current`; `older` ones open what has not been sealed again
    since all locks were changed. Their lookup secret is one and the same, so
    `current` makes every hash."""

    current: SealKey
    older: tuple[SealKey, ...] = ()

    def named(self, key_id: bytes) -> SealKey | None:
        """The key a stored value names, if it is one of these."""
        return next((k for k in (self.current, *self.older) if k.key_id == key_id), None)


class Vault:
    """One person's keys while they are unlocked. `lock()` empties it and
    `take_over()` replaces what is in it, both under every ring already
    handed out."""

    def __init__(
        self, person: KeySet, accounts: Mapping[uuid.UUID, KeySet],
        search_file_key: bytes | None = None, broken: frozenset[uuid.UUID] = frozenset(),
    ) -> None:
        self.person: KeySet | None = person
        self.accounts: Mapping[uuid.UUID, KeySet] = accounts
        self.search_file_key = search_file_key
        # Accounts of the person whose stored keys do not open.
        self.broken = broken

    def take_over(self, newer: Vault) -> None:
        """Hold what `newer` holds from now on."""
        self.person, self.accounts = newer.person, newer.accounts
        self.search_file_key, self.broken = newer.search_file_key, newer.broken

    def lock(self) -> None:
        """Drop the keys. Every ring over this vault is locked at once."""
        self.person, self.accounts, self.search_file_key = None, {}, None


@dataclass(frozen=True, slots=True)
class KeyRing:
    """A person's keys, limited to the mail and DAV accounts of one Scope."""

    vault: Vault
    account_ids: frozenset[uuid.UUID]

    def person_keys(self) -> KeySet:
        """The person's own data keys.

        Raises:
            PersonLocked: They were locked since the ring was made
        """
        if self.vault.person is None:
            raise PersonLocked("the person's keys are locked")
        return self.vault.person

    def account_keys(self) -> dict[uuid.UUID, KeySet]:
        """The keys of every account in reach."""
        self.person_keys()
        return {a: k for a, k in self.vault.accounts.items() if a in self.account_ids}

    def search_file_key(self) -> bytes:
        """The key of the person's search file."""
        self.person_keys()
        assert self.vault.search_file_key is not None
        return self.vault.search_file_key

    def key_with_id(self, key_id: bytes, domain: str) -> SealKey:
        """The key a stored value names, if this ring holds it."""
        if (key := self.person_keys().named(key_id)) is not None:
            return key
        for account_id, keys in self.vault.accounts.items():
            if (key := keys.named(key_id)) is not None and account_id in self.account_ids:
                return key
        raise ForeignValue(f"a value of {domain} is sealed with a key outside this scope")


@dataclass(frozen=True, slots=True)
class _Binding:
    """What is bound: a ring (None for a person who is locked) and the account
    new values are written for, once somebody named it."""

    ring: KeyRing | None
    account_id: uuid.UUID | None = None


_binding: ContextVar[_Binding | None] = ContextVar("mail_verdict_seal_keys", default=None)


def bind_keys(ring: KeyRing | None) -> None:
    """Bind a ring for the rest of the current task. For a request, whose task
    ends with it; anything longer-lived uses `unsealed`."""
    _binding.set(_Binding(ring))


@contextmanager
def unsealed(ring: KeyRing | None, account_id: uuid.UUID | None = None) -> Iterator[None]:
    """Act with `ring`, writing for `account_id` if one is given."""
    token = _binding.set(_Binding(ring, account_id))
    try:
        yield
    finally:
        _binding.reset(token)


@contextmanager
def sealing_for(account_id: uuid.UUID) -> Iterator[None]:
    """Name the account new account-keyed values belong to."""
    with unsealed(current_ring(), account_id):
        yield


def current_ring() -> KeyRing:
    """The bound ring.

    Raises:
        NoKeysBound: Nothing was bound
        PersonLocked: The bound person is locked
    """
    return _ring_of(_binding.get())


def writing_key(keyed_by: KeyedBy) -> SealKey:
    """The key a new value is sealed with.

    Raises:
        AccountNotNamed: Several accounts are in reach and none was named
        ForeignValue: The named account is not in reach
    """
    binding = _binding.get()
    ring = _ring_of(binding)
    if keyed_by == "person":
        return ring.person_keys().current
    keys = ring.account_keys()
    account_id = binding.account_id if binding is not None else None
    if account_id is not None:
        if account_id not in keys:
            raise ForeignValue(f"account {account_id} is outside this scope")
        return keys[account_id].current
    if len(keys) != 1:
        raise AccountNotNamed(f"{len(keys)} accounts are in reach; name one with sealing_for()")
    return next(iter(keys.values())).current


def lookup_keys(keyed_by: KeyedBy) -> Collection[SealKey]:
    """The keys an equality lookup has to try: a value may have been written
    under any account in reach."""
    ring = current_ring()
    if keyed_by == "person":
        return [ring.person_keys().current]
    return [keys.current for keys in ring.account_keys().values()]


def _ring_of(binding: _Binding | None) -> KeyRing:
    if binding is None:
        raise NoKeysBound("a sealed column was used outside any person's scope")
    if binding.ring is None:
        raise PersonLocked("the person's keys are locked")
    return binding.ring


class Arrivals:
    """Wakes one waiting loop when somebody's queued work may run."""

    def __init__(self) -> None:
        self._people: set[uuid.UUID] = set()
        self._event = asyncio.Event()

    def add(self, user_id: uuid.UUID) -> None:
        """Somebody arrived."""
        self._people.add(user_id)
        self._event.set()

    def nudge(self) -> None:
        """End the wait for another reason than somebody's arrival."""
        self._event.set()

    async def wait(self, timeout: float) -> set[uuid.UUID]:
        """Who arrived since the last call; waits up to `timeout` seconds for
        somebody or a nudge; the set is empty when nobody arrived."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._event.wait(), timeout)
        self._event.clear()
        arrived, self._people = self._people, set()
        return arrived


_Forget = Callable[[uuid.UUID], None]
_forgetters: list[Callable[[], _Forget | None]] = []


def when_locked(forget: _Forget) -> None:
    """Have `forget` called with whoever is locked: for what keeps something it
    read from opened content between requests. A method is held only as long as
    its object lives."""
    _forgetters.append(
        weakref.WeakMethod(forget) if inspect.ismethod(forget) else lambda: forget
    )


class Unlocked:
    """Everybody whose keys this process holds: where rings come from.

    A person is *unlocked* once their vault is here, and *ready* once their
    stored content also has the format this release writes (content/): requests
    are answered from the first moment on, queued work waits for the second.
    `seal/keeper.py` fills it; tests fill one of their own.
    """

    def __init__(self) -> None:
        self._vaults: dict[uuid.UUID, Vault] = {}
        self._ready: set[uuid.UUID] = set()
        self._arrivals: weakref.WeakSet[Arrivals] = weakref.WeakSet()

    def vault_of(self, user_id: uuid.UUID) -> Vault | None:
        """The person's vault, or None while they are locked."""
        return self._vaults.get(user_id)

    def people(self) -> list[uuid.UUID]:
        """Everybody who is unlocked."""
        return list(self._vaults)

    def ready_people(self) -> list[uuid.UUID]:
        """Everybody whose queued work may run now."""
        return list(self._ready)

    def arrivals(self) -> Arrivals:
        """A subscription for one loop, told of everybody who becomes ready
        for as long as the caller keeps it."""
        arrivals = Arrivals()
        self._arrivals.add(arrivals)
        return arrivals

    def hold(self, user_id: uuid.UUID, vault: Vault) -> None:
        """Take somebody's keys, or newer ones in place of those held, which
        ends every loop's wait: what it made with the old ones may be due again."""
        held = self._vaults.setdefault(user_id, vault)
        if held is not vault:
            held.take_over(vault)
            for arrivals in self._arrivals:
                arrivals.nudge()

    def set_ready(self, user_id: uuid.UUID) -> None:
        """Let the person's queued work run, and wake the loops for it."""
        if user_id in self._vaults and user_id not in self._ready:
            self._ready.add(user_id)
            for arrivals in self._arrivals:
                arrivals.add(user_id)

    def lock(self, user_id: uuid.UUID) -> None:
        """Drop somebody's keys, also under work that is running."""
        self._ready.discard(user_id)
        if (vault := self._vaults.pop(user_id, None)) is not None:
            vault.lock()
        for held in _forgetters:
            if (forget := held()) is not None:
                forget(user_id)


_unlocked = Unlocked()


def set_unlocked(source: Unlocked) -> None:
    """Configure where rings come from."""
    global _unlocked
    _unlocked = source


def unlocked() -> Unlocked:
    """Everybody whose keys this process holds."""
    return _unlocked


def ring_for(user_id: uuid.UUID, account_ids: frozenset[uuid.UUID]) -> KeyRing | None:
    """The ring of a person's scope, or None while they are locked."""
    vault = _unlocked.vault_of(user_id)
    return None if vault is None else KeyRing(vault, account_ids)


def broken_accounts(user_id: uuid.UUID) -> frozenset[uuid.UUID]:
    """The accounts of a person whose keys do not open. Nothing of theirs can
    be read, and a list that named one would fail as a whole."""
    vault = _unlocked.vault_of(user_id)
    return frozenset() if vault is None else vault.broken
