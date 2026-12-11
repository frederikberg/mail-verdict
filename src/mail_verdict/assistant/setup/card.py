"""
The connection test card: what a sign-in test shows, built from what PostIMAP
reported.

PostIMAP reports a failed start as the error's own message in
`state_error`. For an IMAP server that refuses the sign-in that message is
ImapFlow's generic "Command failed", without the server's reason, so a
refused password, a password where an app password is needed and IMAP
switched off at the provider all read the same. A network failure names
its cause ("getaddrinfo ENOTFOUND <host>", "connect ECONNREFUSED ..."); a
DAV server that cannot be reached reads "fetch failed". `classify` maps
what can be told apart and leaves the rest to the model, which gets the
raw text with the reason.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from mail_verdict.api.assistant_schemas import (
    Chip,
    ConnectionFailure,
    ConnectionTestRow,
    ConnectionTestState,
)


@dataclass(frozen=True)
class Failure:
    """Why a sign-in did not work, for the card and the model."""

    reason: ConnectionFailure
    text: str
    server_said: str | None


_PATTERNS: tuple[tuple[tuple[str, ...], ConnectionFailure], ...] = (
    (("application-specific password", "app password", "apppassword"), "app_password_required"),
    (("imap access is disabled", "imap is disabled", "imap not enabled", "imap ist deaktiviert",
      "web login required", "log in via your web browser"), "imap_disabled"),
    (("enotfound", "eai_again", "getaddrinfo"), "host_not_found"),
    (("econnrefused", "econnreset", "fetch failed", "ehostunreach", "enetunreach"), "refused"),
    (("etimedout", "timed out", "timeout"), "timeout"),
    (("certificate", "self-signed", "self signed", "ssl", "tls", "eproto",
      "wrong version number"), "tls"),
    (("command failed", "authenticationfailed", "authentication failed", "invalid credentials",
      "login failed", "401", "unauthorized"), "auth"),
    (("current-user-principal",), "unsupported"),
)

_TEXTS: dict[ConnectionFailure, str] = {
    "auth": "The server refused the sign-in.",
    "app_password_required": "The provider wants an app password, not the account password.",
    "imap_disabled": "The provider has mail program access (IMAP) switched off.",
    "host_not_found": "The server {host} was not found.",
    "refused": "{host} could not be reached.",
    "tls": "The secure connection to {host} failed.",
    "timeout": "{host} did not answer in time.",
    "unsupported": "This address does not lead to a calendar and contacts server.",
    "other": "The sign-in did not work.",
}


def classify(server_said: str | None, host: str, *, timed_out: bool = False) -> Failure:
    """Why a sign-in failed, from PostIMAP's error text, or a timeout when
    nothing was reported in time."""
    if timed_out and not server_said:
        reason: ConnectionFailure = "timeout"
    else:
        lowered = (server_said or "").lower()
        reason = next(
            (found for needles, found in _PATTERNS if any(n in lowered for n in needles)),
            "other",
        )
    return Failure(reason=reason, text=_TEXTS[reason].format(host=host), server_said=server_said)


def _fields(
    state: ConnectionTestState, title: str, rows: list[ConnectionTestRow], *,
    account: Chip | None = None, folders: tuple[int | None, int | None] = (None, None),
) -> dict[str, Any]:
    lines = [title] + [f"{row.label}: {row.text}" for row in rows]
    return {
        "kind": "connection_test",
        "state": state,
        "title": title,
        "rows": [row.model_dump(mode="json") for row in rows],
        "account": account.model_dump(mode="json") if account else None,
        "folders_synced": folders[0],
        "folders_total": folders[1],
        "fallback_text": "\n".join(lines),
    }


_OUTGOING_UNCHECKED = "Checked when you send your first mail"


def mail_rows(
    imap_host: str, smtp_host: str | None, incoming: ConnectionTestRow | None = None,
) -> list[ConnectionTestRow]:
    """The incoming and outgoing rows of a mail account. Outgoing mail is
    never tried at setup: PostIMAP signs in to SMTP only when it sends."""
    rows = [
        incoming or ConnectionTestRow(
            id="incoming", label="Incoming mail", host=imap_host, status="pending",
            text="Signing in",
        ),
    ]
    if smtp_host:
        rows.append(ConnectionTestRow(
            id="outgoing", label="Outgoing mail", host=smtp_host, status="unchecked",
            text=_OUTGOING_UNCHECKED,
        ))
    return rows


def mail_running(title: str, imap_host: str, smtp_host: str | None) -> dict[str, Any]:
    """A mail sign-in test that has started."""
    return _fields("running", title, mail_rows(imap_host, smtp_host))


def mail_passed(
    title: str, imap_host: str, smtp_host: str | None, account: Chip,
    folders_found: int, folders: tuple[int | None, int | None],
) -> dict[str, Any]:
    """A mail sign-in that worked, with what was found."""
    incoming = ConnectionTestRow(
        id="incoming", label="Incoming mail", host=imap_host, status="ok", text="Signed in",
    )
    rows = mail_rows(imap_host, smtp_host, incoming)
    rows.append(ConnectionTestRow(
        id="folders", label="Folders", status="ok",
        text=f"{folders_found} folder{'s' if folders_found != 1 else ''} found",
    ))
    return _fields("passed", title, rows, account=account, folders=folders)


def mail_failed(
    title: str, imap_host: str, smtp_host: str | None, failure: Failure,
) -> dict[str, Any]:
    """A mail sign-in that did not work. Outgoing mail stays unchecked."""
    incoming = ConnectionTestRow(
        id="incoming", label="Incoming mail", host=imap_host, status="failed",
        text=failure.text, reason=failure.reason,
    )
    return _fields("failed", title, mail_rows(imap_host, smtp_host, incoming))


def dav_running(title: str, host: str) -> dict[str, Any]:
    """A calendar and contacts sign-in test that has started."""
    return _fields("running", title, [ConnectionTestRow(
        id="server", label="Calendars and contacts", host=host, status="pending",
        text="Signing in",
    )])


def dav_passed(
    title: str, host: str, account: Chip, calendars: int, addressbooks: int,
) -> dict[str, Any]:
    """A calendar and contacts sign-in that worked."""
    rows = [ConnectionTestRow(
        id="server", label="Calendars and contacts", host=host, status="ok", text="Signed in",
    )]
    if calendars or addressbooks:
        rows.append(ConnectionTestRow(
            id="folders", label="Found", status="ok",
            text=(
                f"{calendars} calendar{'s' if calendars != 1 else ''} and "
                f"{addressbooks} address book{'s' if addressbooks != 1 else ''}"
            ),
        ))
    return _fields("passed", title, rows, account=account)


def dav_failed(title: str, host: str, failure: Failure) -> dict[str, Any]:
    """A calendar and contacts sign-in that did not work."""
    return _fields("failed", title, [ConnectionTestRow(
        id="server", label="Calendars and contacts", host=host, status="failed",
        text=failure.text, reason=failure.reason,
    )])


def account_chip(account_id: uuid.UUID, label: str, *, dav: bool, address: str | None) -> Chip:
    """The chip of an account that now exists."""
    return Chip(kind="account", id=str(account_id), label=label, dav=dav, address=address)
