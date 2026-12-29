"""Somebody with a phone, at an installed server that made its own certificate."""

from __future__ import annotations

import asyncio
import os
import subprocess
import uuid
from pathlib import Path

import httpx

import docker
from tests.helpers.devices import Phone
from tests.setup.auth import TestIssuer, bearer
from tests.setup.containers import DOVECOT_IMAP_PORT, DOVECOT_PASSWORD
from tests.setup.mail_delivery import build_eml, deliver_message
from tests.setup.waiting import wait_for

ROOT = Path(__file__).parents[2]
_WITHIN_S = 240


def run(*command: str, stdin: bytes | None = None, timeout_s: float = 600) -> bytes:
    """One command; its output, or a failure that says what it said."""
    # The session's own settings would win over the install's environment file.
    environment = {k: v for k, v in os.environ.items() if not k.startswith("MAIL_VERDICT_")}
    done = subprocess.run(
        command, input=stdin, capture_output=True, timeout=timeout_s, env=environment,
    )
    if done.returncode:
        raise AssertionError(
            f"{' '.join(command)[:300]} ended with {done.returncode}:\n"
            f"{done.stderr.decode()[-3000:]}"
        )
    return done.stdout


def server_image() -> str:
    """The server's production image, built unless a finished one is named."""
    if given := os.environ.get("MAIL_VERDICT_TEST_SERVER_IMAGE"):
        return given
    tag = "mail-verdict:install-test"
    run("docker", "build", "-q", "--target", "prod", "-f", str(ROOT / "docker/Dockerfile"),
        "-t", tag, str(ROOT), timeout_s=1800)
    return tag


def next_release(image: str) -> str:
    """The same image under another tag, which is what a release looks like to
    whatever runs it."""
    name = f"{image.rpartition(':')[0]}:next-release"
    docker.from_env().images.get(image).tag(name)
    return name


class _PhoneAtOwnCertificate(Phone):
    verify = False


class Visitor:
    """A person, their phone, and one mailbox of theirs."""

    def __init__(self, url: str, issuer: TestIssuer, subject: str) -> None:
        """
        Args:
            url: The installed server
            issuer: Who signs their token
            subject: Who they are there
        """
        self.address = f"{subject}@test.local"
        self.phone = _PhoneAtOwnCertificate(url, issuer.mint(subject, expires_in=24 * 3600))
        self.account = ""

    def go_to(self, url: str) -> None:
        """The same phone at another server."""
        self.phone.url = url

    def get(self, path: str) -> httpx.Response:
        """One request, as the phone sends it."""
        return self._request("GET", path)

    def _request(self, method: str, path: str, body: object = None) -> httpx.Response:
        return httpx.request(
            method, f"{self.phone.url}{path}", json=body, verify=False, timeout=60,
            headers={**bearer(self.phone.token), **self.phone.headers},
        )

    def wait_up(self) -> None:
        """Until the server is ready."""
        def ready() -> bool:
            try:
                answer = httpx.get(f"{self.phone.url}/api/health", verify=False, timeout=5)
            except httpx.HTTPError:
                return False
            return answer.status_code == 200

        wait_for(ready, timeout_s=_WITHIN_S, interval_s=1, description="the server is ready")

    def set_up(self) -> None:
        """First sign-in: keys, and this phone as the first way in."""
        known = self.get("/api/me")
        assert known.status_code == 200, f"{known.status_code} {known.text}"
        reply = asyncio.run(self.phone.set_up())
        assert reply.status_code == 200, f"{reply.status_code} {reply.text}"

    def unlock(self) -> None:
        """What the phone does in the background after everything was down."""
        reply = asyncio.run(self.phone.unlock())
        assert reply.status_code == 200, f"{reply.status_code} {reply.text}"
        wait_for(
            lambda: self.get("/api/accounts").status_code == 200, timeout_s=60,
            description="the server answers with their content",
        )

    def add_mailbox(self, imap_host: str) -> None:
        """Their mail account."""
        made = self._request("POST", "/api/accounts", {
            "name": self.address, "imap_host": imap_host, "imap_port": DOVECOT_IMAP_PORT,
            "imap_user": self.address, "imap_password": DOVECOT_PASSWORD,
        })
        assert made.status_code == 201, f"{made.status_code} {made.text}"
        self.account = made.json()["id"]

    def gets_mail(self, subject: str, body: str, lmtp_port: int) -> None:
        """Somebody writes to them."""
        message = build_eml(
            sender="Bo Lind <bo@example.com>", recipient=self.address, subject=subject, body=body,
            message_id=f"<{uuid.uuid4()}@example.com>",
        )

        def delivered() -> bool:
            try:
                deliver_message(
                    message, "127.0.0.1", lmtp_port, sender="bo@example.com",
                    recipient=self.address,
                )
            except OSError:
                return False  # The mail server is starting.
            return True

        wait_for(delivered, timeout_s=120, interval_s=1, description="the mail server takes mail")

    def reads(self, subject: str) -> str:
        """The text of the mail with this subject, once it is in their list."""
        def listed() -> str | None:
            answer = self.get(f"/api/accounts/{self.account}/messages")
            if answer.status_code != 200:
                return None
            return next(
                (m["id"] for m in answer.json()["messages"] if m["subject"] == subject), None,
            )

        found = wait_for(
            listed, timeout_s=_WITHIN_S, interval_s=1, description=f"{subject!r} in the list",
        )
        opened = self.get(f"/api/messages/{found}")
        assert opened.status_code == 200, f"{opened.status_code} {opened.text}"
        return str(opened.json()["body_text"]).strip()
