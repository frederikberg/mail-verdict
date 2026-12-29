"""
TLS of the server's own port.

A proxy in front ends the browser's TLS, and what it hands on -- mail, cookies,
sign-in tokens -- crosses the network once more. So this server speaks TLS too:
with the certificate of `server.tls_certificate`, which a proxy can check, or
without one with a certificate it makes at every start. The second hides the
traffic from whoever listens, not from whoever can take the server's place.
"""

from __future__ import annotations

import logging
import os
import ssl
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Thread

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

logger = logging.getLogger(__name__)

_LOOK_EVERY_SECONDS = 60.0
_OWN_CERTIFICATE_LASTS = timedelta(days=3650)


def server_context(certificate: str, key: str) -> ssl.SSLContext:
    """
    The context the server listens with.

    Args:
        certificate: PEM file with the certificate chain; empty for one of the
            server's own
        key: PEM file with its key; empty likewise
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    if not certificate:
        _load_own(context)
        return context
    context.load_cert_chain(certificate, key)
    Thread(
        target=_follow, args=(context, Path(certificate), Path(key)), daemon=True,
        name="tls-certificate",
    ).start()
    return context


def reload_if_changed(
    context: ssl.SSLContext, certificate: Path, key: Path, loaded: bytes,
) -> bytes:
    """
    Take a renewed certificate over for new connections.

    Args:
        context: The context in use
        certificate, key: The files
        loaded: The certificate file's content that is in use

    Returns:
        The content in use now; a pair that does not fit, as in the middle of
        being replaced, is left for the next look
    """
    try:
        found = certificate.read_bytes()
        if found == loaded:
            return loaded
        # Tried on a context of its own first: a failed load leaves the one in
        # use with half of the new pair.
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(certificate, key)
        context.load_cert_chain(certificate, key)
    except (OSError, ssl.SSLError):
        logger.warning("The server's certificate files cannot be used; the one loaded stays")
        return loaded
    logger.info("Took over a renewed server certificate")
    return found


def _follow(context: ssl.SSLContext, certificate: Path, key: Path) -> None:
    loaded = certificate.read_bytes()
    while True:
        time.sleep(_LOOK_EVERY_SECONDS)
        loaded = reload_if_changed(context, certificate, key, loaded)


def self_signed() -> bytes:
    """A new key and a certificate it signs itself, as PEM."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "mail-verdict")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + _OWN_CERTIFICATE_LASTS)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("mail-verdict")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ) + certificate.public_bytes(serialization.Encoding.PEM)


def _load_own(context: ssl.SSLContext) -> None:
    pem = self_signed()
    # `ssl` reads files only; this one exists in memory and has no name.
    memory = os.memfd_create("tls")
    try:
        os.write(memory, pem)
        context.load_cert_chain(f"/proc/self/fd/{memory}")
    finally:
        os.close(memory)
