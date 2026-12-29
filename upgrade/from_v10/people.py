"""
Keys for everybody, made with the server's own code (auth/ways_in.py).

The owner of the instance gets a Mail Key and, if an access key of theirs is
named, an agent key for it. Both are written to the keys file and nowhere
else. Everybody else is placed in custody: the server holds a way in for them
until they have two of their own (docs/unlock.md → Custody).

The keys are made by a key service this tool starts for itself and ends with:
what it held is in the new database, sealed to each way in. The installation's
own key service takes no part and learns nothing; after the upgrade everybody
is locked until a way in is used, as after a restart of everything.

The keys file is also what lets an interrupted run go on: the Mail Key in it
unlocks the owner again. Without the file a run that already made keys cannot
continue, and starts over on an empty database.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import json
import os
import secrets
import shutil
import signal
import socket
import sys
import tempfile
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import IO

import asyncpg  # type: ignore[import-untyped]
import httpx
from mail_verdict_keeper.client import RejectedError
from sqlalchemy import select

from mail_verdict.auth.ways_in import AlreadySetUp, Refused, WaysIn, parse_agent_key
from mail_verdict.config.loader import DatabaseConfig, KeeperConfig
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import DeviceSession, KeyHolder
from mail_verdict.postimap.listener import parse_dsn_from_sqlalchemy_url
from mail_verdict.seal.codec import SealKey
from mail_verdict.seal.keeper import KeyService, connect_keeper
from mail_verdict.seal.keys import KeyRing, KeySet, Unlocked, Vault, set_unlocked
from upgrade.from_v10.settings import New

_READY_SECONDS = 30.0
_PR_SET_PDEATHSIG = 1


class KeysDoNotOpen(Exception):
    """The keys file and the new database do not belong together."""


class KeysFile:
    """Where the owner's Mail Key and agent key go: a file the caller opened,
    readable and writable, which nobody else can read."""

    def __init__(self, handle: IO[str]) -> None:
        self._handle = handle

    @classmethod
    def at(cls, path: Path | None, descriptor: int | None) -> KeysFile:
        """
        Open it by path (created for the owner alone if it is not there) or
        take over a descriptor.

        Raises:
            ValueError: Neither or both were given
        """
        if (path is None) == (descriptor is None):
            raise ValueError("name the keys file by path or by descriptor, one of the two")
        if descriptor is None:
            assert path is not None
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        return cls(os.fdopen(descriptor, "r+", encoding="utf-8"))

    def read(self) -> dict[str, dict[str, str]]:
        """The keys by person; empty for a new file."""
        self._handle.seek(0)
        text = self._handle.read()
        if not text.strip():
            return {}
        people: dict[str, dict[str, str]] = json.loads(text)["people"]
        return people

    def write(self, people: dict[str, dict[str, str]]) -> None:
        """Replace the content, and have it on disk before returning."""
        self._handle.seek(0)
        self._handle.truncate()
        json.dump({"people": people}, self._handle, indent=1)
        self._handle.write("\n")
        self._handle.flush()
        with contextlib.suppress(OSError):  # a pipe or socket has nothing to sync
            os.fsync(self._handle.fileno())


@asynccontextmanager
async def _own_key_service() -> AsyncIterator[KeeperConfig]:
    """A key service for the length of the run, reached by this process alone:
    its callers prove themselves with secrets made here and deleted after."""
    folder = Path(tempfile.mkdtemp(prefix="upgrade-keys-"))
    try:
        for role in ("app", "sync", "keeper"):
            path = folder / role
            path.touch(mode=0o600)
            path.write_text(secrets.token_urlsafe(48))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "mail_verdict_keeper.server",
            env={
                **os.environ, "PYTHON_DISABLE_REMOTE_DEBUG": "1", "KEEPER_GATE": "secrets",
                "KEEPER_SECRETS": str(folder), "KEEPER_COPIES": "1", "KEEPER_PEERS": "",
                "KEEPER_PORT": str(port), "KEEPER_PULL_SECONDS": "5",
                # This process is its parent and stays beside it.
                "KEEPER_TRIPWIRE": "off",
            },
            stdout=sys.stderr, stderr=sys.stderr, preexec_fn=_ends_with_its_parent,
        )
        try:
            await _wait_ready(port, process)
            yield KeeperConfig(
                addresses=[f"127.0.0.1:{port}"], secrets_dir=str(folder), token_file="",
                recipient_ports=[], repeat_seconds=5.0,
            )
        finally:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            await process.wait()
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _ends_with_its_parent() -> None:
    """Have the kernel end the key service when this run ends, however it
    ends: it holds everybody's keys in memory."""
    ctypes.CDLL(None, use_errno=True).prctl(_PR_SET_PDEATHSIG, signal.SIGKILL)


async def _wait_ready(port: int, process: asyncio.subprocess.Process) -> None:
    loop = asyncio.get_running_loop()
    until = loop.time() + _READY_SECONDS
    async with httpx.AsyncClient() as http:
        while loop.time() < until:
            if process.returncode is not None:
                raise RuntimeError(f"the key service ended at once, status {process.returncode}")
            with contextlib.suppress(httpx.HTTPError):
                if (await http.get(f"http://127.0.0.1:{port}/ready")).status_code == 200:
                    return
            await asyncio.sleep(0.1)
    raise RuntimeError("the key service did not become ready")


class People:
    """Everybody's keys in the new database, and the unlocked ones in hand."""

    def __init__(
        self, db: DatabaseConnection, keys: KeyService, ways: WaysIn, held: Unlocked,
        others_at_start: int,
    ) -> None:
        self.db, self.keys, self.ways, self._held = db, keys, ways, held
        # Sessions that were open on the new database before this run's own:
        # services that were not stopped.
        self.others_at_start = others_at_start

    @classmethod
    @asynccontextmanager
    async def open(cls, new: New) -> AsyncIterator[People]:
        """Connect to the new database and start the run's key service."""
        first = await asyncpg.connect(new.dsn)
        try:
            others: int = await first.fetchval(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND pid <> pg_backend_pid() AND backend_type = 'client backend'"
            )
        finally:
            await first.close()
        db = DatabaseConnection(
            DatabaseConfig(url=new.url, pool_size=4, max_overflow=0, reserved_for_requests=0)
        )
        await db.init()
        try:
            async with _own_key_service() as keeper:
                held = Unlocked()
                set_unlocked(held)
                client, listener = await connect_keeper(keeper, 0)
                keys = KeyService(
                    db, client, held, dsn=parse_dsn_from_sqlalchemy_url(new.url),
                    interval_seconds=keeper.repeat_seconds, listener=listener,
                )
                try:
                    yield cls(db, keys, WaysIn(db, keys, new.instance_key, None), held, others)
                finally:
                    await keys.stop()
        finally:
            await db.close()

    async def with_keys(self) -> set[uuid.UUID]:
        """Everybody who has keys in the new database."""
        async with self.db.session() as session:
            return set(await session.scalars(select(KeyHolder.id)))

    async def make_owner(
        self, file: KeysFile, user_id: uuid.UUID, subject: str | None,
        write_identity: Callable[[], Awaitable[None]],
    ) -> None:
        """
        Give the owner a Mail Key, and an agent key for the access key
        `subject` names, unless the file holds them already.

        Args:
            file: Where the keys go
            user_id: The owner
            subject: An access key of the owner's with full access, or None
            write_identity: Writes that access key's row anew, sealed with the
                keys made a moment before

        Raises:
            KeysDoNotOpen: The owner has keys the file does not hold
        """
        people = file.read()
        entry = people.get(str(user_id))
        rows = await self.ways.rows(user_id)
        if entry is None:
            if rows is not None and not rows.is_unfinished:
                raise KeysDoNotOpen(
                    "the owner has keys in the new database that the keys file does not "
                    "hold: use the file of the run that made them, or start with an empty "
                    "database"
                )
            # A browser's way in, because the server makes the secret of one
            # itself; it lets the agent key in and is removed below.
            issued = await self.ways.set_up(user_id, "browser", None, uuid.uuid4(), None)
            assert issued.mail_key is not None and issued.secret is not None
            entry = {"mail_key": issued.mail_key}
            if subject is not None:
                await write_identity()
                _, agent_key = await self.ways.new_agent_key(
                    user_id, subject, issued.opener_id, issued.secret,
                )
                entry |= {"agent_key": agent_key, "agent_subject": subject}
            file.write({**people, str(user_id): entry})
        elif rows is None:
            raise KeysDoNotOpen(
                "the keys file holds keys of an owner the new database knows nothing of"
            )
        await self._show(user_id, entry)
        rows = await self.ways.rows(user_id)
        assert rows is not None
        if devices := {way.id for way in rows.openers if way.kind == "browser"}:
            await self.ways.remove_devices(user_id, devices)

    async def place_in_custody(self, user_id: uuid.UUID) -> None:
        """Give somebody keys the server holds a way in to.

        Raises:
            KeysDoNotOpen: They have keys of their own already
        """
        try:
            await self.ways.place_in_custody(user_id)
        except AlreadySetUp:
            rows = await self.ways.rows(user_id)
            if rows is None or rows.way("custody") is None:
                raise KeysDoNotOpen(
                    f"person {user_id} has keys of their own in the new database already"
                ) from None

    async def unlock(self, file: KeysFile, owner_id: uuid.UUID) -> None:
        """
        Unlock everybody: the owner with the keys file, the others with what
        the server holds for them.

        Raises:
            KeysDoNotOpen: Somebody stays locked
        """
        entry = file.read().get(str(owner_id))
        if entry is None:
            raise KeysDoNotOpen("the keys file holds no keys of the owner: run `keys` first")
        try:
            way_id, secret = await self.ways.by_mail_key(owner_id, entry["mail_key"])
            # Asked of the key service alone: an unlock that leaves no trace,
            # so that a run which finds nothing to do writes nothing.
            await self.keys.unlock(owner_id, way_id, secret)
        except (Refused, RejectedError):
            raise KeysDoNotOpen(
                "the Mail Key in the keys file does not open the owner's mailbox in the new "
                "database"
            ) from None
        await self.ways.keep_custody_open()
        await self.keys.refresh()
        locked = [p for p in await self.with_keys() if self._held.vault_of(p) is None]
        if locked:
            raise KeysDoNotOpen(f"{len(locked)} people stay locked: {sorted(map(str, locked))}")

    async def _show(self, user_id: uuid.UUID, entry: dict[str, str]) -> None:
        """Use each of the owner's keys once: it opens, and counts as used, so
        that no first set-up can take its place (docs/unlock.md → `unfinished`)."""
        try:
            way_id, secret = await self.ways.by_mail_key(user_id, entry["mail_key"])
            await self.ways.unlock(way_id, secret)
            if "agent_key" in entry:
                parsed = parse_agent_key(entry["agent_key"])
                assert parsed is not None
                async with self.db.session() as session:
                    way_id = await session.scalar(
                        select(DeviceSession.opener_id).where(DeviceSession.id == parsed[0])
                    )
                if way_id is None:
                    raise Refused
                await self.ways.unlock(way_id, parsed[1])
        except Refused:
            raise KeysDoNotOpen(
                "the keys in the keys file do not open the owner's mailbox in the new database"
            ) from None

    def _vault(self, user_id: uuid.UUID) -> Vault:
        vault = self._held.vault_of(user_id)
        if vault is None:
            raise KeysDoNotOpen(f"person {user_id} is locked")
        return vault

    def ring(self, user_id: uuid.UUID) -> KeyRing:
        """A person's keys with every account of theirs in reach."""
        vault = self._vault(user_id)
        return KeyRing(vault, frozenset(vault.accounts))

    def everything(self) -> KeyRing:
        """A ring that opens whatever anybody's keys open, for reading both
        databases side by side. Nothing is ever written with it."""
        vaults = [self._vault(person) for person in self._held.people()]
        own = [vault.person for vault in vaults if vault.person is not None]
        accounts = {a: keys for vault in vaults for a, keys in vault.accounts.items()}
        everybody = KeySet(own[0].current, tuple(
            key for keys in own for key in (keys.current, *keys.older)
        )[1:])
        return KeyRing(Vault(everybody, accounts), frozenset(accounts))

    def account_key(self, user_id: uuid.UUID, account_id: uuid.UUID) -> SealKey:
        """The key of one mail or DAV account."""
        return self._vault(user_id).accounts[account_id].current

    def has_account(self, user_id: uuid.UUID, account_id: uuid.UUID) -> bool:
        """Whether an account's keys exist."""
        return account_id in self._vault(user_id).accounts
