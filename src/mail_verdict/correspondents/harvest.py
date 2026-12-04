"""
Which addresses one mirrored message names as a correspondent, and in
which direction -- pure, so the rules can be tested without a database.

A message in a Sent folder contributes its recipients; any other message
contributes its sender, unless it is bulk mail (a mailing list, a
newsletter, an automated sender) or comes from an address nobody can
answer. Own addresses are not filtered here: they are removed when
suggestions are read, against the identities that exist at that moment.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from email.utils import getaddresses, parseaddr
from typing import Any, Literal

Direction = Literal["sent", "received"]

# Local parts that never read their mail. Matched whole, with an optional
# "+tag" or "-tag" suffix, so "noreply-bookings" is caught and "norbert" is not.
_UNANSWERABLE_LOCAL = re.compile(
    r"^(?:no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer[-_.]?daemon|postmaster|bounces?)"
    r"(?:[+-].*)?$",
)

# Headers whose presence marks a message as sent to many: list software and
# newsletter senders set these, a person writing from a mail client does not.
_BULK_HEADERS = ("list-id", "list-unsubscribe", "list-post")
_BULK_PRECEDENCE = frozenset({"bulk", "list", "junk"})

# Every raw header `sightings` reads -- the harvest selects these alone
# rather than a message's whole header set.
HEADERS_READ: tuple[str, ...] = (
    "to", "cc", "bcc", *_BULK_HEADERS, "precedence", "auto-submitted",
)


@dataclass(frozen=True)
class Sighting:
    """One address named by one message."""

    address: str
    name: str | None
    at: datetime | None
    direction: Direction


def normalise_address(raw: str) -> str | None:
    """The address in the one form the table keys on, or None when the
    text is not an address at all."""
    address = raw.strip().strip("<>").strip().lower()
    if "@" not in address or " " in address:
        return None
    local, _, domain = address.rpartition("@")
    if not local or "." not in domain:
        return None
    return address


def is_unanswerable(address: str) -> bool:
    """Whether the address is a sender nobody can write back to."""
    return bool(_UNANSWERABLE_LOCAL.match(address.partition("@")[0]))


def is_bulk(raw_headers: dict[str, Any] | None) -> bool:
    """Whether the headers mark the message as list, newsletter or
    automated mail."""
    if not raw_headers:
        return False
    if any(raw_headers.get(name) for name in _BULK_HEADERS):
        return True
    precedence = str(raw_headers.get("precedence") or "").strip().lower()
    if precedence in _BULK_PRECEDENCE:
        return True
    auto_submitted = str(raw_headers.get("auto-submitted") or "").strip().lower()
    return bool(auto_submitted) and auto_submitted != "no"


def _addresses(value: object) -> list[str]:
    """A jsonb address column as bare strings -- PostIMAP writes plain
    addresses, an older or foreign writer objects with an `address` key."""
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict) and isinstance(item.get("address"), str):
            out.append(item["address"])
    return out


def _header_names(raw_headers: dict[str, Any] | None) -> dict[str, str]:
    """Display names from the To, Cc and Bcc header text, by address --
    the jsonb address columns carry bare addresses only. A header that is
    not text (PostIMAP before 1.11.4 stored some as "[object Object]")
    simply yields nothing."""
    names: dict[str, str] = {}
    if not raw_headers:
        return names
    texts = [v for k in ("to", "cc", "bcc") if isinstance(v := raw_headers.get(k), str)]
    for name, raw in getaddresses(texts):
        address = normalise_address(raw)
        if address and name.strip():
            names[address] = name.strip()
    return names


def sightings(
    *,
    sent: bool,
    from_addr: str | None,
    to_addrs: object,
    cc_addrs: object,
    bcc_addrs: object,
    raw_headers: dict[str, Any] | None,
    at: datetime | None,
) -> list[Sighting]:
    """
    The correspondents one message names.

    Args:
        sent: Whether the message lies in a Sent folder
        from_addr: The From header text ("Name <address>")
        to_addrs: The jsonb To column
        cc_addrs: The jsonb Cc column
        bcc_addrs: The jsonb Bcc column
        raw_headers: The jsonb raw headers, keyed by lower-case name
        at: When the message was sent or received

    Returns:
        One sighting per distinct address the message contributes
    """
    if sent:
        names = _header_names(raw_headers)
        seen: dict[str, Sighting] = {}
        for raw in _addresses(to_addrs) + _addresses(cc_addrs) + _addresses(bcc_addrs):
            address = normalise_address(raw)
            if address and address not in seen:
                seen[address] = Sighting(address, names.get(address), at, "sent")
        return list(seen.values())

    if is_bulk(raw_headers):
        return []
    name, raw = parseaddr(from_addr or "")
    address = normalise_address(raw)
    if address is None or is_unanswerable(address):
        return []
    return [Sighting(address, name.strip() or None, at, "received")]
