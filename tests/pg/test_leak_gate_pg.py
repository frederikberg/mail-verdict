"""
The leak gate: content put into every table, every route and every tool of the
shipped server is afterwards searched for wherever it could be read by whoever
runs the server. How it works and what it covers: `tests/leaks/`. What to do
when it is red: `docs/development.md`, *The leak gate*.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from compression import zstd
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

import pytest
import pytest_asyncio
from sqlalchemy import text
from testcontainers.community.postgres import PostgresContainer

from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Attachment,
    Base,
    DavAccount,
    DavCollection,
    Message,
    UserIdentity,
)
from mail_verdict.seal.types import BlindIndex, Sealed
from tests.helpers.dav_rows import mirror
from tests.helpers.enrolment import enrol, key_service, mailbox
from tests.helpers.mail_rows import insert_row
from tests.helpers.sealed_pg import TEST_KEYS
from tests.leaks import places
from tests.leaks.allowed import FREE_TEXT
from tests.leaks.calls import ENDING, READING_AND_WRITING, Caller
from tests.leaks.devices import PROVEN_HERE, Person
from tests.leaks.marks import Marks
from tests.leaks.places import Finding
from tests.leaks.rows import Rows, fill_every_table
from tests.pg.conftest import init_database_for_url
from tests.setup.auth import OWNER_SUBJECT, TestIssuer, bearer
from tests.setup.keeper import RunningKeeper
from tests.setup.postimap_schema import create_database
from tests.setup.server_process import ServerProcess

pytestmark = pytest.mark.timeout(900)

_LEAKS = Path(places.__file__).parent
_POSTIMAP = Path(__file__).parents[2] / "src/mail_verdict/postimap/classification.json"


@pytest_asyncio.fixture()
async def database(postgres_url: str) -> AsyncIterator[tuple[str, DatabaseConnection]]:
    """A database of the test's own, and a connection to it."""
    url = await create_database(postgres_url, f"gate_{uuid.uuid4().hex[:8]}")
    connection = await init_database_for_url(url)
    try:
        yield url, connection
    finally:
        await connection.close()


class Planted(NamedTuple):
    """A running server full of content, and its person."""

    caller: Caller
    person: Person
    account_id: uuid.UUID


class _Run:
    """A server that has been given content everywhere, and what it left."""

    def __init__(
        self, folder: Path, database: tuple[str, DatabaseConnection], keeper: RunningKeeper,
        issuer: TestIssuer, postgres: PostgresContainer, holes: bool = False,
    ) -> None:
        self.url, self.db = database
        self.folder, self.keeper, self.issuer, self.postgres = folder, keeper, issuer, postgres
        self.marks = Marks()
        kept = folder / "kept"
        kept.mkdir()
        self.server = ServerProcess(folder, self.url, keeper, issuer, environment={
            "PYTHONPATH": f"{_LEAKS / 'server_hook'}:{_LEAKS.parents[1]}",
            "LEAK_GATE_KEEP": str(kept),
            # Nothing leaves the machine: no name resolves, no provider answers.
            "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9",
            "NO_PROXY": "127.0.0.1,localhost",
            "LEAK_GATE_HOLES": str(_LEAKS) if holes else "",
        })

    @asynccontextmanager
    async def planted(self) -> AsyncIterator[Planted]:
        """Plant the content and start the server; its person is unlocked."""
        # The keeper is the whole run's, and refuses the owner of a new
        # database for the newer keys it remembers of the last one.
        self.keeper.forget()
        async with key_service(self.db, self.url, self.keeper) as (keys, held):
            way_in = await enrol(keys, OWNER_USER_ID)
            account_id, folder_id = await mailbox(self.db, keys, held, OWNER_USER_ID)
            dav_account_id = uuid.uuid4()
            async with self.db.session() as session:
                new = await keys.new_account(session, OWNER_USER_ID, dav_account_id, dav=True)
                vault = held.vault_of(OWNER_USER_ID)
                assert vault is not None
                TEST_KEYS.adopt(OWNER_USER_ID, vault)
                await insert_row(
                    session, DavAccount, id=dav_account_id, name="calendar", is_active=False,
                )
                session.add_all(new.rows)
            await self._a_real_mail(account_id, folder_id)
            rows = await fill_every_table(
                self.db, self.marks, account_id, folder_id, dav_account_id,
            )
            every = {
                f"{table.name}.{column.name}" for table in Base.metadata.sorted_tables
                for column in table.columns if isinstance(column.type, Sealed)
            }
            assert rows.sealed == every, "sealed columns without a mark"
            await self._a_contact(rows, dav_account_id)
            await self._log_every_statement()
            try:
                self.server.start()
                person = Person(
                    self.server.url, OWNER_USER_ID, lambda: self.issuer.mint(OWNER_SUBJECT),
                    way_in, self.marks,
                )
                await person.use_everything(*await self._access_key())

                def headers() -> dict[str, str]:
                    assert person.phone.session is not None
                    return {
                        **bearer(self.issuer.mint(OWNER_SUBJECT)),
                        "X-Device-Session": person.phone.session,
                    }

                with Caller(self.server.url, headers, self.marks, rows.ids) as caller:
                    yield Planted(caller, person, account_id)
            finally:
                self.server.stop()
                self.keeper.forget()

    async def lock(self) -> None:
        """Everybody's keys are gone, as after a power cut."""
        self.keeper.forget()
        await asyncio.to_thread(self.server.restart)

    async def _access_key(self) -> tuple[str, str]:
        """An access key of the owner's: its subject, and a sign-in of it."""
        subject = f"machine-{uuid.uuid4()}"
        async with self.db.session() as session:
            await insert_row(
                session, UserIdentity, subject=subject, user_id=OWNER_USER_ID, access="full",
            )
        return subject, self.issuer.mint(subject)

    async def _log_every_statement(self) -> None:
        name = self.url.rpartition("/")[2]
        async with self.db.engine.connect() as connection:
            for setting in ("log_statement = 'all'", "log_parameter_max_length = -1"):
                await connection.execute(text(f'ALTER DATABASE "{name}" SET {setting}'))
            await connection.commit()

    async def _a_real_mail(self, account_id: uuid.UUID, folder_id: uuid.UUID) -> None:
        """One the server can read, beside the rows it can only stumble on."""
        message_id = uuid.uuid4()

        def mark(part: str) -> str:
            return self.marks.new(f"a mail's {part}")

        async with self.db.session() as session:
            await insert_row(
                session, Message, id=message_id, account_id=account_id, folder_id=folder_id,
                imap_uid=7, thread_id=uuid.uuid4(), subject=mark("subject"),
                from_addr=f"{mark('sender')}@example.com", message_id=f"<{mark('id')}@x>",
                body_text=mark("text"), body_html=f"<p>{mark('html')}</p>",
                received_at=datetime.now(timezone.utc),
            )
            await insert_row(
                session, Attachment, id=uuid.uuid4(), message_id=message_id,
                filename=f"{mark('file name')}.txt", content_type="text/plain",
                data=mark("file").encode(), size_bytes=16,
            )

    async def _a_contact(self, rows: Rows, dav_account_id: uuid.UUID) -> None:
        """An address book with a contact beside the calendar with its event:
        both are rows of the same tables."""
        book = uuid.uuid4()

        def mark(part: str) -> str:
            return self.marks.new(f"a contact's {part}")

        async with self.db.session() as session:
            await insert_row(
                session, DavCollection, id=book, account_id=dav_account_id, kind="addressbook",
                slug=mark("book"), display_name=mark("book name"),
            )
            rows.ids["addressbooks"] = book
            rows.ids["contacts"] = await mirror(session, book, "\r\n".join((
                "BEGIN:VCARD", "VERSION:3.0", f"UID:{mark('uid')}", f"FN:{mark('name')}",
                f"EMAIL:{mark('address')}@example.com", f"NOTE:{mark('note')}",
                "END:VCARD", "",
            )))

    async def findings(self) -> list[Finding]:
        """Everything readable that was left, the server's files looked at
        while it still runs."""
        found = await places.in_columns(self.url, self.marks)
        found += places.in_files(self.folder, self.marks, leave_out=[self.server.log])
        self.server.stop()
        found += places.in_files(self.folder, self.marks, leave_out=[self.server.log])
        found += places.in_log(self.server.log.read_bytes(), self.marks)
        found += places.in_log(b"".join(self.keeper.container.get_logs()), self.marks)
        found += places.in_statements(b"".join(self.postgres.get_logs()), self.marks)
        found += await places.in_database_files(self.url, self.postgres, self.marks)
        return found


def _readable_memory(pid: int) -> bool:
    try:
        open(f"/proc/{pid}/mem", "rb").close()
    except FileNotFoundError, PermissionError:
        return False
    return True


@pytest.mark.asyncio
async def test_nothing_of_a_persons_mail_is_readable_outside_the_server(
    tmp_path: Path, database: tuple[str, DatabaseConnection], keeper: RunningKeeper,
    auth_issuer: TestIssuer, postgres_container: PostgresContainer,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run = _Run(tmp_path, database, keeper, auth_issuer, postgres_container)
    async with run.planted() as planted:
        caller = planted.caller
        # A process that is still starting has no keys yet.
        until = time.monotonic() + 60
        while open_ones := [
            command for pid, command in run.server.processes().items() if _readable_memory(pid)
        ]:
            assert time.monotonic() < until, f"the memory of these can be read: {open_ones}"
            await asyncio.sleep(0.2)
        assert any("processes.child" in command for command in run.server.processes().values())
        opened = await asyncio.to_thread(caller.every_tool, deleting=False)
        opened |= await asyncio.to_thread(caller.mail_with_a_file, planted.account_id)
        opened |= await asyncio.to_thread(caller.every_route, READING_AND_WRITING)
        opened |= await asyncio.to_thread(caller.every_tool, deleting=True)
        await run.lock()
        locked = await asyncio.to_thread(caller.every_route, ("get", "post"))
        await planted.person.wake()
        opened |= await asyncio.to_thread(caller.every_route, ("delete",))
        for ending in ENDING:
            opened |= await asyncio.to_thread(caller.every_route, READING_AND_WRITING, ending)
        # The writer has the lowest priority, so on a busy machine it is late.
        async with asyncio.timeout(240):
            while not any(path.is_file() for path in run.server.search_files.rglob("*")):
                await asyncio.sleep(0.2)
        found = await run.findings()
    answered = Counter(status // 100 for status in opened.values())
    with capsys.disabled():
        print(f"\ncalls by answer: {sorted(answered.items())}")
        print("not carried out:", sorted((s, n) for n, s in opened.items() if s >= 300))
    assert not found, f"content is readable:\n{places.report(found)}"

    # Nothing found says something only where the calls got anywhere.
    refused = sorted(
        name for name, status in opened.items() if status == 422 and name != PROVEN_HERE
    )
    assert not refused, f"never ran, for want of a sample in tests/leaks/samples.py: {refused}"
    not_the_person = {name for name, status in opened.items() if status in (401, 423)}
    assert not not_the_person, f"the calls were not the unlocked person's: {not_the_person}"
    # A route that never worked has shown nothing. These need a provider for
    # searches by meaning or a push relay, which a machine without a way out has not.
    broken = {name for name, status in opened.items() if status >= 500} - {
        "POST /api/embeddings/search", "tool semantic_search_mail",
        "POST /api/alerts/subscriptions/native",
    }
    assert not broken, f"these failed; plant what they can read: {sorted(broken)}"
    assert answered[2] >= 195, f"fewer calls work than before: {answered}"
    assert Counter(locked.values())[423] > 80, "the calls were not a locked person's"


@pytest.mark.asyncio
async def test_a_leak_of_each_kind_is_reported_with_its_place(
    tmp_path: Path, database: tuple[str, DatabaseConnection], keeper: RunningKeeper,
    auth_issuer: TestIssuer, postgres_container: PostgresContainer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate itself, against a server that leaks (`tests/leaks/holes.py`)
    and three columns that do not do what their type says."""
    seal, blind = Sealed.process_bind_param, BlindIndex.process_bind_param

    def seal_or_not(self: Sealed, value: Any, dialect: Any) -> bytes | None:
        if self.domain == "verdict.reasoning":
            return str(value).encode()
        if self.domain == "order.summary":
            return zstd.compress(str(value).encode())
        return seal(self, value, dialect)

    def blind_or_not(self: BlindIndex, value: Any, dialect: Any) -> bytes | None:
        if self.domain == "dav_object.href" and value is not None:
            return hashlib.sha256(value.encode()).digest()[:16]
        return blind(self, value, dialect)

    monkeypatch.setattr(Sealed, "process_bind_param", seal_or_not)
    monkeypatch.setattr(BlindIndex, "process_bind_param", blind_or_not)

    run = _Run(tmp_path, database, keeper, auth_issuer, postgres_container, holes=True)
    async with run.planted() as planted:
        await asyncio.to_thread(planted.caller.every_route, ("get",), "/contacts/changes")
        found = await run.findings()
    places_found = {finding.place for finding in found}
    asked = "GET /api/contacts/changes since"
    for kind, place, content in (
        ("a plain column", r"column verdicts\.reasoning \(text\)", "verdicts.reasoning"),
        ("one only compressed", r"column orders\.summary \(zstd, text\)", "orders.summary"),
        ("a hash without a key", r"column dav_objects\.href_hash \(a hash.*", None),
        ("a table's file", r"database file .* \(verdicts\)", "verdicts.reasoning"),
        ("the write-ahead log", r"database file .*pg_wal/.*", "verdicts.reasoning"),
        ("a log line", r"log line holes at .*holes\.py:\d+", asked),
        ("a device session", r"log line holes at .*", "the phone's session"),
        ("the bytes of a Mail Key", r"log line holes at .*", "the Mail Key"),
        ("the access log", r"log line uvicorn\.access at .*", asked),
        ("a statement", r"sent to the database: SELECT length.*", asked),
        ("printed text", r"log text that is no line of the log", asked),
        ("a deleted temporary file", r"file opened by tempfile\.py.*holes\.py.*", asked),
        ("a file for searching", r"file opened by __init__\.py.*holes\.py.*", asked),
        ("a statement that failed", r"sent to the database: SELECT CAST.*", asked),
    ):
        assert any(
            re.fullmatch(place, finding.place) and content in (None, finding.content)
            for finding in found
        ), f"{kind} went unnoticed; found: {sorted(places_found)}"
    # The database's own words, in the log by way of an exception's text.
    lines = [line for line in run.server.log.read_text().splitlines() if "invalid input" in line]
    assert places.in_log("\n".join(lines).encode(), run.marks)


@pytest.mark.asyncio
async def test_a_readable_column_cannot_hold_content_unless_somebody_looked(
    database: tuple[str, DatabaseConnection],
) -> None:
    taking = await places.columns_taking_any_text(database[0], json.loads(_POSTIMAP.read_text()))
    assert not taking - FREE_TEXT, (
        "readable columns that take any text; seal them, or let a check constraint take codes "
        f"only (tests/leaks/allowed.py): {sorted(taking - FREE_TEXT)}"
    )
    assert not FREE_TEXT - taking, f"no longer needed in the list: {sorted(FREE_TEXT - taking)}"
