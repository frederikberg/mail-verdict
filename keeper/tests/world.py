"""What surrounds a keeper in the tests: a stand-in database, devices, the app's client.

Not a test module. `World` plays the app: it keeps each person's row the way the real database
does, commits a key change only where the generation is still the one it read, and remembers
every key it was ever handed, to compare later answers with.
"""

from __future__ import annotations

import os
import random
import secrets
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx

from mail_verdict_keeper import sealing
from mail_verdict_keeper.client import KeeperClient, seal_secret
from mail_verdict_keeper.gate import ROLES, SharedSecretGate
from mail_verdict_keeper.memory import Arena
from mail_verdict_keeper.recipient import Recipient
from mail_verdict_keeper.sealing import b64, unb64
from mail_verdict_keeper.store import Version

Body = dict[str, Any]
SERVER = [sys.executable, "-m", "mail_verdict_keeper.server"]


def make_secrets(folder: Path) -> Path:
    """Throwaway role secrets, one file per role."""
    folder.mkdir(parents=True, exist_ok=True)
    for role in ROLES:
        (folder / role).write_text(secrets.token_hex(32))
    return folder


@dataclass(frozen=True)
class Row:
    """One person's row in the stand-in database."""

    version: Version
    openers: dict[str, Body]
    wrapped: list[Body] = field(default_factory=list)
    tagged: list[Body] = field(default_factory=list)


class World:
    """The app and its database."""

    def __init__(self, client: KeeperClient) -> None:
        """Empty database."""
        self.client, self.arena = client, client.arena
        self.rows: dict[str, Row] = {}
        self.truth: dict[tuple[str, str, str], bytes] = {}

    @classmethod
    def with_secrets(cls, folder: Path, names: list[str], role: str = "app") -> World:
        """A caller that proves its role with the shared secret."""
        arena = Arena(256)
        gate = SharedSecretGate(folder, role)
        return cls(KeeperClient(gate, names, arena, Recipient(arena)))

    async def sealed(self, person: str, opener: str, secret: bytes, classic: bool = False) -> Body:
        """A device's secret, sealed as that device would, to whichever copy answers first."""
        transport = await self.client.transport()
        if not classic:
            return seal_secret(self.arena, transport, person, opener, secret)
        with self.arena.scratch(len(secret)) as plain:
            plain.view[:] = secret
            info = sealing.secret_info(person, opener)
            sealed = sealing.seal_classic(plain, unb64(transport["x25519"]), info)
        return {"copy": transport["copy"], "secret": b64(sealed), "classic": True}

    async def person(self, person: str, opener: str = "phone", accounts: int = 1) -> bytes:
        """A new person with one way in and some account keys; the way in's secret."""
        secret = os.urandom(32)
        proof = await self.sealed(person, opener, secret)
        reply = await self.client.call(
            "/create", {"person": person, "generation": 1, "opener": opener, **proof}
        )
        version = Version(reply["generation"], reply["key_id"])
        self.rows[person] = Row(version, {opener: reply["opener"]})
        items = [{"kind": "account", "id": f"a{n}"} for n in range(accounts)]
        items.append({"kind": "data", "id": "d"})
        made = await self.client.request("/keys/new", person, version, items=items)
        self.rows[person] = replace(self.rows[person], wrapped=made["wrapped"])
        await self.fetch(person)
        return secret

    async def unlock(self, person: str, opener: str, secret: bytes, **more: Any) -> Body:
        """Unlock with one way in, as the row stands in the database."""
        row = self.rows[person]
        proof = await self.sealed(person, opener, secret, more.pop("classic", False))
        entry = row.openers[opener]
        return await self.client.request(
            "/unlock", person, row.version, entry=entry, **proof, **more
        )

    async def fetch(self, person: str, version: Version | None = None) -> list[bytes]:
        """Every wrapped key of the person; AssertionError when one is not what it was before."""
        row = self.rows[person]
        keys = await self.client.keys(person, version or row.version, row.wrapped)
        values = [bytes(key.view) for key in keys]
        for key in keys:
            key.drop()
        for item, value in zip(row.wrapped, values, strict=True):
            known = self.truth.setdefault((person, item["kind"], item["id"]), value)
            assert known == value, f"wrong key for {person} {item['kind']} {item['id']}"
        return values

    async def change(self, person: str, remove: tuple[str, ...] = (), commit: bool = True) -> Body:
        """Change the person key; commit the answer where the generation is still the one read."""
        row = self.rows[person]
        reply = await self.client.request(
            "/change",
            person,
            row.version,
            openers=list(row.openers.values()),
            remove=list(remove),
            wrapped=row.wrapped,
            new=[],
            tagged=row.tagged,
        )
        if commit:
            self.commit(person, row.version, reply)
        return reply

    def commit(self, person: str, read: Version, reply: Body) -> bool:
        """The database's conditional update: only where the generation is still the one read."""
        if self.rows[person].version != read:
            return False
        self.rows[person] = Row(
            Version(reply["generation"], reply["key_id"]),
            {opener["id"]: opener for opener in reply["openers"]},
            reply["wrapped"],
            reply["tagged"],
        )
        return True


def free_ports(count: int) -> list[int]:
    """Ports nobody listens on, below the range the system hands to outgoing connections: a copy
    that is restarted finds its own still free."""
    found: list[int] = []
    while len(found) < count:
        port = random.randrange(20_000, 32_000)
        with socket.socket() as probe:
            try:
                probe.bind(("0.0.0.0", port))
            except OSError:
                continue
        if port not in found:
            found.append(port)
    return found


class Copies:
    """Keeper processes on this machine, each its own interpreter."""

    def __init__(self, folder: Path, count: int = 1, command: list[str] = SERVER) -> None:
        """Nothing runs yet."""
        self.secrets = make_secrets(folder / "secrets")
        self.ports, self._command = free_ports(count), command
        self.names = [f"127.0.0.1:{port}" for port in self.ports]
        self._running: dict[int, subprocess.Popen[bytes]] = {}

    def start(self, *indexes: int, wait: bool = True, **environment: str | None) -> None:
        """Start the given copies (all without arguments) and wait until they listen.

        `environment` replaces variables; None takes one away.
        """
        for index in indexes or range(len(self.ports)):
            env = {
                **os.environ,
                "KEEPER_PORT": str(self.ports[index]),
                "KEEPER_COPIES": str(len(self.ports)),
                "KEEPER_PEERS": ",".join(self.names) if len(self.ports) > 1 else "",
                "KEEPER_PULL_SECONDS": "1",
                "KEEPER_TRIPWIRE": "off",
                "KEEPER_GATE": "secrets",
                "KEEPER_SECRETS": str(self.secrets),
                "PYTHON_DISABLE_REMOTE_DEBUG": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                **environment,
            }
            given = {name: value for name, value in env.items() if value is not None}
            self._running[index] = subprocess.Popen(self._command, env=given)
        for index in (indexes or range(len(self.ports))) if wait else ():
            self.answer(index, "listening")

    def answer(self, index: int, what: str, within: float = 10.0) -> None:
        """Wait until a copy is "listening" or "filled"."""
        until = time.monotonic() + within
        while True:
            try:
                status = httpx.get(f"http://{self.names[index]}/ready", timeout=0.5).status_code
                if what == "listening" or status == 200:
                    return
            except httpx.HTTPError:
                pass
            if self._running[index].poll() is not None:
                raise AssertionError(f"copy {index} exited with {self._running[index].returncode}")
            if time.monotonic() > until:
                raise AssertionError(f"copy {index} is not {what} after {within} s")
            time.sleep(0.02)

    def pid(self, index: int) -> int:
        """The process id of a running copy."""
        return self._running[index].pid

    def kill(self, *indexes: int) -> None:
        """A crash: no clean-up, nothing said to anybody."""
        for index in indexes:
            process = self._running.pop(index)
            process.kill()
            process.wait()

    def freeze(self, index: int) -> None:
        """Stop a copy where it stands."""
        os.kill(self.pid(index), signal.SIGSTOP)

    def thaw(self, index: int) -> None:
        """Let a frozen copy go on."""
        os.kill(self.pid(index), signal.SIGCONT)

    def stop(self) -> None:
        """End every copy."""
        self.kill(*list(self._running))

    def world(self, role: str = "app", only: int | None = None) -> World:
        """A caller of all copies, or of one."""
        names = self.names if only is None else [self.names[only]]
        return World.with_secrets(self.secrets, names, role)
