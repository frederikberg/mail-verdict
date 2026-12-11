"""
What setup knows about mail providers: the help pages a setup card may link
to, and the servers a typed password may go to without asking.

The model names a help page by its key; the address shown on a card comes
from this table, never from the model, so a card drawn by the app can only
send the person to the provider's own page.

A password typed for an address goes, without asking, only to that
provider's own servers or to a server under the address's own domain;
anything else is a server the model named, and the person confirms it
before the password leaves (assistant/tools/setup.py).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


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


# The mail servers of the providers the setup prompt names, by the domains
# of their addresses.
_PROVIDER_SERVERS: tuple[tuple[frozenset[str], frozenset[str]], ...] = (
    (frozenset({"gmail.com", "googlemail.com"}),
     frozenset({"imap.gmail.com", "smtp.gmail.com"})),
    (frozenset({"icloud.com", "me.com", "mac.com"}),
     frozenset({"imap.mail.me.com", "smtp.mail.me.com"})),
    (frozenset({"gmx.de", "gmx.net", "gmx.at", "gmx.ch"}),
     frozenset({"imap.gmx.net", "mail.gmx.net"})),
    (frozenset({"web.de"}), frozenset({"imap.web.de", "smtp.web.de"})),
)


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
