"""
The server as a deployment runs it: `python -m mail_verdict`, a process of its
own with the processes it starts, against a database, a keeper and folders the
test hands it. Its log is a file.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

from tests.setup.auth import TestIssuer
from tests.setup.keeper import RunningKeeper

_STARTS_WITHIN_S = 60


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


class ServerProcess:
    """One server; `restart()` is a deployment, a crash or an update."""

    def __init__(
        self, folder: Path, database_url: str, keeper: RunningKeeper, issuer: TestIssuer,
    ) -> None:
        """
        Args:
            folder: Where its log, search files and temporary files go
            database_url: A database holding both services' tables
            keeper: The keeper it gets keys from
            issuer: Who signs the tokens it accepts
        """
        self.log = folder / "server.log"
        self.search_files = folder / "search"
        self.temporary = folder / "tmp"
        self.temporary.mkdir()
        port = _free_port()
        self.url = f"http://127.0.0.1:{port}"
        self._environment = {
            **os.environ, **issuer.environment(), **keeper.environment(),
            "MAIL_VERDICT_DATABASE_URL": database_url,
            "MAIL_VERDICT_SERVER_HOST": "127.0.0.1",
            "MAIL_VERDICT_SERVER_PORT": str(port),
            "MAIL_VERDICT_SERVER_LIVENESS_PORT": str(_free_port()),
            "MAIL_VERDICT_SERVER_LOG_LEVEL": "DEBUG",
            "MAIL_VERDICT_SEARCH_DIRECTORY": str(self.search_files),
            "MAIL_VERDICT_SECURITY_ENCRYPTION_KEY": "0" * 64,
            "MAIL_VERDICT_PUSH_RELAY_URLS": "",
            "PYTHON_DISABLE_REMOTE_DEBUG": "1",
            "TMPDIR": str(self.temporary),
        }
        self._process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        """Start it and wait until it answers."""
        with self.log.open("ab") as log:
            self._process = subprocess.Popen(
                [sys.executable, "-m", "mail_verdict"], env=self._environment,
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

    def _failure(self, what: str) -> str:
        return f"{what}:\n" + "\n".join(self.log.read_text().splitlines()[-40:])
