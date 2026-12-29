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

Both users have keys and are unlocked. Enter `restart` to restart the server,
PostIMAP and the keeper one after the other, as an update does: nobody has to
unlock again. `lock` is a power cut: every key is gone and requests answer 423
until `unlock`.

Teardown verifies its own work: every container this run started is
checked again, by ID, against the container runtime after the exit stack
has unwound, and force-removed if it is somehow still there. A run that
cannot confirm every container gone says so and exits non-zero instead of
printing "stopped" -- a stop that leaves a container running is not a
successful stop.
"""

from __future__ import annotations

import argparse
import os
import secrets
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import FrameType

import httpx
from testcontainers.core.container import DockerContainer

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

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
    DOVECOT_IMAP_PORT,
    DOVECOT_LMTP_PORT,
    RADICALE_PORT,
)
from tests.setup.mail_delivery import load_corpus  # noqa: E402
from tests.setup.runtime import bootstrap_container_runtime  # noqa: E402
from tests.setup.stack import Person, Stack, running_stack  # noqa: E402

# The longest the server accepts (auth.max_token_lifetime_seconds).
_TOKEN_LIFETIME_S = 24 * 3600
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


def _link_personal_calendar(api: httpx.Client, account_id: str, address: str) -> None:
    """Give the mailbox an identity and link the Personal calendar to it, so
    an invitation in it is the person's to answer. A Personal calendar not
    synced yet is reported, not waited for: the stack is usable without it."""
    calendars = api.get("/api/calendars")
    calendars.raise_for_status()
    calendar = next((c for c in calendars.json() if c["display_name"] == "Personal"), None)
    if calendar is None:
        print("warning: the Personal calendar has not synced; not linked.", file=sys.stderr)
        return
    identities = api.get("/api/identities").json()
    identity = next((i for i in identities if i["address"] == address), None)
    if identity is None:
        resp = api.post("/api/identities", json={"account_id": account_id, "address": address})
        resp.raise_for_status()
        identity = resp.json()
    resp = api.patch(f"/api/calendars/{calendar['id']}", json={"identity_id": identity["id"]})
    resp.raise_for_status()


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
            people = {
                label: stack.person(subject, email=email, name=name)
                for label, (subject, email, name) in USERS.items()
            }
            person = people[args.acting_user]
            try:
                reminder_at = _seed(stack, person, args)
            except Exception as error:  # noqa: BLE001 -- a half-seeded stack is still of use
                print(f"warning: seeding stopped early: {error}", file=sys.stderr)
                reminder_at = "unknown"
            _print_where(stack, args, container_ids, tokens, reminder_at)
            threading.Thread(
                target=_take_orders, args=(stack, list(people.values())), daemon=True,
            ).start()
            stop.wait()
            print("Stopping ...")
    finally:
        issuer.close()


def _seed(stack: Stack, person: Person, args: argparse.Namespace) -> str:
    """Fill the mailbox and the calendars and add both accounts as `person`.

    Returns:
        When the first reminder is due
    """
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

    print("Adding the mail account ...")
    account = person.add_mailbox(args.to)
    print("Seeding calendars and an address book on Radicale ...")
    seed_calendar(radicale_host, radicale_port, DEFAULT_DAV_USER, attendee=args.to)
    seeded_at = time.time()
    if dav_seeding is not None:
        print("Waiting for the large calendar and contact seeding to finish ...")
        dav_seeding.join()
    print("Adding the calendar account ...")
    person.add_calendars(DEFAULT_DAV_USER)
    _link_personal_calendar(person.client, account["id"], args.to)
    # After the link, so the invitation mail meets the state a person's
    # mailbox is in when an invitation arrives.
    stack.deliver(invitation_message(args.to), args.to, sender="dana.whitfield@example.org")
    print("Delivered an invitation mail.")
    return time.strftime(
        "%H:%M:%S UTC", time.gmtime(seeded_at + (SOON_START - SOON_REMINDER).total_seconds()),
    )


def _print_where(
    stack: Stack, args: argparse.Namespace, container_ids: dict[str, str],
    tokens: dict[str, str], reminder_at: str,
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
          f"address book; the first reminder is due at {reminder_at}")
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


def _take_orders(stack: Stack, people: list[Person]) -> None:
    """Restart, lock and unlock on request, for as long as there is input."""
    def unlock() -> None:
        for person in people:
            person.unlock()

    orders = {
        "restart": stack.restart_everything, "lock": stack.lock_everybody, "unlock": unlock,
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
