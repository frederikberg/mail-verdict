"""
The connection test card: what a sign-in test shows.

A new account, or a new password, is tested through a PostIMAP sign-in
probe, which reports per half -- incoming, outgoing, calendars and
contacts -- a result code and the server's own words. `probe_failure`
turns a code into the card's reason, reading the server's words only where
the code leaves the cause open: a refused sign-in is a wrong password, or
a provider saying an app password is needed or mail program access is off,
and only its text can tell which.

An account that already exists reports trouble differently: PostIMAP's
`state_error`, which for an IMAP server refusing the sign-in is ImapFlow's
generic "Command failed", and a network error's own message otherwise
("getaddrinfo ENOTFOUND <host>", "connect ECONNREFUSED ...", "fetch
failed"). `classify` maps that text.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from mail_verdict.api.assistant_schemas import (
    Chip,
    ConnectionFailure,
    ConnectionRowId,
    ConnectionTestRow,
    ConnectionTestState,
)
from mail_verdict.postimap.probes import HalfResult, ProbeResult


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
    "auth": "The server refused the sign-in name or password.",
    "app_password_required": "The provider wants an app password, not the account password.",
    "imap_disabled": "The provider has mail program access (IMAP) switched off.",
    "host_not_found": "The server {host} was not found.",
    "refused": "Nothing answered at {host}.",
    "tls": "The secure connection to {host} failed.",
    "timeout": "{host} did not answer in time.",
    "unsupported": "This address does not lead to a calendar and contacts server.",
    "other": "The sign-in did not work.",
}

# What a provider's own refusal can name beyond "wrong password".
_REFUSAL_CAUSES: tuple[ConnectionFailure, ...] = ("app_password_required", "imap_disabled")


def _matching(lowered: str, among: tuple[ConnectionFailure, ...]) -> ConnectionFailure | None:
    return next(
        (found for needles, found in _PATTERNS
         if found in among and any(n in lowered for n in needles)),
        None,
    )


def classify(server_said: str | None, host: str) -> Failure:
    """Why an existing account's sign-in fails, from PostIMAP's error text."""
    lowered = (server_said or "").lower()
    reason: ConnectionFailure = next(
        (found for needles, found in _PATTERNS if any(n in lowered for n in needles)), "other",
    )
    return Failure(reason=reason, text=_TEXTS[reason].format(host=host), server_said=server_said)


def probe_failure(half: HalfResult, host: str) -> Failure:
    """Why one half of a sign-in probe did not sign in, from its result code
    and, where the code leaves the cause open, the server's words."""
    lowered = (half.error or "").lower()
    text: str | None = None
    reason: ConnectionFailure
    if half.result == "sign_in_refused":
        reason = _matching(lowered, _REFUSAL_CAUSES) or "auth"
    elif half.result == "host_unreachable":
        reason = _matching(lowered, ("host_not_found",)) or "refused"
    elif half.result == "tls_failed":
        reason = "tls"
    elif half.result == "timeout":
        reason = "timeout"
    elif half.result == "not_found":
        reason = "unsupported"
    elif half.result == "server_refused":
        reason = _matching(lowered, _REFUSAL_CAUSES) or "other"
        text = "The server answered, but would not open the mailbox."
    else:
        reason = "other"
        text = "The sign-in could not be completed."
    if reason != "other":
        text = _TEXTS[reason].format(host=host)
    assert text is not None
    return Failure(reason=reason, text=text, server_said=half.error)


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


_NOT_TESTED = "Not tested: the mail service did not get to it in time"
_INCOMING, _OUTGOING = "Incoming mail", "Outgoing mail"


def _pending(row_id: ConnectionRowId, label: str, host: str) -> ConnectionTestRow:
    return ConnectionTestRow(id=row_id, label=label, host=host, status="pending", text="Signing in")


def tested_row(
    row_id: ConnectionRowId, label: str, host: str, half: HalfResult | None,
) -> ConnectionTestRow:
    """One half of a probe as a row: signed in, failed with its reason, or
    not tested when the probe never ran."""
    if half is None:
        return ConnectionTestRow(id=row_id, label=label, host=host, status="unchecked",
                                 text=_NOT_TESTED)
    if half.signed_in:
        return ConnectionTestRow(id=row_id, label=label, host=host, status="ok", text="Signed in")
    failure = probe_failure(half, host)
    return ConnectionTestRow(id=row_id, label=label, host=host, status="failed",
                             text=failure.text, reason=failure.reason)


def mail_running(title: str, imap_host: str, smtp_host: str | None) -> dict[str, Any]:
    """A mail sign-in test that has started."""
    rows = [_pending("incoming", _INCOMING, imap_host)]
    if smtp_host:
        rows.append(_pending("outgoing", _OUTGOING, smtp_host))
    return _fields("running", title, rows)


def mail_tested(
    title: str, imap_host: str, smtp_host: str | None, result: ProbeResult | None,
) -> dict[str, Any]:
    """A mail sign-in test that did not pass: each half as the probe
    reported it, or not tested."""
    rows = [tested_row("incoming", _INCOMING, imap_host, result.imap if result else None)]
    if smtp_host:
        rows.append(tested_row("outgoing", _OUTGOING, smtp_host, result.smtp if result else None))
    return _fields("failed", title, rows)


def mail_passed(
    title: str, imap_host: str, smtp_host: str | None, account: Chip,
    folders_found: int, folders: tuple[int | None, int | None],
) -> dict[str, Any]:
    """A mail sign-in that worked on both halves, with what was found."""
    rows = [ConnectionTestRow(id="incoming", label=_INCOMING, host=imap_host, status="ok",
                              text="Signed in")]
    if smtp_host:
        rows.append(ConnectionTestRow(id="outgoing", label=_OUTGOING, host=smtp_host,
                                      status="ok", text="Signed in"))
    if folders_found:
        rows.append(ConnectionTestRow(
            id="folders", label="Folders", status="ok",
            text=f"{folders_found} folder{'s' if folders_found != 1 else ''} found",
        ))
    return _fields("passed", title, rows, account=account, folders=folders)


def mail_failed(
    title: str, imap_host: str, smtp_host: str | None, failure: Failure,
) -> dict[str, Any]:
    """A mail test that failed on this side, before or after the probe:
    the incoming row carries why, outgoing is not tested."""
    rows = [ConnectionTestRow(id="incoming", label=_INCOMING, host=imap_host, status="failed",
                              text=failure.text, reason=failure.reason)]
    if smtp_host:
        rows.append(tested_row("outgoing", _OUTGOING, smtp_host, None))
    return _fields("failed", title, rows)


def dav_running(title: str, host: str) -> dict[str, Any]:
    """A calendar and contacts sign-in test that has started."""
    return _fields("running", title, [_pending("server", "Calendars and contacts", host)])


def dav_tested(title: str, host: str, half: HalfResult | None) -> dict[str, Any]:
    """A calendar and contacts sign-in test that did not pass."""
    return _fields("failed", title, [tested_row("server", "Calendars and contacts", host, half)])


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
