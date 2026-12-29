"""
A running keeper for the tests: the image this repository ships, built from
`keeper/`, holding keys in the memory of containers that outlive the server
under test.

`keeper` is one copy: a restart of it forgets everybody. `keepers` is three, as
an install that stays up through an update runs them.
"""

from __future__ import annotations

import os
import secrets
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network

from mail_verdict.config.loader import KeeperConfig
from tests.setup.built_images import keeper_image
from tests.setup.runtime import free_port, last_words, owner_labels

KEEPER_ALIAS = "keeper"
KEEPER_PORT = 8090
KEEPER_SECRETS = "/run/keeper"
_READY_WITHIN_S = 30


@dataclass(frozen=True)
class RunningKeeper:
    """Where its copies answer, and the secrets callers prove themselves with."""

    addresses: list[str]
    secrets_dir: Path
    containers: list[DockerContainer]

    @property
    def container(self) -> DockerContainer:
        """The only copy, or the first."""
        return self.containers[0]

    @property
    def config(self) -> KeeperConfig:
        """The `keeper` section of a server that uses it."""
        return KeeperConfig(
            addresses=self.addresses, secrets_dir=str(self.secrets_dir), token_file="",
            recipient_ports=[], repeat_seconds=0.5,
        )

    def environment(self) -> dict[str, str]:
        """The same as environment variables, for a server process."""
        return {
            "MAIL_VERDICT_KEEPER_ADDRESSES": ",".join(self.addresses),
            "MAIL_VERDICT_KEEPER_SECRETS_DIR": str(self.secrets_dir),
            "MAIL_VERDICT_KEEPER_REPEAT_SECONDS": "0.5",
        }

    def wait_ready(self) -> None:
        """Until every copy has what the others hold."""
        for address, container in zip(self.addresses, self.containers, strict=True):
            _wait_ready(address, container)

    def restart_in_turn(self) -> None:
        """An update: each copy hands over before the next one goes, so
        nobody is locked. Only with several copies."""
        assert len(self.containers) > 1, "a single copy forgets everybody when it restarts"
        for address, container in zip(self.addresses, self.containers, strict=True):
            container.get_wrapped_container().restart()
            _wait_ready(address, container)

    def forget(self) -> None:
        """All copies gone at once: nobody's key is left."""
        for container in self.containers:
            container.get_wrapped_container().kill()
        for container in self.containers:
            container.get_wrapped_container().start()
        self.wait_ready()


def _wait_ready(address: str, container: DockerContainer) -> None:
    until = time.monotonic() + _READY_WITHIN_S
    said = "nothing"
    while time.monotonic() < until:
        try:
            answer = httpx.get(f"http://{address}/ready", timeout=2)
            if answer.status_code == 200:
                return
            said = f"{answer.status_code} {answer.text}"
        except httpx.HTTPError as error:
            said = repr(error)
        time.sleep(0.1)
    raise TimeoutError(
        f"the keeper at {address} is not ready after {_READY_WITHIN_S} s, it answers {said}\n"
        f"{last_words(container)}"
    )


@contextmanager
def run_keeper(
    folder: Path, *, copies: int, network: Network | None = None,
) -> Iterator[RunningKeeper]:
    """Start `copies` copies, holding nobody's key yet, reached as `keeper` on
    `network`. `folder` gets the three secrets."""
    folder.chmod(0o755)
    for role in ("app", "sync", "keeper"):
        (folder / role).write_text(secrets.token_urlsafe(48))
        os.chmod(folder / role, 0o644)
    image, addresses, containers = keeper_image(), [], []
    with ExitStack() as stack:
        for _ in range(copies):
            # A port of its own choosing would be another one after a restart.
            port = free_port()
            container = (
                DockerContainer(image)
                .with_bind_ports(KEEPER_PORT, port)
                .with_volume_mapping(str(folder), KEEPER_SECRETS, "ro")
                .with_env("KEEPER_GATE", "secrets")
                .with_env("KEEPER_SECRETS", KEEPER_SECRETS)
                .with_env("KEEPER_COPIES", str(copies))
                .with_env("KEEPER_PULL_SECONDS", "1")
                .with_env("KEEPER_PEERS", f"{KEEPER_ALIAS}:{KEEPER_PORT}" if copies > 1 else "")
                .with_kwargs(labels=owner_labels())
            )
            if network is not None:
                container.with_network(network).with_network_aliases(KEEPER_ALIAS)
            containers.append(stack.enter_context(container))
            addresses.append(f"{container.get_container_host_ip()}:{port}")
        keeper = RunningKeeper(addresses, folder, containers)
        keeper.wait_ready()
        yield keeper


@pytest.fixture(scope="session")
def _one_keeper(
    _container_runtime: None, tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[RunningKeeper]:
    with run_keeper(tmp_path_factory.mktemp("keeper"), copies=1) as running:
        yield running


@pytest.fixture(scope="module")
def keeper(_one_keeper: RunningKeeper) -> Iterator[RunningKeeper]:
    """One copy of the keeper, holding nobody's key yet: the next module's
    people have the same ids and start at an older version."""
    yield _one_keeper
    _one_keeper.forget()


@pytest.fixture(scope="session")
def keepers(
    test_network: Network, tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[RunningKeeper]:
    """Three copies that hand over to each other, the ones PostIMAP asks."""
    with run_keeper(tmp_path_factory.mktemp("keepers"), copies=3, network=test_network) as running:
        yield running
