"""
The upgrade from version 10, end to end: the released images of the old
version are used as two people would use them, stopped, carried over, and the
new version goes on from there on the same mail server.

One world for the whole file, and the tests run in the order they stand in:
each is one step of an upgrade.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import signal
import subprocess
import sys
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import httpx
import pytest
from sqlalchemy import select, update
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network

from mail_verdict.database.models import (
    GlacierAttachment,
    GlacierMessage,
    Message,
    UnifiedView,
)
from mail_verdict.seal.codec import msg_key_content
from mail_verdict.seal.keys import KeyRing, KeySet, Vault, unsealed
from mail_verdict.settings.agreements import agreed_by, providers_of
from mail_verdict.settings.credentials import CREDENTIAL_ENV_VARS, ProviderCredentialRepository
from mail_verdict.settings.service import SettingsService
from tests.helpers.devices import Phone
from tests.setup import server_process
from tests.setup.app_role import as_the_app, create_app_role
from tests.setup.auth import OWNER_SUBJECT, TestIssuer, bearer
from tests.setup.containers import (
    DOVECOT_IMAP_PORT,
    DOVECOT_PASSWORD,
    MAILPIT_HTTP_PORT,
    POSTGRES_ALIAS,
    POSTGRES_DB,
    POSTGRES_PASSWORD,
    POSTGRES_USER,
    build_postimap_container,
    wait_postimap_ready,
)
from tests.setup.images import POSTGRES_IMAGE
from tests.setup.imap_helpers import imap_session
from tests.setup.keeper import RunningKeeper, run_keeper
from tests.setup.migrations import run_migrations
from tests.setup.runtime import last_words, owner_labels
from tests.setup.server_process import ServerProcess
from tests.upgrade.old_world import (
    AGENT_SUBJECT,
    COPIED,
    JUST_RESTORED,
    OTHER_ADDRESS,
    OTHER_SUBJECT,
    OWNER_ADDRESS,
    POSTIMAP_KEY,
    REFUSED,
    REMOVING,
    SERVER_KEY,
    TO_BE_RESTORED,
    VERIFIED,
    OldWorld,
    fill,
    mail,
    old_world,
    wait_for,
)
from tests.upgrade.provider import Provider, running_provider
from upgrade.from_v10.people import KeysFile, People
from upgrade.from_v10.settings import New

pytestmark = pytest.mark.timeout(900)

_ROOT = Path(__file__).parents[2]
_INSTANCE_KEY = "33" * 32
# No provider key of whoever runs the tests gets in.
_NO_PROVIDER_KEYS = dict.fromkeys(CREDENTIAL_ENV_VARS.values(), "")
_INTO_THE_ARCHIVE = (COPIED, VERIFIED, REMOVING)
_BACK = (TO_BE_RESTORED, JUST_RESTORED)
_COUNTED = ("alerts", "pipeline_runs", "order_jobs", "verdicts", "outbox", "webhook_deliveries")


@dataclass
class World:
    """Both installations and what the steps learn on the way."""

    old: OldWorld
    postgres: PostgresContainer
    postimap: DockerContainer
    server: ServerProcess
    mailpit: DockerContainer
    provider: Provider
    folder: Path
    ids: dict[str, Any]
    outputs: list[str] = field(default_factory=list)
    before: dict[str, Any] = field(default_factory=dict)

    @property
    def keys_file(self) -> Path:
        """Where the owner's keys go."""
        return self.folder / "keys.json"

    def _url(self, user: str, password: str, scheme: str = "postgresql") -> str:
        port = self.postgres.get_exposed_port(5432)
        return f"{scheme}://{user}:{password}@127.0.0.1:{port}/{POSTGRES_DB}"

    @property
    def new(self) -> New:
        """The new database as the tool is told of it."""
        return New(
            as_the_app(self._url("postgres", POSTGRES_PASSWORD, "postgresql+asyncpg")),
            self._url(POSTGRES_USER, POSTGRES_PASSWORD, "postgresql+asyncpg"), _INSTANCE_KEY,
        )

    def sql(self, query: str, *args: Any) -> list[asyncpg.Record]:
        """Ask the new database, as its superuser."""
        async def ask() -> list[asyncpg.Record]:
            connection = await asyncpg.connect(self._url("postgres", POSTGRES_PASSWORD))
            try:
                rows: list[asyncpg.Record] = await connection.fetch(query, *args)
                return rows
            finally:
                await connection.close()
        return asyncio.run(ask())

    def one(self, query: str, *args: Any) -> Any:
        """The one value a query returns."""
        return self.sql(query, *args)[0][0]

    def rows_everywhere(self) -> dict[str, int]:
        """How many rows every table of the new database holds."""
        tables = self.sql("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        return {t[0]: self.one(f'SELECT count(*) FROM "{t[0]}"') for t in tables}

    def tool(self, *arguments: str, **environment: str) -> subprocess.Popen[str]:
        """Start the upgrade tool; its output is kept."""
        return subprocess.Popen(
            [sys.executable, "-m", "upgrade.from_v10", *arguments], cwd=_ROOT, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
            env={
                **os.environ, **_NO_PROVIDER_KEYS, "PYTHON_DISABLE_REMOTE_DEBUG": "1",
                "UPGRADE_FROM_URL": self.old.dsn, "UPGRADE_FROM_POSTIMAP_KEY": POSTIMAP_KEY,
                "UPGRADE_FROM_SERVER_KEY": SERVER_KEY, "UPGRADE_TO_URL": self.new.url,
                "UPGRADE_TO_OWNER_URL": self.new.owner_url,
                "UPGRADE_TO_INSTANCE_KEY": _INSTANCE_KEY, **environment,
            },
        )

    def run(self, *arguments: str, **environment: str) -> tuple[int, str]:
        """Run the tool to its end: exit status and everything it said."""
        process = self.tool(*arguments, **environment)
        said, _ = process.communicate(timeout=300)
        self.outputs.append(said)
        return process.returncode, said

    def _mail_server(self, address: str = OWNER_ADDRESS) -> Any:
        host = self.old.dovecot.get_container_host_ip()
        port = int(self.old.dovecot.get_exposed_port(DOVECOT_IMAP_PORT))
        return imap_session(host, port, address, DOVECOT_PASSWORD)

    def copies_on_mail_server(self, address: str = OWNER_ADDRESS) -> Counter[str]:
        """How often each subject is in INBOX and Archive of a mailbox."""
        found: Counter[str] = Counter()
        with self._mail_server(address) as connection:
            for folder in ("INBOX", "Archive"):
                if connection.select(folder, readonly=True)[0] != "OK":
                    continue
                _, entries = connection.uid("FETCH", "1:*", "(BODY.PEEK[HEADER.FIELDS (SUBJECT)])")
                found.update(
                    entry[1].decode().strip().removeprefix("Subject: ")
                    for entry in entries if isinstance(entry, tuple)
                )
        return found

    def imap_state(self) -> dict[str, list[str]]:
        """Every message of the owner's mailbox on the mail server, with its marks."""
        state = {}
        with self._mail_server() as connection:
            _, listed = connection.list()
            for line in listed:
                name = line.decode().rsplit(' "/" ', 1)[-1].rsplit(" ", 1)[-1].strip('"')
                if connection.select(f'"{name}"', readonly=True)[0] != "OK":
                    continue
                _, found = connection.uid("FETCH", "1:*", "(FLAGS)")
                # Without the running number, which changes when another mail leaves.
                state[name] = sorted(
                    entry.decode().partition(" ")[2] for entry in found if entry
                )
        return state

    def on_mail_server(self, subject: str, mark: str) -> None:
        """Mark a message read or remove it on the mail server itself."""
        with self._mail_server() as connection:
            status, _ = connection.select("INBOX")
            assert status == "OK"
            _, found = connection.uid("FETCH", "1:*", "(BODY.PEEK[HEADER.FIELDS (SUBJECT)])")
            [uid] = [
                re.search(rb"UID (\d+)", entry[0])[1].decode()  # type: ignore[index]
                for entry in found
                if isinstance(entry, tuple) and entry[1].strip().endswith(subject.encode())
            ]
            assert connection.uid("STORE", uid, "+FLAGS", f"({mark})")[0] == "OK"
            connection.expunge()

    def sent_through_mailpit(self) -> int:
        """How many mails ever left through the sending server."""
        host = self.mailpit.get_container_host_ip()
        port = self.mailpit.get_exposed_port(MAILPIT_HTTP_PORT)
        total: int = httpx.get(
            f"http://{host}:{port}/api/v1/messages", timeout=30,
        ).json()["total"]
        return total

    def report(self) -> str:
        """What the new services say."""
        return (
            f"--- server\n{self.server.last_words()}\n--- PostIMAP\n{last_words(self.postimap)}"
            f"\n--- tool\n{self.outputs[-1] if self.outputs else ''}"
        )


async def _roles(url: str) -> str:
    """The roles of an installation: PostIMAP owns the database without being
    a superuser, the server connects as a role of its own
    (charts/mail-verdict/examples). Returns the superuser's address of the
    new database."""
    connection = await asyncpg.connect(url)
    await connection.execute(
        f"CREATE ROLE {POSTGRES_USER} LOGIN PASSWORD '{POSTGRES_PASSWORD}'"
    )
    await connection.execute(f"CREATE DATABASE {POSTGRES_DB} OWNER {POSTGRES_USER}")
    await connection.close()
    database = url.rsplit("/", 1)[0] + f"/{POSTGRES_DB}"
    await create_app_role(database.replace("postgresql://", "postgresql+asyncpg://"))
    return database


@pytest.fixture(scope="module")
def world(
    _container_runtime: None, test_network: Network, dovecot_container: DockerContainer,
    mailpit_container: DockerContainer, radicale_container: DockerContainer,
    auth_issuer: TestIssuer, tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[World]:
    """Version 10, used and stopped; beside it an empty database that the new
    services created and were stopped on, as before an upgrade."""
    folder = tmp_path_factory.mktemp("upgrade")
    # Five databases' worth of containers run beside it on one machine.
    patience = pytest.MonkeyPatch()
    patience.setattr(server_process, "_STARTS_WITHIN_S", 400)
    postgres = (
        PostgresContainer(
            POSTGRES_IMAGE, dbname="postgres", username="postgres", password=POSTGRES_PASSWORD,
        )
        .with_network(test_network).with_network_aliases(POSTGRES_ALIAS)
        .with_kwargs(labels=owner_labels())
    )
    secrets = folder / "keeper"
    secrets.mkdir()
    with (
        old_world(test_network, dovecot_container, radicale_container, auth_issuer) as old,
        postgres, run_keeper(secrets, copies=1, network=test_network) as keeper,
        running_provider() as provider,
    ):
        try:
            ids = fill(old, provider)
        except BaseException:
            print(old.report()[-8000:])
            raise
        port = postgres.get_exposed_port(5432)
        asyncio.run(_roles(f"postgresql://postgres:{POSTGRES_PASSWORD}@127.0.0.1:{port}/postgres"))
        with _new_services(folder, postgres, keeper, test_network, auth_issuer) as (
            postimap, server,
        ):
            yield World(
                old, postgres, postimap, server, mailpit_container, provider, folder, ids,
            )
    patience.undo()


@contextmanager
def _new_services(
    folder: Path, postgres: PostgresContainer, keeper: RunningKeeper, network: Network,
    issuer: TestIssuer,
) -> Iterator[tuple[DockerContainer, ServerProcess]]:
    """PostIMAP 2 and the new server, each started once on the empty database
    and stopped again."""
    port = postgres.get_exposed_port(5432)
    # The rig signs the server in as its own role, and makes its tables as that.
    app = f"postgresql+asyncpg://postgres:{POSTGRES_PASSWORD}@127.0.0.1:{port}/{POSTGRES_DB}"
    with build_postimap_container(network, keeper) as postimap:
        wait_postimap_ready(postimap)
        with ThreadPoolExecutor(1) as pool:
            pool.submit(asyncio.run, run_migrations(app)).result()
        server = ServerProcess(
            folder, app, keeper, issuer,
            environment={
                **_NO_PROVIDER_KEYS, "MAIL_VERDICT_SECURITY_ENCRYPTION_KEY": _INSTANCE_KEY,
                "MAIL_VERDICT_GLACIER_INTERVAL_SECONDS": "3",
            },
        )
        try:
            server.start()
            server.stop()
            postimap.get_wrapped_container().stop()
            yield postimap, server
        finally:
            server.remove()


@pytest.fixture(autouse=True)
def _says_what_happened(world: World, request: pytest.FixtureRequest) -> Iterator[None]:
    yield
    report = getattr(request.node, "rep_call", None)
    if report is not None and report.failed:
        print(world.report()[-12000:])


async def _everything(people: People) -> KeyRing:
    """Everybody's keys on one ring, to look at all rows at once."""
    vaults = [people.ring(person).vault for person in await people.with_keys()]
    own = [vault.person for vault in vaults if vault.person is not None]
    accounts = {a: keys for vault in vaults for a, keys in vault.accounts.items()}
    everybody = KeySet(own[0].current, tuple(keys.current for keys in own[1:]))
    return KeyRing(Vault(everybody, accounts), frozenset(accounts))


def test_refuses_while_the_old_version_runs(world: World) -> None:
    status, said = world.run("plan")
    assert status == 1, said
    assert "other sessions are open on the old database" in said


def test_plan_names_a_value_the_new_database_would_refuse(world: World) -> None:
    world.old.stop()
    calendar = world.ids["calendar"]
    status, said = world.run("plan")
    assert status == 1, said
    [named] = [line for line in said.splitlines() if line.startswith("IN THE WAY")]
    assert named == (
        "IN THE WAY: the new database would refuse 1 of calendar_prefs: the rule "
        f"ck_calendar_prefs_color_override: {calendar}"
    )
    assert "tomato" not in said
    world.old.beside_the_services(
        ("UPDATE calendar_prefs SET color_override = '#ff6347' WHERE collection_id = $1",
         (calendar,)),
    )


def test_plan_names_a_change_that_is_tried_again_later(world: World) -> None:
    """PostIMAP 1.13 marks a change `failed` between two attempts. The new
    version would never hear of it."""
    world.old.beside_the_services(
        ("INSERT INTO sync_queue (account_id, action, status, next_retry_at) "
         "VALUES ($1, 'delete', 'failed', now() + interval '5 minutes')",
         (uuid.UUID(world.ids["account"]),)),
    )
    try:
        status, said = world.run("plan")
    finally:
        world.old.sql("DELETE FROM sync_queue WHERE status = 'failed'")
    assert status == 1, said
    assert f"1 changes are waiting for the mail server (sync_queue) for the account " \
        f"{world.ids['account']}" in said


def test_plan_says_what_it_would_do_and_writes_nothing(world: World) -> None:
    before = world.rows_everywhere()
    status, said = world.run("plan")
    assert status == 0, said
    assert "nothing is in the way" in said
    tried = re.search(r"^tried (\d+) rows", said, re.M)
    assert tried is not None and int(tried[1]) > 100, said
    assert f"{world.provider.address} (spam) is agreed to" in said
    # Every table of the old schema is spoken for.
    for table in world.old.sql("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"):
        assert re.search(rf"^{table[0]} +(moved|rebuilt|left) ", said, re.M), table[0]
    assert world.rows_everywhere() == before
    assert re.search(r"^push_subscriptions +left +1 ", said, re.M), said


def test_keys_are_not_made_for_a_server_with_another_secret(world: World) -> None:
    before = world.rows_everywhere()
    status, said = world.run(
        "keys", "--keys-file", str(world.keys_file), UPGRADE_TO_INSTANCE_KEY="44" * 32,
    )
    assert status == 1, said
    assert "UPGRADE_TO_INSTANCE_KEY is not the ENCRYPTION_KEY the new MailVerdict" in said
    assert world.rows_everywhere() == before
    assert world.keys_file.read_text() == ""


def test_copy_survives_being_killed_and_a_second_run_writes_nothing(world: World) -> None:
    status, said = world.run("keys", "--keys-file", str(world.keys_file), "--agent-subject",
                             AGENT_SUBJECT)
    assert status == 0, said
    chooser = random.Random()
    reached = []
    for attempt in range(8):
        # At a random moment after the copy began; each run goes on from the last.
        process = world.tool("copy", "--keys-file", str(world.keys_file))
        assert process.stdout is not None
        for line in process.stdout:
            if line.startswith("reading every message"):
                time.sleep(attempt * 0.15 * chooser.random())
                os.killpg(process.pid, signal.SIGKILL)
                break
        process.wait()
        reached.append(sum(world.rows_everywhere().values()))
    status, said = world.run("copy", "--keys-file", str(world.keys_file))
    assert status == 0, said
    complete = sum(world.rows_everywhere().values())
    assert world.one("SELECT count(*) FROM messages") == world.old.one(
        "SELECT count(*) FROM messages"
    )
    # The kills landed in the middle, and not all at the same place.
    assert reached == sorted(reached), reached
    assert len({total for total in reached if total < complete}) >= 2, (reached, complete)
    first = world.rows_everywhere()
    status, said = world.run("copy", "--keys-file", str(world.keys_file))
    assert status == 0, said
    written = [line for line in said.splitlines() if re.search(r": [1-9]\d* written", line)]
    assert written == []
    assert world.rows_everywhere() == first


def test_check_finds_both_sides_equal(world: World) -> None:
    status, said = world.run("check", "--keys-file", str(world.keys_file))
    assert status == 0, said
    assert "EQUAL" in said
    # It looked at something: the archive, mail, calendar entries.
    assert re.search(r"^glacier_messages +7 +0 +0 +0$", said, re.M), said
    assert re.search(r"^messages +\d\d +0 +0 +0$", said, re.M), said
    assert re.search(r"^dav_objects +7 +0 +0 +0$", said, re.M), said
    # Work for a file that is gone belongs to nobody: named, and no difference.
    assert re.search(r"^order_jobs +\d+ +0 +0 +0\n +1 more in the old database", said, re.M), said
    # Contact groups stay groups, whichever way their card says it.
    assert world.one("SELECT count(*) FROM dav_objects WHERE is_group") == 2
    # Mail that is in the archive is shown there, also where version 10 did not.
    assert world.old.one(
        "SELECT count(*) FROM glacier_messages WHERE state = 'glaciered' AND visible_at IS NULL"
    ) == 1
    assert world.one(
        "SELECT count(*) FROM glacier_messages WHERE state = 'glaciered' AND visible_at IS NULL"
    ) == 0
    assert re.search(r"archive: (\d+) bytes old, \1 bytes new", said)
    # A verdict of an account that was removed is left behind, and said.
    assert re.search(r"^verdicts +2 +0 +0 +0\n +1 more in the old database", said, re.M), said
    # Its alert came along, without the Message-ID in a readable column.
    assert world.one("SELECT count(*) FROM alerts WHERE dedupe_key LIKE '%<%'") == 0
    assert world.one(
        "SELECT count(*) FROM alerts WHERE account_id IS NOT NULL "
        "AND account_id NOT IN (SELECT id FROM accounts)"
    ) == 1


def test_no_device_of_version_10_takes_notifications(world: World) -> None:
    assert world.old.one("SELECT count(*) FROM push_subscriptions") == 1
    assert world.one("SELECT count(*) FROM push_subscriptions") == 0


def test_check_names_a_row_that_does_not_open_for_the_person_it_is_of(world: World) -> None:
    """The same words, sealed for somebody else: only their owner's keys tell."""
    owner = uuid.UUID(world.ids["owner"])

    async def seal_for(whose: str) -> uuid.UUID:
        async with People.open(world.new) as people:
            await people.unlock(KeysFile.at(world.keys_file, None), owner)
            [other] = await people.with_keys() - {owner}
            async with people.db.session() as session:
                sealed_for = {"owner": owner, "other": other}
                with unsealed(people.ring(sealed_for["other" if whose == "owner" else "owner"])):
                    view = (await session.execute(
                        select(UnifiedView.id, UnifiedView.name)
                        .where(UnifiedView.user_id == owner).limit(1)
                    )).one()
                with unsealed(people.ring(sealed_for[whose])):
                    await session.execute(
                        update(UnifiedView).where(UnifiedView.id == view.id)
                        .values(name=view.name).execution_options(synchronize_session=False)
                    )
        return uuid.UUID(str(view.id))

    view = asyncio.run(seal_for("other"))
    other_id = world.one("SELECT id FROM users WHERE id <> $1", owner)
    account = uuid.UUID(world.ids["account"])
    world.sql("UPDATE account_prefs SET user_id = $1 WHERE account_id = $2", other_id, account)
    world.sql("UPDATE secrets SET user_id = $1", other_id)
    try:
        status, said = world.run("check", "--keys-file", str(world.keys_file))
        assert status == 1, said
        assert f"unified_views {view}: does not open with the keys of person {owner}" in said
        assert f"account_prefs {account}: changed in whose" in said
        assert "1 of these do not open to the same value, for the same people" in said
        assert "Everything" not in said
    finally:
        asyncio.run(seal_for("owner"))
        world.sql("UPDATE account_prefs SET user_id = $1 WHERE account_id = $2", owner, account)
        world.sql("UPDATE secrets SET user_id = $1", owner)
    status, said = world.run("check", "--keys-file", str(world.keys_file))
    assert status == 0, said


def test_everybody_agreed_to_the_providers_they_had(world: World) -> None:
    """Asked the way the server asks before it sends anything."""

    async def look() -> None:
        async with People.open(world.new) as people:
            await people.unlock(
                KeysFile.at(world.keys_file, None), uuid.UUID(world.ids["owner"]),
            )
            settings = SettingsService(people.db)
            await settings.load()
            stored = ProviderCredentialRepository(people.db, _INSTANCE_KEY)
            everybody = await people.with_keys()
            assert len(everybody) == 2
            for person in everybody:
                with unsealed(people.ring(person)):
                    uses = await providers_of(people.db, settings.get, stored, person)
                    agreed = await agreed_by(people.db, person)
                assert all(use.agreed is True for use in uses), uses
                assert world.provider.address in {use.address for use in uses}
                assert world.provider.address in agreed
                if str(person) == world.ids["owner"]:
                    assert "api.anthropic.com" in agreed
                    assert "elsewhere.example" not in agreed

    asyncio.run(look())


def test_check_names_a_changed_a_missing_and_two_swapped_items(world: World) -> None:
    # Of one account: a text of another person's would not open at all.
    one, two = (row[0] for row in world.sql(
        "SELECT id FROM messages WHERE body_text IS NOT NULL AND account_id = $1 "
        "ORDER BY id LIMIT 2", uuid.UUID(world.ids["account"]),
    ))
    gone = world.sql("SELECT * FROM glacier_attachments ORDER BY id LIMIT 1")[0]
    swap = (
        "UPDATE messages a SET body_text = b.body_text FROM "
        "(SELECT id, body_text FROM messages WHERE id IN ($1, $2)) b "
        "WHERE a.id IN ($1, $2) AND a.id <> b.id"
    )
    group = world.one("SELECT id FROM dav_objects WHERE is_group ORDER BY id LIMIT 1")
    world.sql("ALTER TABLE messages DISABLE TRIGGER USER")
    world.sql("ALTER TABLE dav_objects DISABLE TRIGGER USER")
    try:
        world.sql("UPDATE dav_objects SET is_group = false WHERE id = $1", group)
        world.sql(swap, one, two)
        world.sql("DELETE FROM glacier_attachments WHERE id = $1", gone["id"])
        # A value that opens, in a row it does not belong to.
        world.sql("UPDATE orders SET summary = NULL")
        status, said = world.run("check", "--keys-file", str(world.keys_file))
        assert status == 1, said
        assert f"messages {one}: changed in body_text" in said
        assert f"messages {two}: changed in body_text" in said
        assert f"glacier_attachments {gone['id']}: only in the old database" in said
        assert re.search(r"orders [0-9a-f-]{36}: changed in summary", said)
        assert f"dav_objects {group}: changed in group" in said
        assert "DIFFERENT" in said
        # Ids and counts, nothing anybody wrote.
        for content in ("Owner mail", "Old mail", "ada@example.org", "Two books"):
            assert content not in said
    finally:
        world.sql(swap, one, two)
        columns = ", ".join(gone.keys())
        marks = ", ".join(f"${n}" for n in range(1, len(gone) + 1))
        world.sql(f"INSERT INTO glacier_attachments ({columns}) VALUES ({marks})", *gone.values())
        world.sql("ALTER TABLE messages ENABLE TRIGGER USER")
        world.sql("UPDATE dav_objects SET is_group = true WHERE id = $1", group)
        world.sql("ALTER TABLE dav_objects ENABLE TRIGGER USER")
    # Put right through the tool itself: one row, by its id.
    order = world.one("SELECT id FROM orders LIMIT 1")
    world.sql("DELETE FROM orders WHERE id = $1", order)
    for table, column in (("orders", "id"), ("order_mails", "order_id"),
                          ("order_facts", "order_id")):
        status, said = world.run("one", table, column, str(order), "--keys-file",
                                 str(world.keys_file))
        assert status == 0, said
    status, said = world.run("check", "--keys-file", str(world.keys_file))
    assert status == 0, said


def test_keys_are_in_the_file_and_nowhere_in_what_was_printed(world: World) -> None:
    [entry] = json.loads(world.keys_file.read_text())["people"].values()
    assert oct(world.keys_file.stat().st_mode)[-3:] == "600"
    assert entry["agent_subject"] == AGENT_SUBJECT
    everything = "\n".join(world.outputs)
    assert entry["mail_key"] not in everything
    assert entry["agent_key"] not in everything
    assert entry["agent_key"].split(".")[-1] not in everything


def _agent(world: World) -> httpx.Client:
    [entry] = json.loads(world.keys_file.read_text())["people"].values()
    token = world.old.issuer.mint(AGENT_SUBJECT, expires_in=3600)
    return httpx.Client(
        base_url=world.server.url, timeout=30,
        headers={**bearer(token), "X-Agent-Key": entry["agent_key"]},
    )


def test_the_new_version_goes_on_from_the_moved_rows(world: World) -> None:
    # While neither version runs: a mail is read on another device, one is
    # deleted there, and one arrives.
    world.on_mail_server("Owner mail 5", "\\Seen")
    world.on_mail_server("Owner mail 6", "\\Deleted")
    halfway = {
        row["id"]: row["subject"] for row in world.old.sql(
            "SELECT id, subject FROM messages WHERE subject = ANY($1) AND expunged_at IS NULL",
            [COPIED, VERIFIED],
        )
    }
    leaving = {row[0] for row in world.old.sql(
        "SELECT imap_uid FROM messages WHERE id = ANY($1)", list(halfway),
    )}
    assert len(leaving) == 2
    on_server = {
        folder: [
            line for line in lines
            if folder != "INBOX" or not any(f"UID {uid} " in line for uid in leaving)
        ]
        for folder, lines in world.imap_state().items()
    }
    world.old.deliver(mail("Arrived in between", to=OWNER_ADDRESS), OWNER_ADDRESS)
    sent = world.sent_through_mailpit()
    counts = {table: world.one(f"SELECT count(*) FROM {table}") for table in _COUNTED}
    everything = {row[0] for row in world.sql("SELECT id FROM messages")}
    moved = {row[0] for row in world.sql("SELECT id FROM messages WHERE expunged_at IS NULL")}

    world.server.start()
    # Before anybody used a key: a browser that knows nothing must not be able
    # to start the owner over. That would leave everything moved without a key.
    browser = httpx.Client(
        base_url=world.server.url, timeout=30,
        headers=bearer(world.old.issuer.mint(OWNER_SUBJECT, expires_in=3600)),
    )
    state = browser.get("/api/unlock/state").json()
    assert state["person"] == "set_up" and state["unfinished"] is False, state
    refused = browser.post("/api/unlock/setup", json={"kind": "browser", "label": "A browser"})
    assert refused.status_code == 409, refused.text
    agent = _agent(world)
    # The agent's key unlocks the owner on its first call.
    assert agent.get("/api/accounts").status_code == 200, agent.get("/api/accounts").text
    # The archive is looked after for a while before PostIMAP has compared a
    # single folder: what was on its way back is not given up for that.
    wait_for(
        lambda: world.one("SELECT count(*) FROM glacier_messages WHERE state = 'copied'") == 0,
        "the archive's first pass",
    )
    time.sleep(7)  # two more passes
    assert world.one("SELECT count(*) FROM glacier_messages WHERE state = 'restoring'") == 2
    world.postimap.get_wrapped_container().start()
    wait_postimap_ready(world.postimap)
    # The new mail, and the two that were on their way back from the archive.
    wait_for(
        lambda: world.one(
            "SELECT count(*) FROM journal WHERE type = 'message' AND op = 'insert'"
        ) >= 3,
        "the mail that arrived in between",
    )
    wait_for(
        lambda: world.one(
            "SELECT count(*) FROM glacier_messages WHERE state NOT IN ('glaciered', 'restored')"
        ) == 0,
        "the archive to finish what version 10 had begun",
    )
    wait_for(
        lambda: world.one(
            "SELECT count(*) FROM journal WHERE type = 'message' AND op = 'update' "
            "AND 'is_seen' = ANY(changed)"
        ),
        "the mark set on the mail server meanwhile",
    )
    time.sleep(10)  # room for anything that would wrongly act on moved mail

    # Nothing was copied again: a line in the journal for each of those three.
    arrived = world.sql(
        "SELECT row_id FROM journal WHERE type = 'message' AND op = 'insert'"
    )
    assert len(arrived) == 3, arrived
    assert not {uuid.UUID(row[0]) for row in arrived} & everything
    now = {row[0] for row in world.sql("SELECT id FROM messages WHERE expunged_at IS NULL")}
    assert len(now - moved) == 3
    # What happened on the mail server meanwhile was picked up, and the two
    # that were copied into the archive already have left it.
    assert set(halfway) <= moved - now and len(moved - now - set(halfway)) == 1
    assert world.one(
        "SELECT count(*) FROM journal WHERE type = 'message' AND op = 'update' "
        "AND 'is_seen' = ANY(changed)"
    ) == 1
    # Nothing was sent, nothing changed on the mail server.
    assert world.sent_through_mailpit() == sent
    # (New mail is the new version's to file and mark; what was there is not.)
    after = world.imap_state()
    touched = {
        folder: sorted(set(lines) - set(after.get(folder, [])))
        for folder, lines in on_server.items() if set(lines) - set(after.get(folder, []))
    }
    assert not touched, (touched, after)
    # Nothing moved was judged, filed, sorted or announced again.
    for table, column in (("alerts", "message_id"), ("pipeline_runs", "message_id"),
                          ("order_jobs", "message_id"), ("verdicts", "mail_id")):
        added = max(world.one(f"SELECT count(*) FROM {table}") - counts[table], 0)
        about = world.sql(
            f"SELECT {column} FROM {table} ORDER BY created_at DESC LIMIT {added}"
        )
        assert not any(row[0] in everything for row in about), (table, about)
    # It was checked for spam by the provider of before, without anybody being
    # asked, and no other mail was sent there.
    wait_for(lambda: world.provider.received, "the spam check of the new mail")
    assert all("Arrived in between" in request for request in world.provider.received)
    assert {p["agreed"] for p in agent.get("/api/me/ai-providers").json()} == {True}
    assert all(p["unanswered"] == 0 for p in agent.get("/api/admin/ai-providers").json())
    assert world.one("SELECT count(*) FROM outbox") == counts["outbox"]
    assert world.one("SELECT count(*) FROM outbox WHERE status NOT IN ('sent', 'dead')") == 0
    assert world.one("SELECT count(*) FROM webhook_deliveries") == counts["webhook_deliveries"]

    # The next new mail arrives as usual.
    world.old.deliver(mail("After the upgrade", to=OWNER_ADDRESS), OWNER_ADDRESS)
    wait_for(
        lambda: world.one(
            "SELECT count(*) FROM journal WHERE type = 'message' AND op = 'insert'"
        ) == 4,
        "new mail after the upgrade",
    )
    # A moved mail is read through the API, with the agent's key.
    message = world.old.sql("SELECT id, subject FROM messages WHERE subject = 'With a file'")[0]
    answer = agent.get(f"/api/messages/{message['id']}")
    assert answer.status_code == 200, answer.text
    assert "With a file" in answer.text
    # The groups are offered as groups, and not listed as people.
    wait_for(
        lambda: len(agent.get("/api/contacts/groups").json()["groups"]) == 2,
        "the contact groups",
    )
    names = {c["summary"] for c in agent.post(
        "/api/contacts/list", json={},
    ).json()["contacts"]}
    assert names == {"Sample Contact"}


def test_what_was_halfway_into_the_archive_or_out_of_it_ends_where_it_would_have(
    world: World,
) -> None:
    subjects = [*_INTO_THE_ARCHIVE, *_BACK, REFUSED]
    before = {
        row["subject"]: bytes(row["raw_source"]) for row in world.old.sql(
            "SELECT subject, raw_source FROM messages WHERE subject = ANY($1) "
            "UNION SELECT subject, raw_source FROM glacier_messages WHERE subject = ANY($1)",
            subjects,
        )
    }
    assert set(before) == set(subjects)

    async def look() -> tuple[dict[str, list[bytes]], dict[str, list[Any]], set[uuid.UUID]]:
        live: dict[str, list[bytes]] = {}
        archived: dict[str, list[Any]] = {}
        async with People.open(world.new) as people:
            await people.unlock(
                KeysFile.at(world.keys_file, None), uuid.UUID(world.ids["owner"]),
            )
            with unsealed(await _everything(people)):
                async with people.db.session() as session:
                    for row in await session.execute(
                        select(Message.envelope, Message.raw_source)
                        .where(Message.expunged_at.is_(None))
                    ):
                        live.setdefault(row.envelope["subject"], []).append(row.raw_source)
                    for kept in await session.execute(
                        select(GlacierMessage.id, GlacierMessage.envelope, GlacierMessage.state,
                               GlacierMessage.raw_source)
                        .where(GlacierMessage.visible_at.is_not(None))
                    ):
                        archived.setdefault(kept.envelope["subject"], []).append(kept)
                    with_files = set(await session.scalars(
                        select(GlacierAttachment.glacier_message_id)
                    ))
        return live, archived, with_files

    live, archived, with_files = asyncio.run(look())
    on_server = world.copies_on_mail_server()
    for subject in _INTO_THE_ARCHIVE:
        [row] = archived[subject]
        assert (row.state, bytes(row.raw_source)) == ("glaciered", before[subject]), subject
        assert row.id in with_files, subject
        assert subject not in live and on_server[subject] == 0, subject
    for subject in _BACK:
        assert live[subject] == [before[subject]], subject
        assert subject not in archived and on_server[subject] == 1, subject
    # The server kept it: so did the mailbox, and the copy is withdrawn.
    assert live[REFUSED] == [before[REFUSED]]
    assert REFUSED not in archived
    assert world.copies_on_mail_server(OTHER_ADDRESS)[REFUSED] == 1


def test_the_mail_key_sets_up_a_phone_and_no_first_set_up_takes_its_place(world: World) -> None:
    [entry] = json.loads(world.keys_file.read_text())["people"].values()
    token = world.old.issuer.mint(OWNER_SUBJECT, expires_in=3600)
    owner = httpx.Client(base_url=world.server.url, headers=bearer(token), timeout=30)
    # A browser that knows nothing must not be able to start the owner over:
    # that would leave everything that was moved without a key.
    state = owner.get("/api/unlock/state").json()
    assert state["person"] == "set_up" and state["unfinished"] is False, state
    refused = owner.post("/api/unlock/setup", json={"kind": "browser", "label": "A browser"})
    assert refused.status_code == 409, refused.text

    phone = Phone(world.server.url, token)
    answer = asyncio.run(phone.set_up("/api/unlock/devices", mail_key=entry["mail_key"]))
    assert answer.status_code == 200, answer.text
    accounts = httpx.get(
        f"{world.server.url}/api/accounts", headers={**bearer(token), **phone.headers},
        timeout=30,
    )
    assert accounts.status_code == 200, accounts.text
    assert OWNER_ADDRESS in accounts.text


def test_everybody_else_is_in_custody_and_their_mail_goes_on(world: World) -> None:
    token = world.old.issuer.mint(OTHER_SUBJECT, expires_in=3600)
    state = httpx.get(
        f"{world.server.url}/api/unlock/state", headers=bearer(token), timeout=30,
    ).json()
    assert state["person"] == "custody", state
    assert state["locked"] is False, state
    # Their account is synced although they never came.
    wait_for(
        lambda: world.one(
            "SELECT count(*) FROM accounts a JOIN account_owners o ON o.account_id = a.id "
            "WHERE o.user_id <> '00000000-0000-0000-0000-000000000001' AND a.state = 'active'"
        ) == 1,
        "the other person's mailbox to be synced",
    )


def test_a_message_the_new_sync_copied_has_the_key_the_upgrade_computes(world: World) -> None:
    """The upgrade gives moved mail the key PostIMAP 2 gives the same mail:
    shown on a mail PostIMAP 2 copied itself, with the upgrade's own formula."""

    async def look() -> None:
        async with People.open(world.new) as people:
            await people.unlock(
                KeysFile.at(world.keys_file, None), uuid.UUID(world.ids["owner"]),
            )

            with unsealed(await _everything(people)):
                async with people.db.session() as session:
                    rows = (await session.execute(select(
                        Message.account_id, Message.msg_key, Message.message_id,
                        Message.envelope, Message.received_at, Message.size_bytes,
                    ))).all()
            assert len(rows) > 15
            subjects = {row.envelope["subject"] for row in rows}
            assert {"Arrived in between", "After the upgrade", "Owner mail 1"} <= subjects
            for row in rows:
                owner = uuid.UUID(world.ids["owner"])
                if not people.has_account(owner, row.account_id):
                    continue
                expected = people.account_key(owner, row.account_id).blind_hash(
                    msg_key_content(
                        row.message_id, row.envelope["from"], row.envelope["subject"],
                        row.received_at, row.size_bytes,
                    ), "message.msg_key",
                )
                assert bytes(row.msg_key) == expected, row.envelope["subject"]
            # Moved and newly copied mail of one sender carry the sender alike.
            senders = {row.envelope["from"] for row in rows if "mail" in row.envelope["subject"]}
            assert len(senders) == 1, senders

    asyncio.run(look())
