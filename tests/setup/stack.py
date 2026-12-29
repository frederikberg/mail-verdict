"""
Everything together: the shipped server, PostIMAP and the keeper with their
database, mail server and calendar server, and people who are unlocked. The
e2e tests (`stack` in tests/e2e/conftest.py) and scripts/devstack.py run on it.

    ada = stack.person("ada")            # signed in, with keys, unlocked
    ada.add_mailbox("ada@test.local")    # mirrored once this returns
    ada.client.get("/api/unified/...")   # requests as her

A wait that ends in vain, and a failed test, say what each service reports
(`Stack.report`).
"""

from __future__ import annotations

import asyncio
import signal
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network

from mail_verdict.config.loader import DatabaseConfig
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.seal.keeper import KeyService
from mail_verdict.seal.keys import KeyRing, Unlocked, Vault, unsealed
from tests.helpers.enrolment import WayIn, enrol, key_service
from tests.setup.auth import OWNER_SUBJECT, TestIssuer, bearer
from tests.setup.containers import (
    DOVECOT_ALIAS,
    DOVECOT_IMAP_PORT,
    DOVECOT_LMTP_PORT,
    DOVECOT_PASSWORD,
    MAILPIT_ALIAS,
    MAILPIT_HTTP_PORT,
    MAILPIT_SMTP_PORT,
    RADICALE_ALIAS,
    RADICALE_PORT,
    build_dovecot_container,
    build_mailpit_container,
    build_postgres_container,
    build_postimap_container,
    build_radicale_container,
    postgres_url_for,
    wait_dovecot_ready,
    wait_mailpit_ready,
    wait_postimap_ready,
    wait_radicale_ready,
)
from tests.setup.keeper import RunningKeeper, run_keeper
from tests.setup.mail_delivery import deliver_message
from tests.setup.migrations import run_migrations
from tests.setup.runtime import last_words
from tests.setup.server_process import ServerProcess
from tests.setup.waiting import wait_for

_A_DAY_S = 24 * 3600
# Heads `Stack.report`.
SAYS = "What the services say:"


@dataclass
class Person:
    """Somebody who uses the server. `client` sends requests as them."""

    subject: str
    user_id: uuid.UUID
    token: str
    client: httpx.Client
    way_in: WayIn
    _stack: Stack = field(repr=False)

    def unlock(self) -> None:
        """What a device does after everything was locked."""
        self._stack.with_keys(
            lambda keys, _: keys.unlock(self.user_id, self.way_in.opener_id, self.way_in.secret)
        )
        self.wait_unlocked()

    def wait_unlocked(self) -> None:
        """Until the server answers with their content."""
        self._stack.wait_for(
            lambda: self.client.get("/api/accounts").status_code == 200,
            description=f"{self.subject} unlocked at the server",
        )

    @contextmanager
    def unsealed(self) -> Iterator[None]:
        """Read and write their content in the database from the test: the
        keys of every account they have now are bound inside."""
        async def held(_: KeyService, everybody: Unlocked) -> Vault:
            vault = everybody.vault_of(self.user_id)
            assert vault is not None and vault.person is not None, f"{self.subject} is locked"
            return Vault(vault.person, dict(vault.accounts), vault.search_file_key)

        vault = self._stack.with_keys(held)
        with unsealed(KeyRing(vault, frozenset(vault.accounts))):
            yield

    def add_mailbox(self, address: str, **fields: Any) -> dict[str, Any]:
        """A mail account on the test mail server, sending through Mailpit,
        once it is mirrored. `fields` go into the request."""
        made = self.client.post("/api/accounts", json={
            "name": address,
            "imap_host": DOVECOT_ALIAS, "imap_port": DOVECOT_IMAP_PORT,
            "imap_user": address, "imap_password": DOVECOT_PASSWORD,
            "smtp_host": MAILPIT_ALIAS, "smtp_port": MAILPIT_SMTP_PORT,
            "smtp_user": address, "smtp_password": "unused",
            **fields,
        })
        assert made.status_code == 201, f"{made.status_code} {made.text}"
        return self._stack.wait_active(self, f"/api/accounts/{made.json()['id']}")

    def add_calendars(self, username: str) -> dict[str, Any]:
        """A calendar and contacts account on the test server, once it is
        mirrored."""
        made = self.client.post("/api/dav-accounts", json={
            "name": username, "discovery_url": f"http://{RADICALE_ALIAS}:{RADICALE_PORT}/",
            "username": username, "password": "unused",
        })
        assert made.status_code == 201, f"{made.status_code} {made.text}"
        return self._stack.wait_active(self, f"/api/dav-accounts/{made.json()['id']}")


@dataclass
class Stack:
    """The running services, and the people made so far."""

    postgres: PostgresContainer
    dovecot: DockerContainer
    mailpit: DockerContainer
    radicale: DockerContainer
    keepers: RunningKeeper
    postimap: DockerContainer
    server: ServerProcess
    issuer: TestIssuer
    _people: dict[str, Person] = field(default_factory=dict)

    @property
    def database_url(self) -> str:
        """The database both services use, seen from here."""
        return postgres_url_for(self.postgres)

    @property
    def owner(self) -> Person:
        """The person the server belongs to, an admin."""
        return self.person(OWNER_SUBJECT)

    def person(
        self, subject: str, *, email: str | None = None, name: str | None = None,
    ) -> Person:
        """Somebody signed in with keys of their own, unlocked; the same
        person every time a subject is asked for."""
        if (known := self._people.get(subject)) is not None:
            return known
        token = self.issuer.mint(subject, email=email, name=name, expires_in=_A_DAY_S)
        client = httpx.Client(
            base_url=self.server.url, headers=bearer(token), timeout=30,
            # The server closes a connection that was idle for five seconds, now
            # and then in the moment a test uses it again.
            limits=httpx.Limits(max_keepalive_connections=0),
        )
        me = client.get("/api/me")
        assert me.status_code == 200, f"{me.status_code} {me.text}"
        user_id = uuid.UUID(me.json()["user_id"])
        way_in = self.with_keys(lambda keys, _: enrol(keys, user_id))
        person = Person(subject, user_id, token, client, way_in, self)
        self._people[subject] = person
        person.wait_unlocked()
        return person

    def deliver(self, message: bytes, recipient: str, sender: str = "sender@example.com") -> None:
        """Mail from outside arrives at the mail server."""
        deliver_message(
            message, self.dovecot.get_container_host_ip(),
            int(self.dovecot.get_exposed_port(DOVECOT_LMTP_PORT)),
            sender=sender, recipient=recipient,
        )

    @property
    def mailpit_url(self) -> str:
        """Where sent mail can be read."""
        port = self.mailpit.get_exposed_port(MAILPIT_HTTP_PORT)
        return f"http://{self.mailpit.get_container_host_ip()}:{port}"

    def restart_everything(self) -> None:
        """An update of all three services, one after the other: nobody has
        to unlock again."""
        self.keepers.restart_in_turn()
        self.postimap.get_wrapped_container().restart()
        wait_postimap_ready(self.postimap)
        self.server.restart()

    def lock_everybody(self) -> None:
        """A power cut: no memory holds a key until a device unlocks."""
        self.server.stop(signal.SIGKILL)
        self.postimap.get_wrapped_container().kill()
        self.keepers.forget()
        self.postimap.get_wrapped_container().start()
        wait_postimap_ready(self.postimap)
        self.server.start()

    def wait_for[T](
        self, check: Callable[[], T | None], *, description: str, timeout_s: float = 30,
    ) -> T:
        """`waiting.wait_for`, with every service's report when it is in vain."""
        try:
            return wait_for(check, timeout_s=timeout_s, interval_s=0.2, description=description)
        except TimeoutError as error:
            raise TimeoutError(f"{error}\n\n{self.report()}") from None

    def wait_active(self, person: Person, path: str) -> dict[str, Any]:
        """Until PostIMAP reports the mail or DAV account at `path` in step."""
        seen: dict[str, Any] = {}

        def active() -> bool:
            answer = person.client.get(path)
            assert answer.status_code == 200, f"{path}: {answer.status_code} {answer.text}"
            seen.clear()
            seen.update(answer.json())
            assert seen["state"] != "disabled", f"PostIMAP gave {path} up: {seen['state_error']}"
            return bool(seen["state"] == "active")

        try:
            wait_for(active, timeout_s=60, interval_s=0.2, description=f"{path} active")
        except TimeoutError:
            raise TimeoutError(
                f"{path} is {seen.get('state')!r}, PostIMAP says {seen.get('state_error')!r}"
                f"\n\n{self.report()}"
            ) from None
        return seen

    def report(self) -> str:
        """What each service says about itself, the refusing one included."""
        server = self.server
        parts = [SAYS, f"server: {'runs' if server.runs else 'has ended'}, log in {server.log}\n"
                 f"{server.last_words()}"]
        parts += [f"PostIMAP: {last_words(self.postimap)}"]
        parts += [
            f"keeper {address}: {last_words(container)}" for address, container
            in zip(self.keepers.addresses, self.keepers.containers, strict=True)
        ]
        return "\n\n".join(parts)

    def with_keys[T](self, use: Callable[[KeyService, Unlocked], Awaitable[T]]) -> T:
        """Run `use` with a key service beside the server's, which has fetched
        the keys of everybody who is unlocked."""
        async def run() -> T:
            db = DatabaseConnection(DatabaseConfig(
                url=self.database_url, pool_size=2, max_overflow=0, reserved_for_requests=0,
            ))
            await db.init()
            try:
                async with key_service(db, self.database_url, self.keepers) as (keys, held):
                    return await use(keys, held)
            finally:
                await db.close()

        # On a thread of its own, so that a test that runs on a loop can call it.
        with ThreadPoolExecutor(1) as pool:
            return pool.submit(asyncio.run, run()).result()


@contextmanager
def running_stack(
    folder: Path, issuer: TestIssuer, *, port: int = 0, acting_as: str = "",
    environment: Mapping[str, str] | None = None,
    started: Callable[[str, DockerContainer], None] = lambda _name, _container: None,
) -> Iterator[Stack]:
    """
    Start everything and take it down again.

    Args:
        folder: Where the server's log and files and the keeper's secrets go
        issuer: Who signs people's tokens
        port: Where the server listens; a free port when 0
        acting_as: The token of a request that brings none (ServerProcess)
        environment: Variables for the server
        started: Told of each container once it runs
    """
    with ExitStack() as stack:
        network = stack.enter_context(Network())

        def start(name: str, container: Any) -> Any:
            entered = stack.enter_context(container)
            started(name, entered)
            return entered

        # None of these needs another one, so they come up at the same time.
        with ThreadPoolExecutor() as pool:
            postgres = pool.submit(start, "postgres", build_postgres_container(network))
            dovecot = pool.submit(start, "dovecot", build_dovecot_container(network))
            mailpit = pool.submit(start, "mailpit", build_mailpit_container(network))
            radicale = pool.submit(start, "radicale", build_radicale_container(network))
            secrets = folder / "keeper"
            secrets.mkdir()
            keepers = pool.submit(
                stack.enter_context, run_keeper(secrets, copies=3, network=network),
            )
        for number, container in enumerate(keepers.result().containers, start=1):
            started(f"keeper-{number}", container)
        wait_dovecot_ready(dovecot.result())
        wait_mailpit_ready(mailpit.result())
        wait_radicale_ready(radicale.result())
        postimap = start("postimap", build_postimap_container(network, keepers.result()))
        wait_postimap_ready(postimap)

        url = postgres_url_for(postgres.result())
        with ThreadPoolExecutor(1) as pool:
            pool.submit(asyncio.run, run_migrations(url)).result()
        server = ServerProcess(
            folder, url, keepers.result(), issuer, port=port, acting_as=acting_as,
            environment=environment,
        )
        # Nothing of it is needed any more, so it gets no time to wind down.
        stack.callback(server.stop, signal.SIGKILL)
        everything = Stack(
            postgres.result(), dovecot.result(), mailpit.result(), radicale.result(),
            keepers.result(), postimap, server, issuer,
        )
        try:
            server.start()
        except AssertionError as error:
            raise RuntimeError(f"{error}\n\n{everything.report()}") from None
        yield everything
