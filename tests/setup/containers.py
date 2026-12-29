"""
Session-scoped container fixtures for the pg and e2e test layers, built on
top of plain functions (build_*_container, wait_for_*_ready) that carry no
pytest dependency -- scripts/devstack.py calls those same functions
directly to bring up an equivalent, ephemeral world outside pytest.

All containers share one testcontainers Network so PostIMAP can reach
Postgres, Dovecot, and Mailpit by hostname the way it would in compose or
a Kubernetes Pod -- never by a host-mapped port.

Every build_*_container function labels its container with
tests.setup.runtime.owner_labels() -- see that module for why (Ryuk is
disabled here, so nothing else would ever find one of these again if the
process that started it got killed rather than exiting cleanly).
"""

from __future__ import annotations

import socket
import time
from collections.abc import Iterator

import httpx
import pytest
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network

from tests.setup.built_images import postimap_image
from tests.setup.images import (
    DOVECOT_IMAGE,
    MAILPIT_IMAGE,
    POSTGRES_IMAGE,
    RADICALE_IMAGE,
)
from tests.setup.keeper import KEEPER_ALIAS, KEEPER_PORT, KEEPER_SECRETS, RunningKeeper
from tests.setup.runtime import bootstrap_container_runtime, last_words, owner_labels

POSTGRES_ALIAS = "postgres"
POSTGRES_DB = "postimap"
POSTGRES_USER = "postimap"
POSTGRES_PASSWORD = "postimap-test"  # noqa: S105 -- throwaway, container-local only

POSTIMAP_HEALTH_PORT = 8090
POSTIMAP_READY_TIMEOUT_S = 60
# PostIMAP backfills a newly discovered folder on its periodic sync, 60 s by default;
# a short interval keeps tests that wait for a folder's first sync from idling on it.
POSTIMAP_SYNC_INTERVAL_S = 5

# Any username authenticates against this one shared password and gets its
# mailbox created on first login -- there is no account-provisioning API on
# this image, matching scripts/seed_dev.py's development-stack setup.
DOVECOT_ALIAS = "dovecot"
DOVECOT_IMAP_PORT = 31143
DOVECOT_LMTP_PORT = 31024
# SMTP submission: STARTTLS with the same self-signed certificate, signing in
# against DOVECOT_PASSWORD -- the one SMTP server here that refuses a wrong
# password (Mailpit accepts any). Reached on the network only.
DOVECOT_SUBMISSION_PORT = 31587
DOVECOT_PASSWORD = "e2e-test-password"  # noqa: S105 -- throwaway, container-local only
DOVECOT_READY_TIMEOUT_S = 60

MAILPIT_ALIAS = "mailpit"
MAILPIT_SMTP_PORT = 1025
MAILPIT_HTTP_PORT = 8025
MAILPIT_READY_TIMEOUT_S = 60

# CalDAV/CardDAV server for calendar and contact tests. Its default
# auth.type = none accepts any Basic auth and auto-creates the principal
# (and therefore an isolated set of collections) on first request -- a
# unique username is all the isolation a test needs, the same role a
# unique mailbox plays on the IMAP side. No env vars needed; this matches
# how PostIMAP's own test suite runs the same image.
RADICALE_ALIAS = "radicale"
RADICALE_PORT = 5232
RADICALE_READY_TIMEOUT_S = 30


def _wait_for_http_ready(
    container: DockerContainer, port: int, path: str, timeout_s: float, what: str,
    ready: int = 200,
) -> None:
    """Poll a container's HTTP endpoint until it answers `ready` or the
    timeout expires; the error carries its last answer and its log."""
    deadline = time.monotonic() + timeout_s
    said = "nothing"
    while time.monotonic() < deadline:
        try:
            host = container.get_container_host_ip()
            url = f"http://{host}:{container.get_exposed_port(port)}{path}"
            resp = httpx.get(url, timeout=2.0)
            if resp.status_code == ready:
                return
            said = f"{resp.status_code} {resp.text}"
        except (httpx.HTTPError, ConnectionError) as exc:
            said = repr(exc)
        time.sleep(0.2)
    raise TimeoutError(
        f"{what} did not become ready within {timeout_s}s, {path} answers {said}\n"
        f"{last_words(container)}"
    )


def _wait_for_tcp_port(
    container: DockerContainer, port: int, timeout_s: float, what: str,
) -> None:
    """Poll a raw TCP port until a connection succeeds or the timeout expires.

    Used for containers (Dovecot) with no HTTP healthcheck to probe instead.
    """
    deadline = time.monotonic() + timeout_s
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            address = (
                container.get_container_host_ip(), int(container.get_exposed_port(port)),
            )
            with socket.create_connection(address, timeout=2.0):
                return
        except OSError as exc:
            last_error = exc
        time.sleep(0.2)
    raise TimeoutError(
        f"{what} did not become ready within {timeout_s}s: {last_error}\n{last_words(container)}"
    )


def build_postgres_container(network: Network) -> PostgresContainer:
    """A Postgres container, network-aliased as `postgres`, migrated by nothing yet."""
    return (
        PostgresContainer(
            POSTGRES_IMAGE, dbname=POSTGRES_DB,
            username=POSTGRES_USER, password=POSTGRES_PASSWORD,
        )
        .with_network(network)
        .with_network_aliases(POSTGRES_ALIAS)
        .with_kwargs(labels=owner_labels())
    )


def postimap_database_environment() -> dict[str, str]:
    """Where PostIMAP finds the database, as its environment."""
    return {
        "DB_PASSWORD": POSTGRES_PASSWORD,
        "POSTIMAP_DATABASE_HOST": POSTGRES_ALIAS,
        "POSTIMAP_DATABASE_PORT": "5432",
        "POSTIMAP_DATABASE_NAME": POSTGRES_DB,
        "POSTIMAP_DATABASE_USER": POSTGRES_USER,
    }


def build_postimap_container(network: Network, keeper: RunningKeeper) -> DockerContainer:
    """
    A PostIMAP container on the shared network, not yet started, that asks
    `keeper` for the keys of unlocked people.

    POSTIMAP_IMAP_TLS_REJECT_UNAUTHORIZED=false and its SMTP counterpart are
    set unconditionally: Dovecot presents a self-signed certificate, so any
    account created against it would otherwise sit in `error` forever, and
    a sign-in probe against its submission port would fail the certificate
    check (the same settings compose.dev.yaml carries on its postimap
    service, for the same reason). Harmless for a caller that never
    creates an account with real IMAP settings.
    """
    return (
        DockerContainer(postimap_image())
        .with_network(network)
        .with_envs(**postimap_database_environment())
        .with_env("POSTIMAP_IMAP_TLS_REJECT_UNAUTHORIZED", "false")
        .with_env("POSTIMAP_SMTP_TLS_REJECT_UNAUTHORIZED", "false")
        .with_env("POSTIMAP_SYNC_INTERVAL_SECONDS", str(POSTIMAP_SYNC_INTERVAL_S))
        # The mail server here files no copy of a sent mail by itself.
        .with_env("POSTIMAP_SYNC_SENT_COPY_WAIT_SECONDS", "1")
        .with_env("POSTIMAP_KEEPER_HOST", KEEPER_ALIAS)
        .with_env("POSTIMAP_KEEPER_PORT", str(KEEPER_PORT))
        .with_env("POSTIMAP_KEEPER_POLL_SECONDS", "1")
        .with_volume_mapping(str(keeper.secrets_dir / "sync"), f"{KEEPER_SECRETS}/sync", "ro")
        .with_exposed_ports(POSTIMAP_HEALTH_PORT)
        .with_kwargs(labels=owner_labels())
    )


def wait_postimap_ready(postimap: DockerContainer) -> None:
    """Until it has migrated the database and serves accounts."""
    _wait_for_http_ready(
        postimap, POSTIMAP_HEALTH_PORT, "/readyz", POSTIMAP_READY_TIMEOUT_S, "PostIMAP",
    )


def build_dovecot_container(network: Network) -> DockerContainer:
    """
    A throwaway Dovecot mail world, network-aliased as `dovecot`, not yet started.

    Any username authenticates against DOVECOT_PASSWORD and gets its
    mailbox created on first login. IMAP (31143) is plain, no TLS; LMTP
    (31024) speaks implicit TLS -- see tests/setup/mail_delivery.py.
    """
    return (
        DockerContainer(DOVECOT_IMAGE)
        .with_network(network)
        .with_network_aliases(DOVECOT_ALIAS)
        .with_env("USER_PASSWORD", DOVECOT_PASSWORD)
        .with_exposed_ports(DOVECOT_IMAP_PORT, DOVECOT_LMTP_PORT)
        .with_kwargs(labels=owner_labels())
    )


def wait_dovecot_ready(dovecot: DockerContainer) -> None:
    """Until it takes IMAP connections."""
    _wait_for_tcp_port(dovecot, DOVECOT_IMAP_PORT, DOVECOT_READY_TIMEOUT_S, "Dovecot")


def build_mailpit_container(network: Network) -> DockerContainer:
    """
    A Mailpit SMTP sink with an HTTP API, network-aliased as `mailpit`, not yet started.

    Accepts any SMTP AUTH so an account's smtp_user/smtp_password
    round-trips through a real exchange, and its HTTP API lets a caller
    assert on what was actually received rather than mocking the send.
    """
    return (
        DockerContainer(MAILPIT_IMAGE)
        .with_network(network)
        .with_network_aliases(MAILPIT_ALIAS)
        .with_env("MP_SMTP_AUTH_ACCEPT_ANY", "1")
        .with_env("MP_SMTP_AUTH_ALLOW_INSECURE", "1")
        .with_exposed_ports(MAILPIT_SMTP_PORT, MAILPIT_HTTP_PORT)
        .with_kwargs(labels=owner_labels())
    )


def wait_mailpit_ready(mailpit: DockerContainer) -> None:
    """Until it takes mail."""
    _wait_for_http_ready(
        mailpit, MAILPIT_HTTP_PORT, "/readyz", MAILPIT_READY_TIMEOUT_S, "Mailpit",
    )


def build_radicale_container(network: Network) -> DockerContainer:
    """A throwaway Radicale server, network-aliased as `radicale`, not yet started."""
    return (
        DockerContainer(RADICALE_IMAGE)
        .with_network(network)
        .with_network_aliases(RADICALE_ALIAS)
        .with_exposed_ports(RADICALE_PORT)
        .with_kwargs(labels=owner_labels())
    )


def wait_radicale_ready(radicale: DockerContainer) -> None:
    """Poll until Radicale answers -- "/" redirects to "/.web", so 302 is the ready signal
    rather than 200."""
    _wait_for_http_ready(
        radicale, RADICALE_PORT, "/", RADICALE_READY_TIMEOUT_S, "Radicale", ready=302,
    )


def postgres_url_for(postgres: PostgresContainer) -> str:
    """asyncpg-format connection URL for a started Postgres, from the host side."""
    host = postgres.get_container_host_ip()
    port = postgres.get_exposed_port(5432)
    return f"postgresql+asyncpg://{POSTGRES_USER}:{POSTGRES_PASSWORD}@{host}:{port}/{POSTGRES_DB}"


@pytest.fixture(scope="session")
def _container_runtime() -> None:
    """
    Bootstrap DOCKER_HOST once per test session before any container starts.

    Deliberately NOT autouse: this module is registered as a plugin at the
    root conftest (pytest_plugins must live there, not in tests/pg/), so it
    is visible to every test session including pure `pytest tests/unit/`
    runs. Every container fixture below depends on this explicitly instead,
    so a unit-only run never probes for a runtime it doesn't need.
    """
    bootstrap_container_runtime()


@pytest.fixture(scope="session")
def test_network(_container_runtime: None) -> Iterator[Network]:
    """A shared Docker network for all containers in this test session."""
    with Network() as network:
        yield network


@pytest.fixture(scope="session")
def postgres_container(test_network: Network) -> Iterator[PostgresContainer]:
    with build_postgres_container(test_network) as pg:
        yield pg


@pytest.fixture(scope="session")
def postimap_container(
    test_network: Network, postgres_container: PostgresContainer, keepers: RunningKeeper,
) -> Iterator[DockerContainer]:
    """
    Zero accounts configured at fixture-ready time (it needs no IMAP server
    to reach /readyz) -- the pg layer uses it exactly like that. The e2e
    and ui layers additionally depend on dovecot_container and
    mailpit_container to give the accounts they create somewhere real to
    sync against.
    """
    with build_postimap_container(test_network, keepers) as postimap:
        wait_postimap_ready(postimap)
        yield postimap


@pytest.fixture(scope="session")
def dovecot_container(test_network: Network) -> Iterator[DockerContainer]:
    with build_dovecot_container(test_network) as dovecot:
        wait_dovecot_ready(dovecot)
        yield dovecot


@pytest.fixture(scope="session")
def mailpit_container(test_network: Network) -> Iterator[DockerContainer]:
    with build_mailpit_container(test_network) as mailpit:
        wait_mailpit_ready(mailpit)
        yield mailpit


@pytest.fixture(scope="session")
def radicale_container(test_network: Network) -> Iterator[DockerContainer]:
    with build_radicale_container(test_network) as radicale:
        wait_radicale_ready(radicale)
        yield radicale


@pytest.fixture(scope="session")
def postgres_url(postgres_container: PostgresContainer) -> str:
    return postgres_url_for(postgres_container)


@pytest.fixture(scope="session")
def dovecot_endpoint(dovecot_container: DockerContainer) -> tuple[str, int, int]:
    """Host-mapped (host, imap_port, lmtp_port) for connecting to Dovecot from the test process."""
    host = dovecot_container.get_container_host_ip()
    imap_port = int(dovecot_container.get_exposed_port(DOVECOT_IMAP_PORT))
    lmtp_port = int(dovecot_container.get_exposed_port(DOVECOT_LMTP_PORT))
    return host, imap_port, lmtp_port


@pytest.fixture(scope="session")
def mailpit_http_url(mailpit_container: DockerContainer) -> str:
    """Host-mapped base URL for Mailpit's HTTP API."""
    host = mailpit_container.get_container_host_ip()
    port = int(mailpit_container.get_exposed_port(MAILPIT_HTTP_PORT))
    return f"http://{host}:{port}"


@pytest.fixture(scope="session")
def radicale_endpoint(radicale_container: DockerContainer) -> tuple[str, int]:
    """Host-mapped (host, port) for connecting to Radicale from the test process."""
    host = radicale_container.get_container_host_ip()
    port = int(radicale_container.get_exposed_port(RADICALE_PORT))
    return host, port
