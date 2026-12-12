"""
What setup knows about mail providers: the help pages a setup card may link
to, and the servers a typed password may go to without asking.

The model names a help page by its key; the address shown on a card comes
from this table, never from the model, so a card drawn by the app can only
send the person to the provider's own page.

A password typed for an address goes, without asking, only to that
provider's own servers or to a server under the address's own domain, on
an encrypted port; anything else is a server the model named, and the
person confirms it before the password leaves (assistant/tools/setup.py).
A server name or calendar address is parsed here once, strictly, and the
result is what is checked, shown and handed to PostIMAP: a string two
parsers could read as different hosts is refused, not interpreted.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit


@dataclass(frozen=True)
class HelpLink:
    """A provider's own help page."""

    label: str
    url: str


HelpTopic = Literal[
    "gmail_app_password",
    "icloud_app_password",
    "gmx_imap",
    "gmx_app_password",
    "webde_imap",
    "webde_app_password",
    "nextcloud_app_password",
]

HELP_LINKS: dict[HelpTopic, HelpLink] = {
    "gmail_app_password": HelpLink(
        "Make a Google app password", "https://myaccount.google.com/apppasswords",
    ),
    "icloud_app_password": HelpLink(
        "How Apple app-specific passwords work", "https://support.apple.com/en-us/102654",
    ),
    "gmx_imap": HelpLink(
        "Allow POP3 and IMAP at GMX", "https://hilfe.gmx.net/pop-imap/einschalten.html",
    ),
    "gmx_app_password": HelpLink(
        "Make a GMX app password",
        "https://hilfe.gmx.net/sicherheit/2fa/anwendungsspezifisches-passwort.html",
    ),
    "webde_imap": HelpLink(
        "Allow POP3 and IMAP at WEB.DE", "https://hilfe.web.de/pop-imap/einschalten.html",
    ),
    "webde_app_password": HelpLink(
        "Make a WEB.DE app password",
        "https://hilfe.web.de/sicherheit/2fa/anwendungsspezifisches-passwort.html",
    ),
    "nextcloud_app_password": HelpLink(
        "Make a Nextcloud app password",
        "https://docs.nextcloud.com/server/latest/user_manual/en/session_management.html",
    ),
}


_GOOGLE_SERVERS = frozenset({"imap.gmail.com", "smtp.gmail.com"})

# The mail servers of the providers the setup prompt names, by the domains
# of their addresses.
_PROVIDER_SERVERS: tuple[tuple[frozenset[str], frozenset[str]], ...] = (
    (frozenset({"gmail.com", "googlemail.com"}), _GOOGLE_SERVERS),
    (frozenset({"icloud.com", "me.com", "mac.com"}),
     frozenset({"imap.mail.me.com", "smtp.mail.me.com"})),
    (frozenset({"gmx.de", "gmx.net", "gmx.at", "gmx.ch"}),
     frozenset({"imap.gmx.net", "mail.gmx.net"})),
    (frozenset({"web.de"}), frozenset({"imap.web.de", "smtp.web.de"})),
)


# The ports a password is sent to without asking: the encrypted ones, where
# PostIMAP speaks TLS from the start (993, 465) or upgrades to it (143, 587).
KNOWN_IMAP_PORTS = frozenset({993, 143})
KNOWN_SMTP_PORTS = frozenset({465, 587})

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"{_LABEL}(?:\.{_LABEL})*")
_IPV4 = re.compile(r"(?:(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])\.){3}"
                   r"(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])")

HOST_RULE = (
    "a plain server name such as imap.example.org: letters, digits, dots and hyphens only, an "
    "internationalised name in its xn-- form, without scheme, user name, port or path"
)
URL_RULE = (
    "a plain http or https address such as https://cloud.example.org/remote.php/dav/: a server "
    "name of letters, digits, dots and hyphens (an internationalised one in its xn-- form), an "
    "optional port, and no user name, password, backslash, space or control character"
)


def plain_host(raw: str) -> str:
    """
    A server name in the one form every reader of it agrees on: lower
    case, without a trailing dot. What it returns is what a password is
    sent to and what a card shows.

    Raises:
        ValueError: Anything but a plain host name (HOST_RULE), or a name
            whose last label is a number without being a dotted IPv4
            address, which URL parsers read as an address of their own
    """
    host = raw.lower().removesuffix(".")
    if not raw.isascii() or len(host) > 253 or not _HOST.fullmatch(host):
        raise ValueError(f"must be {HOST_RULE}")
    if host.rpartition(".")[2][0].isdigit() and not _IPV4.fullmatch(host):
        raise ValueError(f"must be {HOST_RULE}")
    return host


@dataclass(frozen=True)
class DavUrl:
    """A calendar server's address, parsed once.

    Attributes:
        url: The address rebuilt from the parts below: what PostIMAP is
            given and what the account stores
        scheme: `https` or `http`
        host: The server name, as plain_host() returns it
        port: The port, None for the scheme's own
    """

    url: str
    scheme: str
    host: str
    port: int | None


def parse_dav_url(raw: str) -> DavUrl:
    """
    A calendar server's address, checked part by part and rebuilt, so the
    host this server reads from it is the host PostIMAP connects to.

    Raises:
        ValueError: Anything but URL_RULE allows
    """
    if any(ch == "\\" or ch.isspace() or unicodedata.category(ch)[0] == "C" for ch in raw):
        raise ValueError(f"must be {URL_RULE}")
    parts = urlsplit(raw)
    if parts.scheme not in ("https", "http") or "@" in parts.netloc:
        raise ValueError(f"must be {URL_RULE}")
    host, colon, port_text = parts.netloc.rpartition(":")
    if not colon:
        host, port_text = parts.netloc, ""
    try:
        host = plain_host(host)
    except ValueError:
        raise ValueError(f"must be {URL_RULE}") from None
    port = int(port_text) if port_text.isdigit() and len(port_text) <= 5 else None
    if port_text and (port is None or not 0 < port < 65536):
        raise ValueError(f"must be {URL_RULE}")
    if port == (443 if parts.scheme == "https" else 80):
        port = None
    netloc = host if port is None else f"{host}:{port}"
    query = f"?{parts.query}" if parts.query else ""
    return DavUrl(f"{parts.scheme}://{netloc}{parts.path}{query}", parts.scheme, host, port)


# A Google app password as Google shows it: four groups of four letters with
# a space between them.
_SPACED_APP_PASSWORD = re.compile(r"[a-z]{4}( [a-z]{4}){3}")


def password_for_server(host: str, password: str) -> str:
    """
    A password as the server it goes to wants it. Google shows an app
    password in four spaced groups and a copy carries the spaces, which
    not every Google sign-in accepts; the letters alone always work. Any
    other password is sent exactly as typed.
    """
    if _bare(host) in _GOOGLE_SERVERS and _SPACED_APP_PASSWORD.fullmatch(password):
        return password.replace(" ", "")
    return password


def _bare(name: str) -> str:
    return name.strip().lower().rstrip(".")


def server_known_for(address: str, host: str) -> bool:
    """
    Whether a password for `address` may go to `host` without asking.

    Args:
        address: A mail address, or a sign-in name of that shape
        host: A server name

    Returns:
        True for the address's provider's own server, or a server that is
        the address's domain or under it
    """
    domain = _bare(address.rpartition("@")[2]) if "@" in address else ""
    host = _bare(host)
    if "." not in domain or not host:
        return False
    if host == domain or host.endswith(f".{domain}"):
        return True
    return any(domain in domains and host in hosts for domains, hosts in _PROVIDER_SERVERS)
