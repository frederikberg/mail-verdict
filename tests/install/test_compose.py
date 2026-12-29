"""An install from compose.yaml, with the commands docs/operating.md gives."""

from __future__ import annotations

import json
import secrets
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

import docker
from tests.install.conftest import REPORTS
from tests.install.visitor import ROOT, Visitor, next_release, run, server_image
from tests.setup.auth import AUDIENCE, OWNER_SUBJECT, TestIssuer
from tests.setup.built_images import keeper_image, postimap_image
from tests.setup.containers import DOVECOT_LMTP_PORT, DOVECOT_PASSWORD
from tests.setup.images import DOVECOT_IMAGE
from tests.setup.runtime import digest_log, free_port

PROJECT = "mail-verdict-install-test"


class Install:
    """The compose project, with its images and a mail world of the test's."""

    def __init__(self, folder: Path, issuer: TestIssuer) -> None:
        """Nothing runs yet; `folder` gets the environment and override files."""
        self._folder = folder
        port, self.lmtp_port = free_port(), free_port()
        self.url = f"https://127.0.0.1:{port}"
        jwks = folder / "jwks"
        jwks.write_text(httpx.get(issuer.jwks_url).text)
        self.environment = folder / "prod.env"
        self.environment.write_text("".join(f"{name}={value}\n" for name, value in {
            "POSTGRES_PASSWORD": secrets.token_hex(32),
            "APP_DB_PASSWORD": secrets.token_hex(32),
            "ENCRYPTION_KEY": secrets.token_hex(32),
            "MAIL_VERDICT_LISTEN": f"127.0.0.1:{port}",
            "MAIL_VERDICT_AUTH_ISSUER": issuer.issuer,
            "MAIL_VERDICT_AUTH_JWKS_URL": "http://issuer:8000/jwks",
            "MAIL_VERDICT_AUTH_AUDIENCES": AUDIENCE,
            "MAIL_VERDICT_AUTH_OWNER_SUBJECTS": OWNER_SUBJECT,
        }.items()))
        self._keeper = keeper_image()
        self._others = {
            "dovecot": {
                "image": DOVECOT_IMAGE, "environment": {"USER_PASSWORD": DOVECOT_PASSWORD},
                "ports": [f"127.0.0.1:{self.lmtp_port}:{DOVECOT_LMTP_PORT}"],
            },
            "issuer": {
                "image": self._keeper, "volumes": [f"{jwks}:/served/jwks:ro"],
                "command": ["python", "-m", "http.server", "8000", "-d", "/served"],
            },
        }
        self.use(server_image(), self._keeper)

    def use(self, server: str, keeper: str) -> None:
        """Which images the next `up` runs, as an edited compose file would say."""
        images = {
            "app": server, "postimap": postimap_image(),
            **dict.fromkeys(("keeper", "keeper-spare", "keeper-handover", "keeper-secrets"),
                            keeper),
        }
        services: dict[str, dict[str, object]] = {
            name: {"image": image, "pull_policy": "never"} for name, image in images.items()
        }
        services["postimap"]["environment"] = {
            # The mail server here has a certificate it made itself.
            "POSTIMAP_IMAP_TLS_REJECT_UNAUTHORIZED": "false",
            "POSTIMAP_SYNC_INTERVAL_SECONDS": "5",
        }
        # Fixed names belong to the real install of this machine.
        named = ("app", "postimap", "postgres", "keeper", "keeper-spare")
        lines = json.dumps({"services": {**services, **self._others}}, indent=1)
        (self._folder / "images.json").write_text(lines)
        (self._folder / "names.yaml").write_text("services:\n" + "".join(
            f"  {name}:\n    container_name: !reset null\n" for name in named
        ))

    def compose(self, *arguments: str, stdin: bytes | None = None) -> bytes:
        """`docker compose --env-file .prod.env ...` as the documentation writes it."""
        files = [ROOT / "compose.yaml", self._folder / "images.json", self._folder / "names.yaml"]
        return run(
            "docker", "compose", "--project-name", PROJECT, "--env-file", str(self.environment),
            *(part for file in files for part in ("-f", str(file))), *arguments, stdin=stdin,
        )

    def container(self, service: str) -> docker.models.containers.Container:
        """The running container of a service."""
        name = self.compose("ps", "-q", service).decode().strip()
        return docker.from_env().containers.get(name)

    def lose_everything(self) -> None:
        """The machine is gone, with every volume. The mail server is somebody
        else's and stays."""
        for service in ("app", "postimap", "keeper", "keeper-spare", "keeper-secrets", "postgres"):
            self.compose("rm", "--stop", "--force", service)
        for volume in docker.from_env().volumes.list(
            filters={"label": f"com.docker.compose.project={PROJECT}"},
        ):
            volume.remove()

    def report(self) -> str:
        """What each service says about itself."""
        found = docker.from_env().containers.list(
            all=True, filters={"label": f"com.docker.compose.project={PROJECT}"},
        )
        return "\n\n".join(
            f"{c.name} is {c.status}\n{digest_log(c.logs(tail=200).decode('utf-8', 'replace'))}"
            for c in found
        )

    def keepers(self) -> dict[str, str]:
        """Which containers the two copies are, and since when each runs."""
        found = (self.container(name) for name in ("keeper", "keeper-spare"))
        return {str(c.id): c.attrs["State"]["StartedAt"] for c in found}


@pytest.fixture
def install(
    _container_runtime: None, auth_issuer: TestIssuer, tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Install]:
    """The project, removed with its volumes afterwards."""
    folder = tmp_path_factory.mktemp("install")
    folder.chmod(0o755)
    installed = Install(folder, auth_issuer)
    REPORTS.append(installed.report)
    try:
        yield installed
    finally:
        REPORTS.pop()
        installed.compose("down", "--volumes", "--timeout", "5")


@pytest.fixture
def ada(install: Install, auth_issuer: TestIssuer) -> Visitor:
    """The owner of a fresh install, set up, with a mail that was read."""
    person = Visitor(install.url, auth_issuer, OWNER_SUBJECT)
    install.compose("up", "-d")
    person.wait_up()
    person.set_up()
    person.gets_mail("Tulips on Friday", "They open at ten.", install.lmtp_port)
    person.add_mailbox("dovecot")
    assert person.reads("Tulips on Friday") == "They open at ten."
    return person


def update(install: Install) -> None:
    """The commands compose.yaml gives, but for the pull."""
    install.compose("up", "-d", "--no-deps", "keeper")
    install.compose("run", "--rm", "--no-deps", "keeper-handover")
    install.compose("up", "-d")


@pytest.mark.timeout(1500)
def test_no_release_locks_anybody(install: Install, ada: Visitor) -> None:
    app, keepers = install.container("app").id, install.keepers()
    install.use(next_release(server_image()), keeper_image())
    update(install)
    ada.wait_up()
    assert install.container("app").id != app
    assert install.keepers() == keepers, "a release of the app leaves the keeper alone"
    assert ada.reads("Tulips on Friday") == "They open at ten.", "without any device's part in it"

    install.use(next_release(server_image()), next_release(keeper_image()))
    update(install)
    assert not install.keepers().keys() & keepers.keys()
    # An app that starts now knows nobody's keys and gets them from the new copies.
    install.compose("restart", "app")
    ada.wait_up()
    assert ada.reads("Tulips on Friday") == "They open at ten."


@pytest.mark.timeout(1500)
def test_a_backup_restored_into_a_fresh_install_is_opened_by_a_device(
    install: Install, ada: Visitor,
) -> None:
    backup = install.compose(
        "exec", "-T", "postgres", "pg_dump", "-U", "postimap", "-d", "mail_verdict", "-Fc",
    )
    install.lose_everything()
    install.compose("up", "-d", "--wait", "postgres")
    install.compose(
        "exec", "-T", "postgres", "pg_restore", "-U", "postimap", "-d", "mail_verdict",
        "--exit-on-error", stdin=backup,
    )
    install.compose("up", "-d")
    ada.wait_up()
    assert ada.get("/api/accounts").status_code == 423, "nobody's key is in a backup"
    ada.unlock()
    assert ada.reads("Tulips on Friday") == "They open at ten."
    ada.gets_mail("Which gate?", "North or south?", install.lmtp_port)
    assert ada.reads("Which gate?") == "North or south?"
