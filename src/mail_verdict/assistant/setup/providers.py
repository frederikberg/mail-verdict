"""
The provider help pages a setup card may link to.

The model names one of these by its key; the address shown on a card comes
from this table, never from the model, so a card drawn by the app can only
send the person to the provider's own page.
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
