"""
An installation of version 10 as its users left it: the released images of
MailVerdict 10.9 and PostIMAP 1.13 with a mail server and a calendar server,
filled through the old API and its own sync.

Everything a person does goes through the API. What version 10 writes only
with an AI provider at hand (verdicts, orders, chats, vectors, alerts about
mail) is inserted beside it by `seed_what_needs_a_provider`, about mail the
sync brought in. Mail halfway into the archive or out of it is left there by
version 10's own steps, run in its image (`OldWorld.stop`).
"""

from __future__ import annotations

import asyncio
import imaplib
import json
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import httpx
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network

from mail_verdict.core.encryption import encrypt
from tests.setup.auth import OWNER_SUBJECT, TestIssuer, bearer
from tests.setup.containers import (
    DOVECOT_ALIAS,
    DOVECOT_IMAP_PORT,
    DOVECOT_LMTP_PORT,
    DOVECOT_PASSWORD,
    MAILPIT_ALIAS,
    MAILPIT_SMTP_PORT,
    RADICALE_ALIAS,
    RADICALE_PORT,
)
from tests.setup.dav_helpers import (
    create_addressbook,
    create_calendar,
    discover,
    put_object,
    sample_contact,
    sample_event,
)
from tests.setup.imap_helpers import imap_session
from tests.setup.mail_delivery import deliver_message
from tests.setup.runtime import free_port, last_words, owner_labels
from tests.upgrade.images import POSTGRES_IMAGE, POSTIMAP_IMAGE, SERVER_IMAGE
from tests.upgrade.provider import Provider

OLD_ALIAS = "postgres-old"
PASSWORD = "old-world"  # noqa: S105 -- throwaway, container-local only
POSTIMAP_KEY, SERVER_KEY = "11" * 32, "22" * 32
AGENT_SUBJECT, OTHER_SUBJECT = "agent-subject", "bea-subject"
OWNER_ADDRESS, OTHER_ADDRESS = "owner@test.local", "bea@test.local"
_WAIT_S = 120

# Mail that version 10 was stopped on in the middle of a move into the archive
# or out of it, by subject.
COPIED, VERIFIED, REMOVING = "Halfway copied", "Halfway verified", "Halfway removing"
# On its way back: still to be put on the server, and there but not seen yet.
TO_BE_RESTORED, JUST_RESTORED = "Old mail 0", "Old mail 1"
# The other person's: the mail server refused to remove it.
REFUSED = "Bea mail 0"

# Run in version 10's image: its own steps, each stopping where it is told to.
_ARCHIVE_STEPS = """
import asyncio, json, os, uuid
from mail_verdict.config import get_config
from mail_verdict.database.connection import close_database, init_database
from mail_verdict.glacier.operations import copy_message, expunge_message, verify_message
from mail_verdict.glacier.restore import start_restore

async def main():
    db = await init_database(get_config().database)
    for until, one, folder in json.loads(os.environ["STEPS"]):
        if until == "restoring":
            started = await start_restore(db, uuid.UUID(one), uuid.UUID(folder))
            assert started.ok, started
            continue
        copy = await copy_message(db, uuid.UUID(one))
        assert copy.status == "copied", copy
        if until in ("verified", "removing"):
            assert await verify_message(db, copy.glacier_id)
        if until == "removing":
            assert await expunge_message(db, copy.glacier_id) == "expunged"
    await close_database()

asyncio.run(main())
"""


def wait_for[T](look: Callable[[], T], what: str, within: float = _WAIT_S) -> T:
    """Until `look` returns something true."""
    until = time.monotonic() + within
    while True:
        found = look()
        if found:
            return found
        assert time.monotonic() < until, f"waited {within:.0f} s for {what}"
        time.sleep(0.5)


def mail(
    subject: str, *, to: str, sender: str = "Ada <ada@example.org>", age_days: int = 0,
    attachment: bytes | None = None, html: str | None = None,
) -> bytes:
    """One invented message."""
    message = EmailMessage()
    message["Subject"], message["From"], message["To"] = subject, sender, to
    message["Message-ID"] = f"<{uuid.uuid4()}@example.org>"
    message["Date"] = format_datetime(datetime.now(timezone.utc) - timedelta(days=age_days))
    message.set_content(f"Text of {subject}.\n\nSecond paragraph of {subject}.")
    if html:
        message.add_alternative(html, subtype="html")
    if attachment is not None:
        message.add_attachment(
            attachment, maintype="application", subtype="pdf", filename=f"{subject}.pdf",
        )
    return message.as_bytes()


@dataclass
class OldWorld:
    """The running old installation."""

    postgres: PostgresContainer
    postimap: DockerContainer
    server: DockerContainer
    dovecot: DockerContainer
    radicale: DockerContainer
    url: str
    issuer: TestIssuer
    environment: dict[str, str]
    owner: httpx.Client = field(init=False)
    other: httpx.Client = field(init=False)

    def __post_init__(self) -> None:
        self.owner = self._client(OWNER_SUBJECT)
        self.other = self._client(OTHER_SUBJECT)

    def _client(self, subject: str) -> httpx.Client:
        token = self.issuer.mint(subject, email=f"{subject}@test.local", name=subject)
        return httpx.Client(base_url=self.url, headers=bearer(token), timeout=30)

    @property
    def dsn(self) -> str:
        """The old database, from this machine."""
        port = self.postgres.get_exposed_port(5432)
        return f"postgresql://mailverdict:{PASSWORD}@127.0.0.1:{port}/mail_verdict"

    def sql(self, query: str, *args: Any) -> list[asyncpg.Record]:
        """Ask the old database."""
        async def ask() -> list[asyncpg.Record]:
            connection = await asyncpg.connect(self.dsn)
            try:
                rows: list[asyncpg.Record] = await connection.fetch(query, *args)
                return rows
            finally:
                await connection.close()
        return asyncio.run(ask())

    def one(self, query: str, *args: Any) -> Any:
        """The one value a query returns."""
        return self.sql(query, *args)[0][0]

    def deliver(self, message: bytes, recipient: str) -> None:
        """Hand a message to the mail server."""
        deliver_message(
            message, self.dovecot.get_container_host_ip(),
            int(self.dovecot.get_exposed_port(DOVECOT_LMTP_PORT)),
            sender="sender@example.org", recipient=recipient,
        )

    def stop(self) -> None:
        """Stop the old services the way an upgrade does: the server first,
        then PostIMAP once nothing waits for the mail server any more."""
        self.server.get_wrapped_container().stop()
        self._archive_steps(*(
            (until, self._live(subject), "")
            for until, subject in (
                ("copied", COPIED), ("verified", VERIFIED), ("removing", REMOVING),
            )
        ))
        waiting = "status IN ('pending', 'processing', 'failed')"
        wait_for(lambda: not self.one(
            f"SELECT (SELECT count(*) FROM sync_queue WHERE {waiting})"
            f" + (SELECT count(*) FROM dav_sync_queue WHERE {waiting})"
            " + (SELECT count(*) FROM outbox WHERE status = 'processing')"
        ), "the old PostIMAP to carry out what waited")
        self.postimap.get_wrapped_container().stop()
        self._stopped_in_the_middle()

    def _live(self, subject: str) -> str:
        return str(self.one("SELECT id FROM messages WHERE subject = $1", subject))

    def _archive_steps(self, *steps: tuple[str, str, str]) -> None:
        """Have version 10 do these steps of its archive and nothing after."""
        with (
            DockerContainer(SERVER_IMAGE)
            .with_kwargs(
                network_mode="host", labels=owner_labels(), entrypoint=["python", "-c"],
            )
            .with_command([_ARCHIVE_STEPS])
            .with_envs(**self.environment, STEPS=json.dumps(steps))
        ) as container:
            status = container.get_wrapped_container().wait(timeout=_WAIT_S)["StatusCode"]
            assert status == 0, last_words(container)

    def _stopped_in_the_middle(self) -> None:
        """What only stands still while PostIMAP does not run: two mails on
        their way back for hours, and a removal the mail server refused."""
        inbox = self.one(
            "SELECT folder_id FROM messages WHERE subject = 'Owner mail 0'"
        )
        archived = {
            subject: self.one("SELECT id FROM glacier_messages WHERE subject = $1", subject)
            for subject in (TO_BE_RESTORED, JUST_RESTORED)
        }
        refused = uuid.UUID(self._live(REFUSED))
        self._archive_steps(
            *(("restoring", str(one), str(inbox)) for one in archived.values()),
            ("removing", str(refused), ""),
        )
        host = self.dovecot.get_container_host_ip()
        port = int(self.dovecot.get_exposed_port(DOVECOT_IMAP_PORT))
        [stored] = self.sql(
            "SELECT raw_source, received_at FROM glacier_messages WHERE id = $1",
            archived[JUST_RESTORED],
        )
        with imap_session(host, port, OWNER_ADDRESS, DOVECOT_PASSWORD) as connection:
            assert connection.append(
                "INBOX", None, imaplib.Time2Internaldate(stored["received_at"]),
                stored["raw_source"],
            )[0] == "OK"
        self.beside_the_services(
            ("UPDATE outbox SET status = 'sent', updated_at = now() - interval '2 hours' "
             "WHERE id = (SELECT restore_outbox_id FROM glacier_messages WHERE id = $1)",
             (archived[JUST_RESTORED],)),
            # The comparison under way when it was sent ended without having seen
            # it, and was the last one before everything stopped.
            ("UPDATE folders SET last_synced_at = now() - interval '2 hours' + interval "
             "'5 seconds' WHERE id = $1", (inbox,)),
            ("UPDATE glacier_messages SET restore_started_at = now() - interval '2 hours' "
             "WHERE state = 'restoring'", ()),
            # How PostIMAP 1.13 records a removal it gave up (its outbound.ts).
            ("UPDATE sync_queue SET status = 'dead', attempts = 5, error = 'refused', "
             "processed_at = now() WHERE message_id = $1", (refused,)),
            ("UPDATE messages SET expunged_at = NULL WHERE id = $1", (refused,)),
            ("INSERT INTO sync_notifications (account_id, action, message_id, folder_id, error, "
             "reverted_at) SELECT account_id, 'delete', id, folder_id, 'refused', now() "
             "FROM messages WHERE id = $1", (refused,)),
        )

    def beside_the_services(self, *statements: tuple[str, tuple[Any, ...]]) -> None:
        """Write rows without anything being queued for a server."""
        async def write() -> None:
            connection = await asyncpg.connect(self.dsn)
            try:
                await connection.execute("SET session_replication_role = replica")
                for statement, args in statements:
                    await connection.execute(statement, *args)
            finally:
                await connection.close()
        asyncio.run(write())

    def report(self) -> str:
        """What the old services say."""
        return f"--- old server\n{last_words(self.server)}\n--- old PostIMAP\n" + last_words(
            self.postimap
        )


@contextmanager
def old_world(
    network: Network, dovecot: DockerContainer, radicale: DockerContainer, issuer: TestIssuer,
) -> Iterator[OldWorld]:
    """Start version 10 on a database of its own."""
    postgres = (
        PostgresContainer(
            POSTGRES_IMAGE, dbname="mail_verdict", username="mailverdict", password=PASSWORD,
        )
        .with_network(network).with_network_aliases(OLD_ALIAS)
        .with_kwargs(labels=owner_labels())
    )
    postimap = (
        DockerContainer(POSTIMAP_IMAGE).with_network(network)
        .with_envs(
            POSTIMAP_DATABASE_HOST=OLD_ALIAS, POSTIMAP_DATABASE_PORT="5432",
            POSTIMAP_DATABASE_NAME="mail_verdict", POSTIMAP_DATABASE_USER="mailverdict",
            DB_PASSWORD=PASSWORD, ENCRYPTION_KEY=POSTIMAP_KEY,
            POSTIMAP_IMAP_TLS_REJECT_UNAUTHORIZED="false",
            POSTIMAP_SMTP_TLS_REJECT_UNAUTHORIZED="false",
            POSTIMAP_SYNC_INTERVAL_SECONDS="3", POSTIMAP_DAV_POLL_SECONDS="3",
        )
        .with_kwargs(labels=owner_labels())
    )
    with postgres, postimap:
        port = free_port()
        database = (
            f"postgresql+asyncpg://mailverdict:{PASSWORD}@127.0.0.1:"
            f"{postgres.get_exposed_port(5432)}/mail_verdict"
        )
        wait_for(
            lambda: "PostIMAP started" in last_words(postimap, 400), "the old PostIMAP to start",
        )
        environment = {
            **issuer.environment(), "MAIL_VERDICT_DATABASE_URL": database,
            "ENCRYPTION_KEY": SERVER_KEY, "MAIL_VERDICT_SERVER_PORT": str(port),
            "MAIL_VERDICT_SERVER_HOST": "127.0.0.1",
            "MAIL_VERDICT_GLACIER_INTERVAL_SECONDS": "3",
            "MAIL_VERDICT_GLACIER_CONFIRM_GRACE_SECONDS": "1",
        }
        server = (
            DockerContainer(SERVER_IMAGE)
            .with_kwargs(network_mode="host", labels=owner_labels())
            .with_envs(**environment)
        )
        with server:
            url = f"http://127.0.0.1:{port}"

            def healthy() -> bool:
                try:
                    return httpx.get(f"{url}/api/health", timeout=2).status_code == 200
                except httpx.HTTPError:
                    return False

            try:
                wait_for(healthy, "the old server to answer")
            except AssertionError as error:
                raise AssertionError(f"{error}\n{last_words(server)}") from None
            yield OldWorld(
                postgres, postimap, server, dovecot, radicale, url, issuer, environment,
            )


def _ok(reply: httpx.Response) -> Any:
    assert reply.status_code < 300, f"{reply.request.method} {reply.request.url}: " + (
        f"{reply.status_code} {reply.text}"
    )
    return reply.json() if reply.content else None


def _mailbox(client: httpx.Client, address: str) -> str:
    account_id: str = _ok(client.post("/api/accounts", json={
        "name": address, "imap_host": DOVECOT_ALIAS, "imap_port": DOVECOT_IMAP_PORT,
        "imap_user": address, "imap_password": DOVECOT_PASSWORD, "smtp_host": MAILPIT_ALIAS,
        "smtp_port": MAILPIT_SMTP_PORT, "smtp_user": address, "smtp_password": "any",
    }))["id"]
    return account_id


def fill(old: OldWorld, provider: Provider) -> dict[str, Any]:
    """Use version 10 as two people would. Returns ids the tests look at."""
    owner, other = old.owner, old.other
    me = _ok(owner.get("/api/me"))["user_id"]
    _ok(owner.post(f"/api/admin/users/{me}/subjects", json={
        "subject": AGENT_SUBJECT, "access": "full", "label": "the agent",
    }))
    _ok(owner.post("/api/admin/users", json={
        "display_name": "Bea", "email": OTHER_ADDRESS, "role": "user", "subject": OTHER_SUBJECT,
    }))
    for number in range(8):
        old.deliver(mail(f"Owner mail {number}", to=OWNER_ADDRESS), OWNER_ADDRESS)
    old.deliver(
        mail("With a file", to=OWNER_ADDRESS, attachment=b"%PDF-1.4 " + b"x" * 4000,
             html="<p>Formatted <b>text</b></p>"),
        OWNER_ADDRESS,
    )
    for number in range(3):
        old.deliver(
            mail(f"Old mail {number}", to=OWNER_ADDRESS, age_days=40,
                 attachment=b"archived file " + bytes([number]) * 2000),
            OWNER_ADDRESS,
        )
    for subject in (COPIED, VERIFIED, REMOVING):
        old.deliver(
            mail(subject, to=OWNER_ADDRESS, age_days=40, attachment=subject.encode() * 200),
            OWNER_ADDRESS,
        )
    for number in range(4):
        old.deliver(mail(f"Bea mail {number}", to=OTHER_ADDRESS), OTHER_ADDRESS)
    account = _mailbox(owner, OWNER_ADDRESS)
    theirs = _mailbox(other, OTHER_ADDRESS)
    wait_for(lambda: old.one("SELECT count(*) FROM messages") >= 19, "the mail to be copied")

    # Calendar and contacts: made on the server, mirrored by the sync.
    host = old.radicale.get_container_host_ip()
    base = f"http://{host}:{old.radicale.get_exposed_port(RADICALE_PORT)}"
    with httpx.Client(auth=("owner", "any"), timeout=20) as dav:
        principal = discover(dav, base)
        calendar = create_calendar(dav, principal, "Private")
        book = create_addressbook(dav, principal, "People")
        for number in range(3):
            uid = f"event-{number}"
            put_object(dav, f"{calendar}{uid}.ics", sample_event(uid), "text/calendar")
        for number in range(2):
            uid = f"contact-{number}"
            put_object(dav, f"{book}{uid}.vcf", sample_contact(uid), "text/vcard")
        for uid, kind in (("group-0", "KIND"), ("group-1", "X-ADDRESSBOOKSERVER-KIND")):
            put_object(dav, f"{book}{uid}.vcf", (
                f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:Family {uid}\r\n{kind}:group\r\n"
                "MEMBER:urn:uuid:contact-0\r\nEND:VCARD\r\n"
            ), "text/vcard")
    _ok(owner.post("/api/dav-accounts", json={
        "name": "Calendar", "discovery_url": f"http://{RADICALE_ALIAS}:{RADICALE_PORT}/",
        "username": "owner", "password": "any",
    }))
    wait_for(lambda: old.one("SELECT count(*) FROM dav_objects") >= 7, "events and contacts")
    # Version 10 took any text for a calendar's colour, version 11 does not.
    [shown, *_] = old.sql("SELECT id FROM dav_collections WHERE kind = 'calendar'")
    _ok(owner.patch(f"/api/calendars/{shown['id']}", json={"color_override": "tomato"}))

    # What people set up.
    _ok(owner.post("/api/identities", json={
        "account_id": account, "address": "alias@test.local", "display_name": "Alias",
        "is_default": False,
    }))
    _ok(owner.post("/api/unified/views", json={"name": "Everything", "emoji": "📬"}))
    _ok(owner.put("/api/assistant/notes", json={"body": "My own notes", "assistant_body": ""}))
    _ok(owner.put("/api/secrets/CANTEEN_TOKEN", json={"value": "secret-value-1"}))
    _ok(owner.post(f"/api/accounts/{account}/image-exceptions", json={
        "type": "sender", "value": "ada@example.org",
    }))
    # Settings saved once, the instance's and the person's own.
    for category, data in list(_ok(owner.get("/api/settings")).items())[:4]:
        _ok(owner.put(f"/api/settings/{category}", json={"data": data}))
    document = _ok(owner.get("/api/pipeline"))
    owner.put("/api/pipeline", json=document.get("document", document))
    messages = old.sql(
        "SELECT id, subject FROM messages WHERE account_id = $1 AND subject LIKE 'Owner mail%' "
        "ORDER BY subject", uuid.UUID(account),
    )
    _ok(owner.post(f"/api/messages/{messages[0]['id']}/action", json={"action": "flag"}))
    _ok(owner.post(f"/api/messages/{messages[1]['id']}/action", json={"action": "mark_read"}))
    _ok(owner.post(f"/api/messages/{messages[2]['id']}/action", json={
        "action": "keyword_add", "keyword": "todo",
    }))
    _ok(owner.post("/api/outbox", json={
        "account_id": account, "kind": "send", "to": ["someone@example.com"],
        "subject": "Sent from version 10", "body_text": "It went out once.",
    }))
    _ok(owner.post("/api/outbox", json={
        "account_id": account, "kind": "draft", "to": ["someone@example.com"],
        "subject": "A draft", "body_text": "Not sent.",
    }))
    wait_for(
        lambda: old.one("SELECT count(*) FROM outbox WHERE status = 'sent'") >= 2,
        "the mail to be sent and the draft to be saved",
    )
    owner.post(
        "/api/orders/files", files={"file": ("ticket.pdf", b"%PDF-1.4 ticket", "application/pdf")},
    )
    # The archive: mail that sat in the archive folder for a month leaves the
    # mail server and lives on in the database alone.
    folder = _ok(owner.post(f"/api/accounts/{account}/folders", json={"name": "Archive"}))["id"]
    _ok(owner.patch(f"/api/folders/{folder}/prefs", json={"special_use_override": "archive"}))
    wait_for(
        lambda: old.one("SELECT initial_sync_done FROM folders WHERE id = $1", uuid.UUID(folder)),
        "the archive folder on the mail server",
    )
    for row in old.sql(
        "SELECT id FROM messages WHERE account_id = $1 AND subject LIKE 'Old mail%'",
        uuid.UUID(account),
    ):
        _ok(owner.post(f"/api/messages/{row['id']}/action", json={"action": "archive"}))
    _ok(owner.patch(f"/api/accounts/{account}", json={
        "glacier_enabled": True, "glacier_auto_days": 30,
    }))
    wait_for(
        lambda: old.one("SELECT count(*) FROM glacier_messages WHERE state = 'glaciered'") >= 3,
        "old mail to be moved off the mail server", within=240,
    )
    # The other person keeps an archive too, with nothing moved there by itself.
    _ok(other.patch(f"/api/accounts/{theirs}", json={"glacier_enabled": True}))
    seed_what_needs_a_provider(old, uuid.UUID(account), uuid.UUID(me), provider)
    return {"account": account, "theirs": theirs, "owner": me, "calendar": shown["id"]}


def seed_what_needs_a_provider(
    old: OldWorld, account: uuid.UUID, owner: uuid.UUID, provider: Provider,
) -> None:
    """Rows version 10 writes only after asking an AI provider, about mail
    that is really there, and a device registered for notifications."""
    rows = old.sql(
        "SELECT id, message_id, from_addr, received_at, thread_id FROM messages "
        "WHERE account_id = $1 AND subject LIKE 'Owner mail%' ORDER BY subject", account,
    )
    first, second = rows[3], rows[4]
    order, chat, removed = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    dimensions = old.one(
        "SELECT atttypmod FROM pg_attribute WHERE attrelid = 'message_embeddings'::regclass "
        "AND attname = 'embedding'"
    )
    vector = "[" + ",".join(str((i % 7 - 3) / 10) for i in range(dimensions)) + "]"
    statements: list[tuple[str, tuple[Any, ...]]] = [
        ("INSERT INTO verdicts (id, account_id, mail_id, msg_key, message_id_hdr, from_addr, "
         "is_spam, model_used, reasoning, source) VALUES ($1,$2,$3,$4,$4,$5,false,'m','Looks "
         "fine','ai')", (uuid.uuid4(), account, first["id"], first["message_id"],
                         first["from_addr"])),
        # A verdict about a mail that was deleted since.
        ("INSERT INTO verdicts (id, account_id, mail_id, msg_key, message_id_hdr, from_addr, "
         "is_spam, model_used, reasoning, source) VALUES ($1,$2,$3,'<gone@example.org>',"
         "'<gone@example.org>','x@example.org',true,'m','Was spam','ai')",
         (uuid.uuid4(), account, uuid.uuid4())),
        # What stays behind when an account is removed: about mail nobody has.
        ("INSERT INTO verdicts (id, account_id, mail_id, msg_key, message_id_hdr, from_addr, "
         "is_spam, model_used, reasoning, source) VALUES ($1,$2,$3,'<left@example.org>',"
         "'<left@example.org>','x@example.org',true,'m','Was spam','ai')",
         (uuid.uuid4(), removed, uuid.uuid4())),
        ("INSERT INTO alerts (id, user_id, kind, deliver_at, title, dedupe_key, account_id, "
         "delivered_at) VALUES ($1,$2,'mail',now(),'Old news',$3,$4,now())",
         (uuid.uuid4(), owner, f"mail:{removed}:<left@example.org>", removed)),
        ("INSERT INTO message_embeddings (id, account_id, msg_key, message_id, model, status, "
         "embedding, source_hash, received_at) VALUES ($1,$2,$3,$4,'model-a','done',"
         "$5::halfvec,'abc',$6)", (uuid.uuid4(), account, first["message_id"], first["id"],
                                   vector, first["received_at"])),
        ("INSERT INTO orders (id, user_id, merchant, subject, status, summary, "
         "summary_preview, written_at, mail_count) VALUES ($1,$2,'Shop','Two books',"
         "'On its way','A longer summary','A longer',now(),1)", (order, owner)),
        ("INSERT INTO order_mails (id, order_id, account_id, msg_key, message_id, thread_id, "
         "subject, from_addr, received_at, attached_by) VALUES ($1,$2,$3,$4,$5,$6,'Owner "
         "mail','ada@example.org',$7,'ai')", (uuid.uuid4(), order, account,
                                              second["message_id"], second["id"],
                                              second["thread_id"], second["received_at"])),
        ("INSERT INTO order_facts (id, order_id, kind, label, value, value_norm) VALUES "
         "($1,$2,'order_number','Order','AB-123','AB123')", (uuid.uuid4(), order)),
        # A file added by hand whose order was deleted again, the file with it: the work done
        # for it stays, and names nothing that says whose it was.
        ("INSERT INTO order_jobs (id, kind, file_id, origin, status, outcome) VALUES "
         "($1,'file',$2,'upload','done','created')", (uuid.uuid4(), uuid.uuid4())),
        ("INSERT INTO assistant_chats (id, user_id, title, preview, starter_kind, starter) "
         "VALUES ($1,$2,'About a mail','Sure','menu','{}')", (chat, owner)),
        ("INSERT INTO assistant_items (id, chat_id, seq, version, kind, payload, internal, "
         "fallback_text) VALUES ($1,$2,1,1,'message',$3,'{}','Hello')",
         (uuid.uuid4(), chat, json.dumps({"role": "user", "text": "Hello"}))),
        ("INSERT INTO assistant_model_messages (chat_id, epoch, seq, role, content) VALUES "
         "($1,0,1,'user',$2)", (chat, json.dumps([{"type": "text", "text": "Hello"}]))),
        ("INSERT INTO alerts (id, user_id, kind, deliver_at, title, body, dedupe_key, "
         "account_id, message_id, delivered_at) VALUES ($1,$2,'mail',now(),'Ada','Owner "
         "mail',$3,$4,$5,now())", (uuid.uuid4(), owner, f"mail:{account}:{first['message_id']}",
                                   account, first["id"])),
        ("INSERT INTO push_subscriptions (id, user_id, transport, installation_id, relay_url, "
         "encrypted_relay_ticket, encrypted_content_key, muted_channels, reminders_enabled) "
         "VALUES ($1,$2,'native',$3,'https://relay.example',$4,$5,'{orders}',true)",
         (uuid.uuid4(), owner, uuid.uuid4(), encrypt("ticket-1", SERVER_KEY),
          encrypt(("ab" * 32), SERVER_KEY))),
        ("INSERT INTO provider_credentials (provider, encrypted_key) VALUES ('anthropic', $1)",
         (encrypt("provider-key-1", SERVER_KEY),)),
        # Every mailbox is checked for spam by a provider with an address of its own.
        ("INSERT INTO provider_credentials (provider, encrypted_key) VALUES ('custom', $1)",
         (encrypt("provider-key-2", SERVER_KEY),)),
        ("INSERT INTO settings (category, data) VALUES ('ai', $1::jsonb) ON CONFLICT (category) "
         "DO UPDATE SET data = settings.data || EXCLUDED.data", (json.dumps({
             "provider": "custom", "base_url": provider.base_url, "model": "m",
         }),)),
        ("UPDATE account_prefs SET spam_enabled = true", ()),
        # Values of forms version 10 accepted and version 11 refuses.
        ("UPDATE attachments SET content_type = 'Application/PDF; name=\"x.pdf\"' WHERE id = "
         "(SELECT id FROM attachments ORDER BY id LIMIT 1)", ()),
        ("UPDATE glacier_attachments SET content_type = 'Anna''s holiday pictures' WHERE id = "
         "(SELECT id FROM glacier_attachments ORDER BY id LIMIT 1)", ()),
        # In the archive, and in no list of version 10.
        ("UPDATE glacier_messages SET visible_at = NULL WHERE id = (SELECT id FROM "
         "glacier_messages WHERE state = 'glaciered' AND subject <> ALL($1) LIMIT 1)",
         ([TO_BE_RESTORED, JUST_RESTORED],)),
        ("UPDATE dav_collections SET color = 'red', supported_components = '{VEVENT,VOTHER}' "
         "WHERE kind = 'calendar'", ()),
        ("INSERT INTO alerts (id, user_id, kind, deliver_at, title, dedupe_key, recurrence_id, "
         "delivered_at) VALUES ($1,$2,'reminder',now(),'Soon','reminder:odd',"
         "'2026-01-05T10:00:00Z',now())", (uuid.uuid4(), owner)),
    ]
    old.beside_the_services(*statements)
