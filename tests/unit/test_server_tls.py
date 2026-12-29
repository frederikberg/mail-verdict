"""The server's own TLS: what a proxy that connects to it is shown."""

from __future__ import annotations

import asyncio
import ssl
import subprocess
import sys
from pathlib import Path

import pytest

from mail_verdict.core.tls import reload_if_changed, self_signed, server_context


async def _shown_by(context: ssl.SSLContext) -> bytes:
    """The certificate a new connection gets, taken unchecked."""
    async def close(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    unchecked = ssl.create_default_context()
    unchecked.check_hostname, unchecked.verify_mode = False, ssl.CERT_NONE
    async with await asyncio.start_server(close, "127.0.0.1", 0, ssl=context) as server:
        port = server.sockets[0].getsockname()[1]
        _, writer = await asyncio.open_connection("127.0.0.1", port, ssl=unchecked)
        shown: bytes = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
        writer.close()
    return shown


def _der(pem: bytes) -> bytes:
    start = pem.index(b"-----BEGIN CERTIFICATE")
    return ssl.PEM_cert_to_DER_cert(pem[start:].decode())


@pytest.mark.asyncio
async def test_a_renewed_certificate_is_shown_without_a_restart(tmp_path: Path) -> None:
    certificate, key = tmp_path / "tls.crt", tmp_path / "tls.key"
    first, second = self_signed(), self_signed()
    certificate.write_bytes(first)
    key.write_bytes(first)
    context = server_context(str(certificate), str(key))
    assert await _shown_by(context) == _der(first)

    certificate.write_bytes(second)
    assert reload_if_changed(context, certificate, key, first) == first
    assert await _shown_by(context) == _der(first), "half a renewal must not break the port"

    key.write_bytes(second)
    assert reload_if_changed(context, certificate, key, first) == second
    assert await _shown_by(context) == _der(second)


def test_a_server_without_a_certificate_makes_its_own_in_a_locked_down_process() -> None:
    # As it starts in the image: not dumpable, which also changes who may open
    # what lies under /proc/self.
    done = subprocess.run(
        [sys.executable, "-c",
         "from mail_verdict_keeper.memory import harden; harden()\n"
         "from mail_verdict.core.tls import server_context\n"
         "server_context('', '')"],
        env={"PYTHON_DISABLE_REMOTE_DEBUG": "1"}, capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stderr
