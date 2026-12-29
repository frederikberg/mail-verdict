#!/usr/bin/env python3
"""Bring up an ephemeral, compose-less development stack for one worktree.

compose.dev.yaml's fixed container names, host ports, and pgdata bind mount
mean only one instance of it can exist on a machine at a time, and two
worktrees on different Alembic revisions cannot share its one database at
all -- the app runs `alembic upgrade head` at startup and refuses on two
heads. This script solves both by starting the stack the e2e tests run on
(tests/setup/stack.py): Postgres, Dovecot, Mailpit, Radicale, three copies of
the keeper and PostIMAP on a private network with random host ports, and
*this worktree's* application, migrated, as processes of its own. It prints
where to reach it. Run one per worktree; nothing is shared
between them.

    python scripts/devstack.py
    python scripts/devstack.py --to bob@test.local
    python scripts/devstack.py --as second
    python scripts/devstack.py --port 18310 --issuer-port 18311
    python scripts/devstack.py --without-features

The application validates a token on every API request, so the stack runs
its own token issuer (tests/setup/auth.py) and serves the app so that a
request without a token acts as one user: the instance owner (admin), or
with `--as second` an ordinary second user. Seeding runs as that user too,
so the seeded accounts are theirs. Both users' tokens are printed; a request
carrying either one's `Authorization: Bearer ...` acts as that user instead.
The issuer also serves the sign-in a phone app runs (discovery, an authorize
page offering both users, token and revocation endpoints), so a debug build
of the Android or iPhone app can sign in to the stack through its own
flow; `--port` and `--issuer-port` fix the two ports a phone has to reach,
for `adb reverse`. `--without-features` makes GET /api/me list no
`features`, which is how a phone sees a server older than its calendar and
contacts areas.

Delivers the test corpus and an invitation, creates and waits for the
account, seeds calendars and contacts (scripts/seed_dev.py), links the
Personal calendar to the mailbox's identity so its invitations can be
answered, then blocks
until interrupted (Ctrl-C, or a `kill` of this process) -- both stop the
uvicorn server and tear down every container, cleanly and completely.

The signal has to reach *this* process. Running it through a pipe (`python
scripts/devstack.py | tee log`) or any other wrapper and then killing the
wrapper leaves this process an orphan, still running with its containers
still up -- a wrapper shell has no reason to forward a signal to a child
it never waited on. Find the actual `python scripts/devstack.py` PID
(`pgrep -f scripts/devstack.py`) and signal that one directly.

Nobody is set up yet: whoever opens the stack in a browser, or signs a phone
app in, goes through the real first set-up, and the accounts are added as soon
as the acting user has been through it. `--set-up` does that for both users
with a phone of the script's own; a request without a token then also carries
that phone's session, so `curl` and a browser are in at once.

Enter `restart` to restart the server, PostIMAP and the keeper one after the
other, as an update does: nobody has to unlock again. `lock` is a power cut:
every key is gone and requests answer 423 until a device unlocks, which
`unlock` does for the script's own phones (--set-up).

Teardown verifies its own work: every container this run started is
checked again, by ID, against the container runtime after the exit stack
has unwound, and force-removed if it is somehow still there. A run that
cannot confirm every container gone says so and exits non-zero instead of
printing "stopped" -- a stop that leaves a container running is not a
successful stop.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import signal
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from types import FrameType

from sqlalchemy import select
from testcontainers.core.container import DockerContainer

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from mail_verdict.accounts.provision import create_mail_account  # noqa: E402
from mail_verdict.auth.ownership import owned_account_name, set_dav_account_owner  # noqa: E402
from mail_verdict.database.models import CalendarPrefs, DavCollection, Identity  # noqa: E402
from mail_verdict.postimap.actions import create_dav_account  # noqa: E402
from mail_verdict.seal.keeper import KeyService, set_key_service  # noqa: E402
from scripts.seed_dev import (  # noqa: E402
    DEFAULT_DAV_USER,
    SOON_REMINDER,
    SOON_START,
    invitation_message,
    seed_calendar,
)
from scripts.seed_large import seed_calendars, seed_contacts, seed_mail  # noqa: E402
from tests.setup.auth import OWNER_SUBJECT, TestIssuer  # noqa: E402
from tests.setup.containers import (  # noqa: E402
    DOVECOT_ALIAS,
    DOVECOT_IMAP_PORT,
    DOVECOT_LMTP_PORT,
    DOVECOT_PASSWORD,
    MAILPIT_ALIAS,
    MAILPIT_SMTP_PORT,
    RADICALE_ALIAS,
    RADICALE_PORT,
)
from tests.setup.mail_delivery import load_corpus  # noqa: E402
from tests.setup.runtime import bootstrap_container_runtime  # noqa: E402
from tests.setup.stack import Stack, running_stack  # noqa: E402

# The longest the server accepts (auth.max_token_lifetime_seconds).
_TOKEN_LIFETIME_S = 24 * 3600
# How long the first calendar sync is waited for.
_CALENDAR_WITHIN_S = 60
DEFAULT_RECIPIENT = "alice@test.local"
SECOND_SUBJECT = "second-user"
# Who a request may act as: label -> (subject, email claim, name claim).
USERS = {
    "owner": (OWNER_SUBJECT, None, "Owner"),
    "second": (SECOND_SUBJECT, "second@test.local", "Second user"),
}


def _verify_torn_down(container_ids: dict[str, str]) -> list[str]:
    """Confirm every container this run started is actually gone, by asking the
    container runtime directly rather than trusting that the exit stack's own
    __exit__ calls landed. Force-removes anything still there and returns the
    names of whatever could not be removed even then -- empty means clean.

    This is the check the exit code alone cannot stand in for: a container
    whose stop() call itself raised (podman quirk, a runtime that was already
    gone, anything) does not stop the rest of the stack unwinding, so a run
    can print every "Starting ..." line, reach `stop.wait()`, and still leave
    a container running with nothing about the process's own exit revealing
    it.
    """
    from docker.errors import NotFound

    import docker

    client = docker.from_env()
    survivors = []
    for name, container_id in container_ids.items():
        try:
            container = client.containers.get(container_id)
        except NotFound:
            continue
        try:
            container.remove(force=True)
        except NotFound:
            continue
        except Exception:  # deliberately broad: any removal failure counts as a survivor
            survivors.append(name)
    return survivors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--to", default=DEFAULT_RECIPIENT,
        help="mailbox to seed with the test corpus and add as the account",
    )
    parser.add_argument(
        "--large", action="store_true",
        help="also seed the corpus a real account has -- thousands of messages across "
             "folders, thirty calendar collections and a few thousand contacts "
             "(see scripts/seed_large.py). Takes a few minutes and syncs for longer.",
    )
    parser.add_argument(
        "--as", dest="acting_user", choices=("owner", "second"), default="owner",
        help="who a request without a token acts as, and who the seeded accounts belong to: "
             "the instance owner (admin) or an ordinary second user",
    )
    parser.add_argument(
        "--port", type=int, default=0,
        help="host port for the application (default: a free one)",
    )
    parser.add_argument(
        "--issuer-port", type=int, default=0,
        help="host port for the token issuer a phone signs in at (default: a free one)",
    )
    parser.add_argument(
        "--without-features", action="store_true",
        help="list no features in GET /api/me, as a server older than the phone apps' "
             "calendar and contacts areas does",
    )
    parser.add_argument(
        "--set-up", action="store_true",
        help="set both users up at once and let requests without a token in, in place of the "
             "first set-up in the browser or the phone app",
    )
    args = parser.parse_args()

    build_index = REPO_ROOT / "ui" / "build" / "index.html"
    if not build_index.exists():
        print(
            f"warning: {build_index} does not exist -- the API will run, but every page 404s. "
            "Build it with `cd ui && npm run build`.",
            file=sys.stderr,
        )

    bootstrap_container_runtime()

    stop = threading.Event()

    def _handle_signal(_signum: int, _frame: FrameType | None) -> None:
        stop.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    # Populated as each container starts, read again after the exit stack has
    # unwound -- see _verify_torn_down.
    container_ids: dict[str, str] = {}

    try:
        _run(container_ids, args, stop)
    finally:
        # Runs whether the stack above unwound on Ctrl-C or on an exception
        # partway through startup -- a container that started before a later
        # one failed to come up is exactly the case most likely to leak, and
        # is also the case an exception propagating straight out of main()
        # would otherwise skip this check for entirely.
        survivors = _verify_torn_down(container_ids)
        if survivors:
            print(
                f"warning: {', '.join(survivors)} could not be confirmed removed -- check "
                "`podman ps` and remove manually.",
                file=sys.stderr,
            )
        else:
            print("Every container this run started is confirmed gone.")

    return 1 if survivors else 0


def _run(container_ids: dict[str, str], args: argparse.Namespace, stop: threading.Event) -> None:
    """The stack's actual startup, seeding and run -- factored out of main()
    so its `finally` can verify teardown regardless of how this returns."""
    issuer = TestIssuer(port=args.issuer_port)
    tokens: dict[str, str] = {}
    for label, (subject, email, name) in USERS.items():
        tokens[label] = issuer.mint(subject, email=email, name=name, expires_in=_TOKEN_LIFETIME_S)
        issuer.offer_sign_in(label, subject, email=email, name=name)
    environment = {
        # A throwaway key for this stack's stored provider keys; one already in
        # the environment is kept.
        "MAIL_VERDICT_SECURITY_ENCRYPTION_KEY":
            os.environ.get("ENCRYPTION_KEY") or secrets.token_hex(32),
        # No push relay unless one is named: a phone signed in to this stack
        # would otherwise register with the production relays config.yaml
        # lists, and this stack's pushes would go out through them.
        "MAIL_VERDICT_PUSH_RELAY_URLS": os.environ.get("MAIL_VERDICT_PUSH_RELAY_URLS", ""),
        "MAIL_VERDICT_SERVER_LOG_LEVEL": "INFO",
        "SERVED_WITHOUT_FEATURES": "1" if args.without_features else "",
    }

    def note(name: str, container: DockerContainer) -> None:
        container_ids[name] = container.get_container_id()
        print(f"Started {name}.")

    print("Starting the services ...")
    try:
        with tempfile.TemporaryDirectory(prefix="mail-verdict-devstack-") as folder, running_stack(
            Path(folder), issuer, port=args.port, acting_as=tokens[args.acting_user],
            environment=environment, started=note,
        ) as stack:
            if args.set_up:
                people = {
                    label: stack.person(subject, email=email, name=name)
                    for label, (subject, email, name) in USERS.items()
                }
                stack.serve_device_of(people[args.acting_user])
            _print_where(stack, args, container_ids, tokens)
            threading.Thread(target=_take_orders, args=(stack,), daemon=True).start()
            try:
                _seed(stack, args, stop)
            except Exception as error:  # noqa: BLE001 -- a half-seeded stack is still of use
                print(f"warning: seeding stopped early: {error}", file=sys.stderr)
            stop.wait()
            print("Stopping ...")
    finally:
        issuer.close()


def _seed(stack: Stack, args: argparse.Namespace, stop: threading.Event) -> None:
    """Fill the mailbox and the calendars, and add both accounts once the
    acting user is set up."""
    print(f"Delivering the test corpus to {args.to} ...")
    corpus = load_corpus()
    for _name, message in corpus:
        stack.deliver(message, args.to)
    print(f"Delivered {len(corpus)} messages.")

    radicale_host = stack.radicale.get_container_host_ip()
    radicale_port = int(stack.radicale.get_exposed_port(RADICALE_PORT))

    # Mail goes to Dovecot and the collections go to Radicale, so the two
    # slowest parts of a --large run overlap instead of adding up.
    dav_seeding: threading.Thread | None = None
    if args.large:
        def _seed_dav() -> None:
            # Never fatal: a stack that has already spent minutes filling a
            # mailbox is not torn down because one collection write failed.
            print("Seeding the large calendar set and address book on Radicale ...")
            try:
                print(seed_calendars(radicale_host, radicale_port, username=DEFAULT_DAV_USER))
                print(seed_contacts(radicale_host, radicale_port, username=DEFAULT_DAV_USER))
            except Exception as exc:  # noqa: BLE001 -- reported, never fatal
                print(f"warning: large DAV seeding stopped early: {exc!r}", file=sys.stderr)

        dav_seeding = threading.Thread(target=_seed_dav, daemon=True)
        dav_seeding.start()
        print("Seeding the large mail corpus over IMAP ...")
        written = seed_mail(
            stack.dovecot.get_container_host_ip(),
            int(stack.dovecot.get_exposed_port(DOVECOT_IMAP_PORT)), mailbox=args.to,
        )
        print(f"Appended {sum(written.values())} messages: {written}")

    print(f"Waiting for the set-up of {args.acting_user} ...")
    while (user_id := stack.set_up_user(USERS[args.acting_user][0])) is None:
        if stop.wait(1):
            return
    print("Adding the mail account ...")
    stack.with_keys(lambda keys, _: _add_mailbox(stack, keys, user_id, args.to))
    print("Seeding calendars and an address book on Radicale ...")
    seed_calendar(radicale_host, radicale_port, DEFAULT_DAV_USER, attendee=args.to)
    seeded_at = time.time()
    if dav_seeding is not None:
        print("Waiting for the large calendar and contact seeding to finish ...")
        dav_seeding.join()
    print("Adding the calendar account ...")
    stack.with_keys(lambda keys, _: _add_calendars(stack, keys, user_id, args.to))
    # After the link, so the invitation mail meets the state a person's
    # mailbox is in when an invitation arrives.
    stack.deliver(invitation_message(args.to), args.to, sender="dana.whitfield@example.org")
    print("Delivered an invitation mail.")
    due = time.gmtime(seeded_at + (SOON_START - SOON_REMINDER).total_seconds())
    print(f"Ready. The first reminder is due at {time.strftime('%H:%M:%S UTC', due)}.")


async def _add_mailbox(stack: Stack, keys: KeyService, owner: uuid.UUID, address: str) -> None:
    """The mail account, written as the server writes it: whoever set
    themselves up holds the only device a request could come from."""
    set_key_service(keys)
    async with stack.database() as db, db.session() as session:
        await create_mail_account(
            session, owner=owner, name=address, imap_host=DOVECOT_ALIAS,
            imap_port=DOVECOT_IMAP_PORT, imap_user=address, imap_password=DOVECOT_PASSWORD,
            smtp_host=MAILPIT_ALIAS, smtp_port=MAILPIT_SMTP_PORT, smtp_user=address,
            smtp_password="unused",  # noqa: S106
        )


async def _add_calendars(stack: Stack, keys: KeyService, owner: uuid.UUID, address: str) -> None:
    """The calendar account, and its Personal calendar linked to the mailbox's
    address, so that an invitation in it is the person's to answer."""
    new = await keys.new_account(owner, uuid.uuid4(), dav=True)
    async with stack.database() as db:
        async with db.session() as session:
            with new.unsealed():
                await create_dav_account(
                    session, new, owner=owner, name=owned_account_name(owner, DEFAULT_DAV_USER),
                    url=f"http://{RADICALE_ALIAS}:{RADICALE_PORT}/", username=DEFAULT_DAV_USER,
                    password="unused",  # noqa: S106
                )
            await set_dav_account_owner(session, new.account_id, owner)
        for _ in range(_CALENDAR_WITHIN_S):
            async with db.session() as session:
                with new.unsealed():
                    calendars = await session.scalars(
                        select(DavCollection).where(DavCollection.account_id == new.account_id)
                    )
                    personal = next((c for c in calendars if c.display_name == "Personal"), None)
                if personal is not None:
                    identity = await session.scalar(
                        select(Identity.id).where(Identity.user_id == owner, Identity.is_default)
                    )
                    session.add(CalendarPrefs(
                        collection_id=personal.id, user_id=owner, identity_id=identity,
                    ))
                    return
            await asyncio.sleep(1)
    print("warning: the Personal calendar has not synced; not linked.", file=sys.stderr)


def _print_where(
    stack: Stack, args: argparse.Namespace, container_ids: dict[str, str],
    tokens: dict[str, str],
) -> None:
    """Everything somebody needs to use the stack."""
    dovecot_host = stack.dovecot.get_container_host_ip()
    lmtp_port = stack.dovecot.get_exposed_port(DOVECOT_LMTP_PORT)
    radicale_host = stack.radicale.get_container_host_ip()
    radicale_port = stack.radicale.get_exposed_port(RADICALE_PORT)
    print()
    print(f"MailVerdict:  {stack.server.url} (acting as {args.acting_user})")
    print(f"Issuer:       {stack.issuer.issuer} (a phone's sign-in page offers both users)")
    print(f"Mailpit:      {stack.mailpit_url}")
    print(f"Calendar:     {DEFAULT_DAV_USER!r}'s Personal and Work calendars and Contacts "
          "address book")
    how = (
        "done, a request without a token is let in" if args.set_up
        else "yours: open the stack in a browser, or sign a phone app in"
    )
    print(f"Set-up:       {how}")
    print(f"Features:     {'none' if args.without_features else 'as this build carries'}")
    print(f"Seeding:      LMTP {dovecot_host}:{lmtp_port}, "
          f"Radicale {radicale_host}:{radicale_port} (scripts/seed_dev.py --lmtp-port "
          f"{lmtp_port} --radicale-port {radicale_port})")
    print(f"Server log:   {stack.server.log}")
    for name, container_id in container_ids.items():
        print(f"Container:    {name} {container_id[:12]}")
    print()
    for name, token in tokens.items():
        print(f"Token ({name}): {token}")
    print()
    print("Enter restart, lock, unlock or report. Ctrl-C, or a `kill` of this process, stops "
          "the stack and removes its containers.")


def _take_orders(stack: Stack) -> None:
    """Restart, lock and unlock on request, for as long as there is input."""
    orders = {
        "restart": stack.restart_everything, "lock": stack.lock_everybody,
        "unlock": stack.unlock_everybody,
        "report": lambda: print(stack.report()),
    }
    for line in sys.stdin:
        if (order := orders.get(line.strip())) is None:
            print(f"one of: {', '.join(orders)}")
            continue
        try:
            order()
            print(f"{line.strip()}: done")
        except Exception as error:  # noqa: BLE001 -- the stack stays up for another try
            print(f"{line.strip()} failed: {error}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
