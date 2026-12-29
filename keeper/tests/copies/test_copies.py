"""Three copies as three processes: crashes, freezes, key changes, and a database set back."""

from __future__ import annotations

import asyncio
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
from world import Copies, World, make_secrets

from mail_verdict_keeper.client import LockedError, OutdatedError, UnreachableError

BROKEN = [sys.executable, str(Path(__file__).parent.parent / "broken_rule.py")]


def alone(copies: Copies, world: World, index: int) -> World:
    """A caller of one copy only that sees the same database, without the app's own memory."""
    other = copies.world(only=index)
    other.rows, other.truth = world.rows, world.truth
    return other


async def served_by(copies: Copies, world: World, person: str) -> list[bool]:
    """For every copy, asked alone, whether it hands out the person's keys."""
    served = []
    for index in range(len(copies.ports)):
        try:
            await alone(copies, world, index).fetch(person)
            served.append(True)
        except LockedError:
            served.append(False)
    return served


async def test_one_copy_alone_says_locked_right_after_a_start_and_a_device_unlocks(
    tmp_path: Path,
) -> None:
    copies = Copies(tmp_path, [55620])
    try:
        copies.start()
        world = copies.world()
        secret = await world.person("p")
        copies.kill(0)
        copies.start()

        (state,) = (await world.client.tell({"p": world.rows["p"].version})).values()
        assert (state["filled"], state["persons"]) == (True, {"p": "locked"})

        assert (await world.unlock("p", "phone", secret))["copies"] == 1
        await world.fetch("p")
    finally:
        copies.stop()


async def test_an_unlock_at_one_copy_serves_at_all_three_when_it_returns(copies: Copies) -> None:
    copies.start()
    world = copies.world()

    await world.person("p")

    assert await served_by(copies, world, "p") == [True, True, True]


async def test_a_crashed_copy_is_filled_by_the_others_and_callers_notice_nothing(
    copies: Copies,
) -> None:
    copies.start()
    world = copies.world()
    await world.person("p")

    copies.kill(1)
    await world.fetch("p")
    copies.start(1)
    await world.fetch("p")
    copies.answer(1, "filled")

    assert await served_by(copies, world, "p") == [True, True, True]


async def test_the_last_copy_standing_fills_the_two_that_were_lost(copies: Copies) -> None:
    copies.start()
    world = copies.world()
    await world.person("p")

    copies.kill(0, 2)
    await world.fetch("p")
    copies.start(0, 2)
    copies.answer(0, "filled")
    copies.answer(2, "filled")

    assert await served_by(copies, world, "p") == [True, True, True]


async def test_with_all_copies_lost_everybody_is_locked_and_one_unlock_serves_all_three(
    copies: Copies,
) -> None:
    copies.start()
    world = copies.world()
    secret = await world.person("p")

    copies.kill(0, 1, 2)
    with pytest.raises(UnreachableError):
        await world.fetch("p")
    copies.start()
    with pytest.raises(LockedError):
        await world.fetch("p")
    assert await served_by(copies, world, "p") == [False, False, False]

    assert (await world.unlock("p", "phone", secret))["copies"] == 3
    assert await served_by(copies, world, "p") == [True, True, True]


async def stale_copy(copies: Copies) -> list[str]:
    """A copy is frozen while the person key changes; what it then does that it must not."""
    copies.start()
    world = copies.world()
    await world.person("p")
    old = world.rows["p"]
    wrong = []

    copies.freeze(2)
    await world.change("p")
    copies.thaw(2)

    waking = alone(copies, world, 2)
    try:
        await waking.fetch("p")
    except LockedError:
        pass
    late = alone(copies, world, 2)
    late.rows = {"p": old}
    try:
        await late.fetch("p")
        wrong.append("the frozen copy handed out keys under the version before the change")
    except OutdatedError:
        pass
    return wrong


async def set_back(copies: Copies) -> list[str]:
    """The database row is set back to before a key change; which copies go along with it."""
    copies.start()
    world = copies.world()
    await world.person("p")
    old = world.rows["p"]
    await world.change("p")
    await world.fetch("p")
    wrong = []

    world.rows["p"] = old
    for round_ in ("at once", "after every copy was replaced in turn"):
        for index in range(3):
            try:
                await alone(copies, world, index).fetch("p")
                wrong.append(f"copy {index} served the row that was set back, {round_}")
            except OutdatedError:
                pass
        for index in range(3):
            copies.kill(index)
            copies.start(index)
            copies.answer(index, "filled")
    return wrong


async def test_a_copy_frozen_during_a_key_change_never_serves_the_old_version(
    copies: Copies,
) -> None:
    assert await stale_copy(copies) == []


async def test_a_row_set_back_in_the_database_is_refused_by_every_copy(copies: Copies) -> None:
    assert await set_back(copies) == []


@pytest.mark.parametrize("trial", [stale_copy, set_back])
async def test_the_trials_notice_a_keeper_without_the_version_rule(
    tmp_path: Path, trial: object
) -> None:
    broken = Copies(tmp_path, [55621, 55622, 55623], BROKEN)
    try:
        assert await trial(broken) != []  # type: ignore[operator]
    finally:
        broken.stop()


async def test_the_app_itself_refuses_a_generation_below_one_it_has_read(copies: Copies) -> None:
    copies.start()
    world = copies.world()
    await world.person("p")
    old = world.rows["p"]
    await world.change("p")
    await world.fetch("p")
    copies.stop()

    world.rows["p"] = old

    with pytest.raises(OutdatedError):
        await world.fetch("p")


async def test_a_frozen_copy_catches_up_with_a_key_change_by_itself(copies: Copies) -> None:
    copies.start()
    world = copies.world()
    await world.person("p")
    copies.freeze(2)
    await world.change("p")
    copies.thaw(2)
    waking = alone(copies, world, 2)

    until = time.monotonic() + 10
    while True:
        try:
            await waking.fetch("p")
            break
        except LockedError:
            assert time.monotonic() < until, "the copy did not fetch the new key from the others"
            await asyncio.sleep(0.1)

    copies.kill(0, 1)
    await waking.fetch("p")


async def test_of_two_key_changes_at_once_the_committed_one_serves_everywhere(
    copies: Copies,
) -> None:
    copies.start()
    world = copies.world()
    await world.person("p")
    read = world.rows["p"].version
    first = await alone(copies, world, 0).change("p", commit=False)
    second = await alone(copies, world, 1).change("p", commit=False)
    await world.fetch("p")

    assert world.commit("p", read, second)
    assert not world.commit("p", read, first)

    assert await served_by(copies, world, "p") == [True, True, True]
    lost = replace(world.rows["p"], version=type(read)(first["generation"], first["key_id"]))
    for index in range(3):
        loser = alone(copies, world, index)
        loser.rows = {"p": lost}
        with pytest.raises(OutdatedError):
            await loser.fetch("p")


async def test_a_copy_the_others_refuse_never_calls_itself_filled(
    copies: Copies, tmp_path: Path
) -> None:
    copies.start(0, 1)
    world = copies.world()
    await world.person("p")
    strangers = make_secrets(tmp_path / "other-secrets")

    copies.start(2, KEEPER_SECRETS=str(strangers))

    await asyncio.sleep(5)
    with pytest.raises(AssertionError, match="not filled"):
        copies.answer(2, "filled", within=0.5)
    await alone(copies, world, 0).fetch("p")
    await alone(copies, world, 1).fetch("p")
