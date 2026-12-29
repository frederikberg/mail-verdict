"""Which person keys this copy holds, and the one rule that orders unlock and key change.

Every person has a version in the database: a generation that only grows, and the id of the person
key it goes with. A key change raises the generation in the database first. Every caller names the
version it read there, and a copy:

  - hands out a key only under exactly the version the caller named;
  - remembers the newest version anybody named and drops every key that does not belong to it;
  - never goes back: a version older than the newest known is refused.

So a copy that missed a change cannot undo it, whoever it talks to first, and copies need no vote.
"""

from __future__ import annotations

from typing import NamedTuple

from mail_verdict_keeper.memory import Arena, Secret
from mail_verdict_keeper.sealing import key_id


class Version(NamedTuple):
    """What the database says about a person's key."""

    generation: int
    key_id: str


class Held(NamedTuple):
    """One person key and the generation it was unlocked under."""

    generation: int
    key: Secret


class OutdatedError(Exception):
    """The version named is older than one already seen."""


class Store:
    """The keys of one copy. Every method runs without awaiting, so each is one step."""

    def __init__(self, arena: Arena) -> None:
        """Start empty."""
        self.arena = arena
        self.newest: dict[str, Version] = {}
        self._held: dict[str, dict[str, Held]] = {}

    def _fits(self, person: str, version: Version) -> bool:
        """Whether a key may be kept: of the newest version known, or of a change not committed."""
        newest = self.newest.get(person)
        return newest is None or version == newest or version.generation > newest.generation

    def settle(self, person: str, version: Version) -> None:
        """Take note of the database's version and drop what it has overtaken."""
        if not self._fits(person, version):
            raise OutdatedError
        self.newest[person] = version
        keys = self._held.get(person, {})
        for name, held in list(keys.items()):
            if not self._fits(person, Version(held.generation, name)):
                keys.pop(name).key.drop()

    def put(self, person: str, version: Version, key: Secret) -> bool:
        """Keep a key, or drop it when it is overtaken or not the key its id names."""
        keys = self._held.setdefault(person, {})
        known = keys.get(version.key_id)
        if not self._fits(person, version) or key_id(self.arena, key) != version.key_id:
            key.drop()
            return False
        if known:
            key.drop()
            keys[version.key_id] = Held(max(known.generation, version.generation), known.key)
        else:
            keys[version.key_id] = Held(version.generation, key)
        return True

    def get(self, person: str, version: Version) -> Secret | None:
        """The key for exactly this version, or None while the person is locked here."""
        self.settle(person, version)
        held = self._held.get(person, {}).get(version.key_id)
        return held.key if held and held.generation == version.generation else None

    def all(self) -> dict[tuple[str, Version], Secret]:
        """Every key held, uncommitted changes included."""
        return {
            (person, Version(held.generation, name)): held.key
            for person, keys in self._held.items()
            for name, held in keys.items()
        }
