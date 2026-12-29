"""The image as it ships: its settings, its tripwire, and what a memory search finds in it.

Needs Docker. The image is built once per run from the keeper's folder.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from world import World, free_ports, make_secrets

from mail_verdict_keeper import sealing
from mail_verdict_keeper.sealing import unb64

IMAGE = "mail-verdict-keeper:test"
NAME = "mail-verdict-keeper-test"
PORT = free_ports(1)[0]
KEEPER = Path(__file__).resolve().parent.parent.parent


def docker(*arguments: str, stdin: str | None = None, check: bool = True) -> str:
    """One docker command; its output."""
    done = subprocess.run(
        ["docker", *arguments], input=stdin, capture_output=True, text=True, timeout=300
    )
    if check and done.returncode:
        raise AssertionError(f"docker {' '.join(arguments[:2])}: {done.stderr.strip()}")
    return done.stdout.strip()


@pytest.fixture(scope="session")
def image() -> str:
    """The keeper's image, built from this checkout."""
    docker("build", "-q", "-t", IMAGE, str(KEEPER))
    return IMAGE


@pytest.fixture
def container(image: str, tmp_path: Path) -> Iterator[World]:
    """One copy in a container, as the image starts it; the app that talks to it."""
    folder = make_secrets(tmp_path / "secrets")
    for file in folder.iterdir():
        file.chmod(0o644)
    docker("rm", "-f", NAME, check=False)
    options = ["-e", "KEEPER_GATE=secrets", "-e", "KEEPER_SECRETS=/run/keeper"]
    options += ["-e", "KEEPER_COPIES=1", "-e", "KEEPER_PEERS=", "-p", f"127.0.0.1:{PORT}:8090"]
    docker("create", "--name", NAME, *options, image)
    docker("cp", f"{folder}/.", f"{NAME}:/run/keeper")
    docker("start", NAME)
    until = time.monotonic() + 20
    while True:
        try:
            httpx.get(f"http://127.0.0.1:{PORT}/ready", timeout=0.5)
            break
        except httpx.HTTPError:
            assert time.monotonic() < until, docker("logs", NAME, check=False)
            time.sleep(0.05)
    yield World.with_secrets(folder, [f"127.0.0.1:{PORT}"])
    docker("rm", "-f", NAME, check=False)


def state() -> dict[str, object]:
    """What Docker knows about the container."""
    found: dict[str, object] = json.loads(docker("inspect", "-f", "{{json .State}}", NAME))
    return found


async def test_the_shipped_keeper_holds_keys_in_secret_memory_and_leaves_no_core(
    container: World,
) -> None:
    await container.person("p")

    assert "keys in memfd_secret, tripwire on" in docker("logs", NAME)
    limits = Path(f"/proc/{state()['Pid']}/limits").read_text()
    core = next(line for line in limits.splitlines() if line.startswith("Max core file size"))
    assert core.split()[4:6] == ["0", "0"]


async def test_a_process_started_in_the_container_ends_the_keeper_with_one_line(
    container: World,
) -> None:
    await container.person("p")
    time.sleep(3)
    await container.fetch("p")
    assert state()["Running"], "traffic and the keeper's own threads must not trip it"

    docker("exec", NAME, "true", check=False)

    until = time.monotonic() + 5
    while state()["Running"]:
        assert time.monotonic() < until, "the keeper went on after a process ran beside it"
        time.sleep(0.05)
    assert state()["ExitCode"] == 70
    assert "keeper exits and forgets every key: " in docker("logs", NAME)


async def test_a_search_of_the_keepers_memory_finds_no_key(
    container: World, tmp_path: Path
) -> None:
    secret = await container.person("p", accounts=2)
    first = container.rows["p"]
    await container.change("p")
    for _ in range(50):
        await container.unlock("p", "phone", secret)
        await container.fetch("p")
    account, _, data = await container.fetch("p")

    known = {
        "device secret": secret,
        "account key": account,
        "data key": data,
        **opened(container, "p", secret, first.openers["phone"], "before the change"),
        **opened(container, "p", secret, container.rows["p"].openers["phone"], "now"),
    }
    control = {"role secret, unprotected": (tmp_path / "secrets" / "app").read_bytes()}
    wanted = {name: value.hex() for name, value in {**known, **control}.items()}
    search = Path(__file__).with_name("memory_search.py")
    report = json.loads(
        docker(
            *("run", "--rm", "-i", "--pid=host", "--privileged", "--user", "0"),
            *("-v", f"{search}:/memory_search.py:ro", IMAGE),
            *("python", "/memory_search.py", str(state()["Pid"])),
            stdin=json.dumps(wanted),
        )
    )

    assert "raw" in report["found"].pop("role secret, unprotected"), "the search sees nothing"
    assert report["refused"] >= 1, "the secret region was readable"
    assert report["found"] == {}


def opened(world: World, person: str, secret: bytes, entry: dict[str, str], when: str) -> dict:
    """The person key behind a way in and the key pair that opens it, computed out here."""
    arena = world.arena
    with arena.scratch(len(secret)) as plain:
        plain.view[:] = secret
        with sealing.opener_pair(arena, plain, person).dropping() as pair:
            info = sealing.opener_info(person, entry["id"])
            with sealing.unseal(arena, unb64(entry["sealed"]), pair, info).dropping() as key:
                return {
                    f"person key {when}": bytes(key.view),
                    "way in, ML-KEM seed": bytes(pair.view[:64]),
                    "way in, X25519 key": bytes(pair.view[64:]),
                }
