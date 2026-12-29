"""What is stored or agreed outside the keeper stays what it was.

vectors/protocol.json was recorded once. A person's ways in, wrapped keys and tags lie in the
database for years, and the sync service is written from those vectors: a build that reads any
of them differently fails here. The values are never recomputed to make this pass.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest
from world import Row, World

from mail_verdict_keeper.gate import SharedSecretGate
from mail_verdict_keeper.keeper import Keeper
from mail_verdict_keeper.server import Application
from mail_verdict_keeper.store import Version

KEEPER = Path(__file__).resolve().parent.parent.parent
VECTORS = KEEPER / "vectors" / "protocol.json"
STORED = json.loads(VECTORS.read_text())["stored"]
GATE = json.loads(VECTORS.read_text())["shared_secret_gate"]


@pytest.fixture
async def restored(keeper: Keeper, world: World) -> World:
    """The app with the recorded person's row in its database, after a cold start."""
    version = Version(STORED["generation"], STORED["key_id"])
    world.rows[STORED["person"]] = Row(
        version, {"phone": STORED["opener"]}, STORED["wrapped"], STORED["tagged"]
    )
    return world


async def test_a_recorded_way_in_unlocks_and_the_recorded_keys_come_back(restored: World) -> None:
    person = STORED["person"]

    await restored.unlock(person, "phone", bytes.fromhex(STORED["device_secret"]))

    keys = await restored.fetch(person)
    assert [key.hex() for key in keys] == STORED["wrapped_keys"]


async def test_recorded_tags_are_still_the_person_keys(restored: World) -> None:
    person, row = STORED["person"], restored.rows[STORED["person"]]
    await restored.unlock(person, "phone", bytes.fromhex(STORED["device_secret"]))
    fields = {"openers": list(row.openers.values()), "wrapped": row.wrapped, "tagged": row.tagged}

    reply = await restored.client.request("/check", person, row.version, **fields)

    assert reply["openers"] == ["phone"]


async def test_a_recorded_request_is_accepted_and_answered_as_recorded(tmp_path: Path) -> None:
    for role in ("keeper", "app", "sync"):
        (tmp_path / role).write_text(GATE["secret"] if role == "sync" else role * 20)
    keeper = Keeper(SharedSecretGate(tmp_path, "keeper"), [], 1, 0, 5.0)
    transport = httpx.ASGITransport(app=Application(keeper), client=("127.0.0.1", 1))
    headers = {"x-keeper-role": "sync", "x-keeper-mac": GATE["request_mac"]}

    async with httpx.AsyncClient(transport=transport, base_url="http://keeper") as http:
        reply = await http.post(GATE["path"], content=GATE["request"], headers=headers)
        forged = await http.post(GATE["path"], content=GATE["request"] + " ", headers=headers)

    assert reply.status_code == 423, "proven as the sync service; this copy holds no key"
    assert forged.status_code == 401
    gate = SharedSecretGate(tmp_path, "sync")
    recorded = str(GATE["status"]).encode() + GATE["reply"].encode()
    gate.check_reply({"x-keeper-mac": GATE["reply_mac"]}, GATE["request"].encode(), recorded)


def test_node_opens_the_vectors_with_its_own_crypto_alone() -> None:
    script = KEEPER / "tests" / "node" / "open_vectors.mjs"

    done = subprocess.run(["node", str(script), str(VECTORS)], capture_output=True, text=True)

    assert done.returncode == 0, done.stderr
