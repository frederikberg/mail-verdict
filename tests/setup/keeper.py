"""
A running keeper for the tests: the image this repository ships, built from
`keeper/`, holding keys in the memory of a container that outlives the server
under test.
"""

from __future__ import annotations

import os
import secrets
import socket
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from testcontainers.core.container import DockerContainer
from testcontainers.core.image import DockerImage
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from mail_verdict.config.loader import KeeperConfig

_SOURCE = Path(__file__).parents[2] / "keeper"
_PORT = 8090
_SECRETS = "/run/keeper"


@dataclass(frozen=True)
class RunningKeeper:
    """Where it answers, and the secret the server proves itself with."""

    address: str
    secrets_dir: Path
    container: DockerContainer

    @property
    def config(self) -> KeeperConfig:
        """The `keeper` section of a server that uses it."""
        return KeeperConfig(
            addresses=[self.address], secrets_dir=str(self.secrets_dir), token_file="",
            recipient_ports=[], repeat_seconds=0.5,
        )

    def environment(self) -> dict[str, str]:
        """The same as environment variables, for a server process."""
        return {
            "MAIL_VERDICT_KEEPER_ADDRESSES": self.address,
            "MAIL_VERDICT_KEEPER_SECRETS_DIR": str(self.secrets_dir),
            "MAIL_VERDICT_KEEPER_REPEAT_SECONDS": "0.5",
        }


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


@pytest.fixture(scope="session")
def keeper(
    _container_runtime: None, tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[RunningKeeper]:
    """One copy of the keeper, holding nobody's key yet."""
    folder = tmp_path_factory.mktemp("keeper")
    for role in ("app", "sync", "keeper"):
        (folder / role).write_text(secrets.token_urlsafe(48))
        os.chmod(folder / role, 0o644)
    port = _free_port()
    with DockerImage(path=str(_SOURCE), tag="mail-verdict-keeper:suite", clean_up=False) as image:
        container = (
            DockerContainer(str(image))
            .with_bind_ports(_PORT, port)
            .with_volume_mapping(str(folder), _SECRETS, "ro")
            .with_env("KEEPER_GATE", "secrets")
            .with_env("KEEPER_SECRETS", _SECRETS)
            .with_env("KEEPER_COPIES", "1")
            .with_env("KEEPER_PEERS", "")
            .waiting_for(LogMessageWaitStrategy("tripwire on"))
        )
        with container:
            address = f"{container.get_container_host_ip()}:{port}"
            httpx.get(f"http://{address}/ready").raise_for_status()
            yield RunningKeeper(address, folder, container)
