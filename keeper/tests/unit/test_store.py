"""The version rule, in one copy's store."""

from __future__ import annotations

import pytest

from mail_verdict_keeper.memory import Arena, Secret
from mail_verdict_keeper.sealing import key_id
from mail_verdict_keeper.store import OutdatedError, Store, Version


@pytest.fixture
def store() -> Store:
    """An empty store."""
    return Store(Arena(64))


def fresh(store: Store, generation: int) -> tuple[Version, Secret]:
    """A random key and the version that names it."""
    key = store.arena.take(32)
    key.fill_random()
    return Version(generation, key_id(store.arena, key)), key


def test_a_key_is_handed_out_only_under_the_version_it_was_unlocked_for(store: Store) -> None:
    version, key = fresh(store, 4)
    store.put("p", version, key)

    assert store.get("p", version) is key
    assert store.get("p", Version(5, version.key_id)) is None


def test_a_changed_key_is_not_handed_out_under_the_generation_before_its_commit(
    store: Store,
) -> None:
    changed, key = fresh(store, 5)
    store.put("p", changed, key)

    assert store.get("p", Version(4, changed.key_id)) is None
    assert store.get("p", changed) is key


def test_a_copy_that_missed_a_change_drops_the_old_key_and_refuses_the_old_version(
    store: Store,
) -> None:
    old, key = fresh(store, 4)
    store.put("p", old, key)
    new, _ = fresh(store, 5)

    assert store.get("p", new) is None

    assert store.arena.slots_used == 1, "only the unused fresh key is left in secret memory"
    with pytest.raises(OutdatedError):
        store.get("p", old)
    assert not store.put("p", old, store.arena.take(32))


def test_of_two_changes_at_once_the_committed_one_stays(store: Store) -> None:
    old, key = fresh(store, 4)
    store.put("p", old, key)
    first, first_key = fresh(store, 5)
    second, second_key = fresh(store, 5)
    store.put("p", first, first_key)
    store.put("p", second, second_key)
    assert store.get("p", old) is key, "until the commit the old key serves"

    assert store.get("p", second) is second_key

    assert list(store.all()) == [("p", second)]
    with pytest.raises(OutdatedError):
        store.get("p", first)


def test_a_key_that_is_not_the_one_its_id_names_is_not_kept(store: Store) -> None:
    version, _ = fresh(store, 1)
    _, other = fresh(store, 1)

    assert not store.put("p", version, other)
    assert store.get("p", version) is None
