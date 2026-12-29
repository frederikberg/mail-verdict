"""
Unlocking and letting devices in where three copies of the keeper run and one
of them restarts in between, as in every update.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator

import pytest
from mail_verdict_keeper.client import ask

from mail_verdict.seal.keeper import connect_keeper
from tests.helpers.devices import Browser, Phone
from tests.setup.auth import TestIssuer
from tests.setup.keeper import RunningKeeper
from tests.setup.postimap_schema import create_database
from tests.setup.server_process import ServerProcess

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(240)]

_DEVICES = "/api/unlock/devices"


@pytest.fixture(scope="module")
def server(
    postgres_url: str, keepers: RunningKeeper, auth_issuer: TestIssuer,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[ServerProcess]:
    """The server with three copies of the keeper."""
    database_url = asyncio.run(create_database(postgres_url, f"three_{uuid.uuid4().hex[:8]}"))
    process = ServerProcess(
        tmp_path_factory.mktemp("three"), database_url, keepers, auth_issuer,
    )
    process.start()
    yield process
    process.stop()


@pytest.fixture()
def somebody(auth_issuer: TestIssuer) -> str:
    """The sign-in of a person nobody has seen before."""
    return auth_issuer.mint(f"person-{uuid.uuid4()}")


async def _copies(keepers: RunningKeeper) -> dict[str, int]:
    """Which copy is which container, by the id each names itself with now."""
    found = {}
    client, _ = await connect_keeper(keepers.config, 0)
    try:
        for number, address in enumerate(keepers.addresses):
            host, _, port = address.rpartition(":")
            status, reply = await ask(client.http, client.gate, (host, int(port)), "/transport", {})
            assert status == 200, reply
            found[reply["copy"]] = number
    finally:
        await client.http.aclose()
    return found


def _restart(keepers: RunningKeeper, number: int) -> None:
    keepers.containers[number].get_wrapped_container().restart()
    keepers.wait_ready()


async def _approve(phone: Phone, asked: dict[str, str], copy: str) -> tuple[int, str]:
    reply = await phone.call(
        "POST", f"/api/unlock/approvals/{asked['id']}/approve",
        {"digits": asked["digits"], **await phone.proof(copy)},
    )
    return reply.status_code, reply.text


async def test_a_device_is_approved_while_another_copy_restarts(
    server: ServerProcess, keepers: RunningKeeper, somebody: str,
) -> None:
    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    for new in (Phone(server.url, somebody), Browser(server.url, somebody)):
        asked = (await new.set_up("/api/unlock/approvals")).json()
        copies = await _copies(keepers)
        _restart(keepers, next(n for copy, n in copies.items() if copy != asked["copy"]))
        assert await _approve(phone, asked, asked["copy"]) == (204, "")
        assert (await new.unlock()).status_code == 200
        assert (await new.call("GET", _DEVICES)).status_code == 200


async def test_the_copy_a_device_waits_at_restarts_and_the_device_asks_again(
    server: ServerProcess, keepers: RunningKeeper, somebody: str,
) -> None:
    phone, new = Phone(server.url, somebody), Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    asked = (await new.set_up("/api/unlock/approvals")).json()
    proof = await phone.proof(asked["copy"])
    _restart(keepers, (await _copies(keepers))[asked["copy"]])

    transport = f"/api/unlock/transport?copy={asked['copy']}"
    assert (await phone.call("GET", transport, signed_in=False)).status_code == 404
    late = await phone.call(
        "POST", f"/api/unlock/approvals/{asked['id']}/approve",
        {"digits": asked["digits"], **proof},
    )
    assert (late.status_code, late.json()) == (409, {"detail": "transport_changed"})
    state = await new.call("GET", f"/api/unlock/approvals/{asked['id']}")
    assert state.json() == {"state": "refused"}, "the waiting device learns to ask again"

    new.opener_id = uuid.uuid4()
    again = (await new.set_up("/api/unlock/approvals")).json()
    assert await _approve(phone, again, again["copy"]) == (204, "")
    assert (await new.unlock()).status_code == 200


async def test_an_update_of_all_copies_locks_nobody_and_a_power_cut_is_ended_by_one_device(
    server: ServerProcess, keepers: RunningKeeper, somebody: str,
) -> None:
    phone = Phone(server.url, somebody)
    mail_key = (await phone.set_up()).json()["mail_key"]
    lost = Phone(server.url, somebody)
    assert (await lost.set_up(_DEVICES, mail_key=mail_key)).status_code == 200

    keepers.restart_in_turn()
    server.restart()
    assert (await phone.call("GET", _DEVICES)).status_code == 200
    # A key change reaches every copy: none lets the removed device back in.
    assert (await phone.call("DELETE", f"{_DEVICES}/{lost.opener_id}")).status_code == 204
    _restart(keepers, 0)
    assert (await lost.unlock()).status_code == 403

    server.stop()
    keepers.forget()
    server.start()
    assert (await phone.call("GET", _DEVICES)).status_code == 423
    assert (await phone.unlock()).status_code == 200
    _restart(keepers, 1)
    assert (await phone.call("GET", _DEVICES)).status_code == 200
    assert (await phone.call("GET", "/api/unlock/state")).json()["wanted"] is False


@pytest.mark.parametrize("gone", ["kill", "pause"])
async def test_a_device_unlocks_whichever_copy_is_down_or_frozen(
    server: ServerProcess, keepers: RunningKeeper, somebody: str, gone: str,
) -> None:
    phone, browser = Phone(server.url, somebody), Browser(server.url, somebody)
    mail_key = (await phone.set_up()).json()["mail_key"]
    assert (await browser.set_up(_DEVICES, mail_key=mail_key)).status_code == 200
    for container in keepers.containers:
        copy = container.get_wrapped_container()
        getattr(copy, gone)()
        try:
            for _ in range(3):
                transport = await phone.call("GET", "/api/unlock/transport", signed_in=False)
                assert transport.status_code == 200, transport.text
            for device in (phone, browser):
                assert (await device.unlock()).status_code == 200
                assert (await device.call("GET", _DEVICES)).status_code == 200
        finally:
            copy.start() if gone == "kill" else copy.unpause()
            keepers.wait_ready()
