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

import uuid
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal, Protocol

from mail_verdict.seal.codec import SealKey
from mail_verdict.seal.errors import AccountNotNamed, ForeignValue, NoKeysBound, PersonLocked

# Which key seals a column: the mail account's (shared with the sync service)
# or the person's own data key (rows only this server reads).
KeyedBy = Literal["account", "person"]


class Vault:
    """One person's keys while they are unlocked. `lock()` empties it."""

    def __init__(self, person: SealKey, accounts: Mapping[uuid.UUID, SealKey]) -> None:
        self.person: SealKey | None = person
        self.accounts: dict[uuid.UUID, SealKey] = dict(accounts)

    def lock(self) -> None:
        """Drop the keys. Every ring over this vault is locked at once."""
        self.person = None
        self.accounts = {}


@dataclass(frozen=True, slots=True)
class KeyRing:
    """A person's keys, limited to the accounts of one Scope."""

    vault: Vault
    account_ids: frozenset[uuid.UUID]

    def person_key(self) -> SealKey:
        """The person's own data key."""
        if self.vault.person is None:
            raise PersonLocked("the person's keys are locked")
        return self.vault.person

    def account_keys(self) -> dict[uuid.UUID, SealKey]:
        """The key of every account in reach."""
        self.person_key()
        return {a: k for a, k in self.vault.accounts.items() if a in self.account_ids}

    def key_with_id(self, key_id: bytes, domain: str) -> SealKey:
        """The key a stored value names, if this ring holds it."""
        person = self.person_key()
        if person.key_id == key_id:
            return person
        for account_id, key in self.vault.accounts.items():
            if key.key_id == key_id and account_id in self.account_ids:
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
        return ring.person_key()
    keys = ring.account_keys()
    account_id = binding.account_id if binding is not None else None
    if account_id is not None:
        if account_id not in keys:
            raise ForeignValue(f"account {account_id} is outside this scope")
        return keys[account_id]
    if len(keys) != 1:
        raise AccountNotNamed(f"{len(keys)} accounts are in reach; name one with sealing_for()")
    return next(iter(keys.values()))


def lookup_keys(keyed_by: KeyedBy) -> Collection[SealKey]:
    """The keys an equality lookup has to try: a value may have been written
    under any account in reach."""
    ring = current_ring()
    return [ring.person_key()] if keyed_by == "person" else list(ring.account_keys().values())


def _ring_of(binding: _Binding | None) -> KeyRing:
    if binding is None:
        raise NoKeysBound("a sealed column was used outside any person's scope")
    if binding.ring is None:
        raise PersonLocked("the person's keys are locked")
    return binding.ring


class KeySource(Protocol):
    """Where unlocked keys come from."""

    def vault_of(self, user_id: uuid.UUID) -> Vault | None:
        """The person's vault, or None while they are locked."""

    def unlocked_accounts(self) -> Collection[uuid.UUID]:
        """The mail accounts of everybody who is unlocked: what a job walking
        all accounts may take on, so that locked mail neither fails it nor
        fills up its batches."""


class NobodyUnlocked:
    """The source before one is configured: everybody is locked."""

    def vault_of(self, user_id: uuid.UUID) -> Vault | None:
        """Always None."""
        return None

    def unlocked_accounts(self) -> Collection[uuid.UUID]:
        """None of them."""
        return ()


_source: KeySource = NobodyUnlocked()


def set_key_source(source: KeySource) -> None:
    """Configure where rings come from."""
    global _source
    _source = source


def unlocked_accounts() -> list[uuid.UUID]:
    """The mail accounts background work may take on right now."""
    return list(_source.unlocked_accounts())


def ring_for(user_id: uuid.UUID, account_ids: frozenset[uuid.UUID]) -> KeyRing | None:
    """The ring of a person's scope, or None while they are locked."""
    vault = _source.vault_of(user_id)
    return None if vault is None else KeyRing(vault, account_ids)
