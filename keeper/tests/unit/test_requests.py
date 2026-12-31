"""What one copy answers: unlock, key requests, key change, checks."""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from conftest import inside
from world import World

from mail_verdict_keeper import sealing
from mail_verdict_keeper.client import LockedError, OutdatedError, RejectedError
from mail_verdict_keeper.gate import SharedSecretGate
from mail_verdict_keeper.keeper import Keeper
from mail_verdict_keeper.sealing import b64, unb64
from mail_verdict_keeper.server import Application
from mail_verdict_keeper.store import Version


def cold_start(world: World, secrets_folder: Path) -> Keeper:
    """Replace the copy by a fresh one that holds nothing, as after a restart."""
    fresh = Keeper(SharedSecretGate(secrets_folder, "keeper"), [], 1, 0, 5.0)
    transport = httpx.ASGITransport(app=Application(fresh), client=("127.0.0.1", 1))
    world.client.http = httpx.AsyncClient(transport=transport)
    return fresh


async def rejected(awaitable: object) -> RejectedError:
    """The rejection a request ends in."""
    with pytest.raises(RejectedError) as caught:
        await awaitable  # type: ignore[misc]
    return caught.value


async def add_opener(world: World, person: str, new: str, approver: str, secret: bytes) -> bytes:
    """Add a way in, approved by an existing one; the new way in's secret."""
    row = world.rows[person]
    new_secret = os.urandom(32)
    proof = await world.sealed(person, new, new_secret)
    approval = await world.sealed(person, approver, secret)
    assert approval["copy"] == proof["copy"]
    reply = await world.client.request(
        "/openers/add",
        person,
        row.version,
        opener=new,
        approver={"entry": row.openers[approver], "secret": approval["secret"]},
        **proof,
    )
    world.rows[person] = replace(row, openers={**row.openers, new: reply["opener"]})
    return new_secret


@pytest.mark.parametrize("classic", [False, True])
async def test_after_a_cold_start_a_device_unlocks_and_the_same_keys_come_back(
    world: World, secrets_folder: Path, classic: bool
) -> None:
    secret = await world.person("p", accounts=3)
    cold_start(world, secrets_folder)
    with pytest.raises(LockedError):
        await world.fetch("p")

    await world.unlock("p", "phone", secret, classic=classic)

    assert len(await world.fetch("p")) == 4


async def test_a_wrong_secret_opens_nothing(world: World, secrets_folder: Path) -> None:
    await world.person("p")
    cold_start(world, secrets_folder)

    refusal = await rejected(world.unlock("p", "phone", os.urandom(32)))

    assert refusal.status == 422
    with pytest.raises(LockedError):
        await world.fetch("p")


async def test_another_persons_way_in_opens_nothing(world: World, secrets_folder: Path) -> None:
    secret = await world.person("p")
    await world.person("q")
    cold_start(world, secrets_folder)
    world.rows["q"] = replace(world.rows["q"], openers=world.rows["p"].openers)

    refusal = await rejected(world.unlock("q", "phone", secret))

    assert refusal.status == 422


async def test_a_removed_device_no_longer_unlocks_and_the_others_do(
    world: World, secrets_folder: Path
) -> None:
    phone = await world.person("p")
    laptop = await add_opener(world, "p", "laptop", "phone", phone)
    old = world.rows["p"]

    await world.change("p", remove=("phone",))

    assert "phone" not in world.rows["p"].openers
    cold_start(world, secrets_folder)
    world.rows["p"].openers["phone"] = old.openers["phone"]
    assert (await rejected(world.unlock("p", "phone", phone))).status == 422
    await world.unlock("p", "laptop", laptop)
    await world.fetch("p")


async def test_a_way_in_written_without_the_person_key_is_never_sealed_to(world: World) -> None:
    await world.person("p")
    with world.arena.scratch(32) as own:
        own.fill_random()
        with sealing.opener_pair(world.arena, own, "p").dropping() as pair:
            public = b64(sealing.public_half(pair))
    genuine = world.rows["p"].openers["phone"]
    world.rows["p"].openers["planted"] = {**genuine, "id": "planted", "public": public}

    refusal = await rejected(world.change("p"))

    assert (refusal.status, refusal.state) == (422, "way in 'planted' was changed")


async def test_a_new_way_in_needs_the_secret_of_one_that_exists(world: World) -> None:
    await world.person("p")
    before = dict(world.rows["p"].openers)

    refusal = await rejected(add_opener(world, "p", "laptop", "phone", os.urandom(32)))

    assert (refusal.status, refusal.state) == (422, "not the approving way in's secret")
    assert world.rows["p"].openers == before


async def test_the_sync_service_gets_account_keys_and_nothing_else(
    world: World, keeper: Keeper, secrets_folder: Path
) -> None:
    secret = await world.person("p", accounts=2)
    sync = inside(keeper, secrets_folder, "sync")
    row = world.rows["p"]
    accounts = [item for item in row.wrapped if item["kind"] == "account"]

    keys = await sync.client.keys("p", row.version, accounts)

    assert [bytes(key.view) for key in keys] == (await world.fetch("p"))[:2]
    assert (await rejected(sync.client.keys("p", row.version, row.wrapped))).status == 403
    sync.rows = world.rows
    assert (await rejected(sync.unlock("p", "phone", secret))).status == 403


async def test_a_key_change_keeps_every_wrapped_key_and_ends_the_old_version(world: World) -> None:
    await world.person("p", accounts=2)
    before, old = await world.fetch("p"), world.rows["p"].version

    await world.change("p")

    assert world.rows["p"].version.generation == old.generation + 1
    assert await world.fetch("p") == before
    late = inside(world_keeper(world), world_secrets(world))
    late.rows = {"p": replace(world.rows["p"], version=old)}
    with pytest.raises(OutdatedError):
        await late.fetch("p")


def world_keeper(world: World) -> Keeper:
    """The copy a world of this process talks to."""
    application = world.client.http._transport.app  # type: ignore[attr-defined]
    assert isinstance(application, Application)
    return application.keeper


def world_secrets(world: World) -> Path:
    """The folder of role secrets a world proves itself with."""
    gate = world.client.gate
    assert isinstance(gate, SharedSecretGate)
    return gate.folder


async def test_changing_all_locks_adds_fresh_keys_beside_the_old_ones(world: World) -> None:
    await world.person("p")
    row, before = world.rows["p"], await world.fetch("p")

    reply = await world.client.request(
        "/change",
        "p",
        row.version,
        openers=list(row.openers.values()),
        remove=[],
        wrapped=row.wrapped,
        new=[{"kind": "account", "id": "a0/2"}, {"kind": "data", "id": "d/2"}],
        tagged=[],
    )
    assert world.commit("p", row.version, reply)

    after = await world.fetch("p")
    assert after[:2] == before
    assert len(set(after)) == 4


async def test_an_entry_tagged_at_unlock_is_told_from_a_changed_or_planted_one(
    world: World,
) -> None:
    secret = await world.person("p")
    session = {"kind": "session", "id": "s1", "value": "phone:hash-of-session"}
    tagged = (await world.unlock("p", "phone", secret, tag=[session]))["tagged"]
    planted = {**tagged[0], "id": "s2"}
    altered = {**tagged[0], "value": "laptop:hash-of-session"}
    version = world.rows["p"].version

    reply = await world.client.request(
        "/tags/check", "p", version, tagged=[tagged[0], planted, altered]
    )

    assert reply["valid"] == [True, False, False]


async def test_tagged_entries_follow_a_key_change(world: World) -> None:
    secret = await world.person("p")
    session = {"kind": "session", "id": "s1", "value": "phone:hash-of-session"}
    old = (await world.unlock("p", "phone", secret, tag=[session]))["tagged"]
    world.rows["p"] = replace(world.rows["p"], tagged=old)

    await world.change("p")

    row = world.rows["p"]
    reply = await world.client.request("/tags/check", "p", row.version, tagged=row.tagged + old)
    assert reply["valid"] == [True, False]


async def test_a_row_damaged_in_the_database_is_noticed_while_keys_are_held(world: World) -> None:
    await world.person("p")
    row = world.rows["p"]
    fields = {"openers": list(row.openers.values()), "wrapped": row.wrapped, "tagged": []}
    assert (await world.client.request("/check", "p", row.version, **fields))["openers"] == [
        "phone"
    ]

    damaged = bytearray(unb64(row.wrapped[0]["key"]))
    damaged[20] ^= 1
    fields["wrapped"] = [{**row.wrapped[0], "key": b64(bytes(damaged))}]

    assert (
        await rejected(world.client.request("/check", "p", row.version, **fields))
    ).status == 422


async def test_a_drill_finds_a_way_in_that_would_not_open_and_seals_it_again(
    world: World, keeper: Keeper, secrets_folder: Path
) -> None:
    secret = await world.person("p")
    row = world.rows["p"]
    healthy = row.openers["phone"]
    proof = await world.sealed("p", "phone", secret)
    assert await world.client.request("/drill", "p", row.version, entry=healthy, **proof) == {
        "opens": True
    }
    # An entry the keeper itself made wrongly: properly tagged, sealed for another way in.
    key = keeper.store.get("p", row.version)
    assert key is not None
    wrong = sealing.make_opener(keeper.arena, "other", unb64(healthy["public"]), key, "p")
    value = f"{healthy['public']}.{wrong.sealed}"
    tag = sealing.tag(keeper.arena, key, "p", "opener", "phone", value)
    broken = {**healthy, "sealed": wrong.sealed, "tag": tag}

    reply = await world.client.request("/drill", "p", row.version, entry=broken, **proof)

    assert reply["opens"] is False
    world.rows["p"] = replace(row, openers={"phone": reply["opener"]})
    cold_start(world, secrets_folder)
    await world.unlock("p", "phone", secret)
    await world.fetch("p")


async def test_a_drill_with_another_secret_is_refused(world: World) -> None:
    await world.person("p")
    row = world.rows["p"]
    proof = await world.sealed("p", "phone", os.urandom(32))

    refusal = await rejected(
        world.client.request("/drill", "p", row.version, entry=row.openers["phone"], **proof)
    )

    assert (refusal.status, refusal.state) == (422, "not this way in's secret")


async def test_a_key_change_whose_sealing_does_not_open_again_changes_nothing(
    world: World, keeper: Keeper, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.person("p")
    genuine = sealing.seal

    def damaged(*arguments: object) -> bytes:
        """Seal, then spoil one byte, as a faulty build might."""
        sealed = bytearray(genuine(*arguments))  # type: ignore[arg-type]
        sealed[-1] ^= 1
        return bytes(sealed)

    monkeypatch.setattr(sealing, "seal", damaged)
    refusal = await rejected(world.change("p"))
    monkeypatch.setattr(sealing, "seal", genuine)

    assert refusal.status == 500
    assert len(keeper.store.all()) == 1
    await world.fetch("p")


async def test_a_build_that_derives_openers_differently_does_not_start(
    secrets_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    Keeper(SharedSecretGate(secrets_folder, "keeper"), [], 1, 0, 5.0)
    monkeypatch.setattr(
        sealing, "opener_pair", lambda arena, secret, person: sealing.random_pair(arena)
    )

    with pytest.raises(RuntimeError, match="stored ways in would not open"):
        Keeper(SharedSecretGate(secrets_folder, "keeper"), [], 1, 0, 5.0)


async def test_a_request_that_makes_no_sense_gets_a_plain_refusal(world: World) -> None:
    await world.person("p")

    assert (await rejected(world.client.call("/keys", {"person": "p"}))).status == 400
    version = Version(1, world.rows["p"].version.key_id)
    odd = {"kind": "account", "id": 'a"b', "key": world.rows["p"].wrapped[0]["key"]}
    assert (await rejected(world.client.keys("p", version, [odd]))).status == 400


async def test_a_copy_goes_on_filling_itself_after_a_round_that_broke(
    secrets_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = Keeper(SharedSecretGate(secrets_folder, "keeper"), [], 3, 0, 5.0)
    rounds = iter([RuntimeError("unexpected"), ["filled"]])

    async def pull() -> list[str]:
        """Break once, then find a filled copy."""
        answer = next(rounds)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(copy, "pull", pull)
    filling = asyncio.create_task(copy.keep_filled())
    try:
        async with asyncio.timeout(5):
            while not copy.filled and not filling.done():
                await asyncio.sleep(0.05)
        assert copy.filled
    finally:
        filling.cancel()
