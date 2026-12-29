"""
The server as a deployment runs it: `python -m mail_verdict`, a process of its
own with the processes it starts, against a database, a keeper and folders the
test hands it. Its log is a file.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path

import httpx

from tests.setup.auth import TestIssuer
from tests.setup.keeper import RunningKeeper
from tests.setup.runtime import digest_log, free_port

_STARTS_WITHIN_S = 120


class ServerProcess:
    """One server; `restart()` is a deployment, a crash or an update."""

    def __init__(
        self, folder: Path, database_url: str, keeper: RunningKeeper, issuer: TestIssuer, *,
        port: int = 0, acting_as: str = "", environment: Mapping[str, str] | None = None,
    ) -> None:
        """
        Args:
            folder: Where its log, search files and temporary files go
            database_url: A database holding both services' tables
            keeper: The keeper it gets keys from
            issuer: Who signs the tokens it accepts
            port: Where it listens; a free port when 0
            acting_as: The token of a request that brings none, for a browser
                (tests/setup/served_as.py). Without it such a request is refused
            environment: Variables that win over the ones set here
        """
        self.log = folder / "server.log"
        self.search_files = folder / "search"
        self.temporary = folder / "tmp"
        self.temporary.mkdir()
        port = port or free_port()
        self._module = "tests.setup.served_as" if acting_as else "mail_verdict"
        self.url = f"http://127.0.0.1:{port}"
        self._environment = {
            **os.environ, **issuer.environment(), **keeper.environment(),
            "MAIL_VERDICT_DATABASE_URL": database_url,
            "MAIL_VERDICT_SERVER_HOST": "127.0.0.1",
            "MAIL_VERDICT_SERVER_PORT": str(port),
            "MAIL_VERDICT_SERVER_LIVENESS_PORT": str(free_port()),
            "MAIL_VERDICT_SERVER_LOG_LEVEL": "DEBUG",
            "MAIL_VERDICT_SEARCH_DIRECTORY": str(self.search_files),
            "MAIL_VERDICT_SECURITY_ENCRYPTION_KEY": "0" * 64,
            "MAIL_VERDICT_PUSH_RELAY_URLS": "",
            "PYTHON_DISABLE_REMOTE_DEBUG": "1",
            "TMPDIR": str(self.temporary),
            # The process starts in its own folder and still has the test tree.
            "PYTHONPATH": str(Path(__file__).parents[2]),
            "SERVED_AS_TOKEN": acting_as,
            **(environment or {}),
        }
        self._process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        """Start it and wait until it answers."""
        with self.log.open("ab") as log:
            self._process = subprocess.Popen(
                [sys.executable, "-m", self._module], env=self._environment,
                cwd=self.temporary, stdout=log, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
        until = time.monotonic() + _STARTS_WITHIN_S
        while True:
            assert self._process.poll() is None, self._failure("it ended")
            assert time.monotonic() < until, self._failure("it does not become ready")
            try:
                if httpx.get(f"{self.url}/api/health", timeout=2).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.2)

    def stop(self, how: signal.Signals = signal.SIGTERM) -> None:
        """End it: SIGTERM as a rollout does, SIGKILL as a crash does."""
        if self._process is not None:
            self._process.send_signal(how)
            self._process.wait(timeout=60)
            self._process = None

    def restart(self, how: signal.Signals = signal.SIGTERM) -> None:
        """End it and start it again."""
        self.stop(how)
        self.start()

    @property
    def runs(self) -> bool:
        """Whether its process is there."""
        return self._process is not None and self._process.poll() is None

    def last_words(self) -> str:
        """What its log ends on."""
        return digest_log(self.log.read_text()) if self.log.exists() else ""

    def _failure(self, what: str) -> str:
        try:
            health = httpx.get(f"{self.url}/api/health", timeout=2).text
        except httpx.HTTPError as error:
            health = repr(error)
        return f"the server at {self.url}: {what}. /api/health: {health}\n{self.last_words()}"
