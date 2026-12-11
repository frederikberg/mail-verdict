"""
Reading a sign-in probe's result -- the read side of sign_in_probes, whose
insert and delete are in postimap/actions.py.

PostIMAP signs in to each half a probe names and writes, per half, a result
code and the server's own words. The consumer contract ("Testing a
sign-in") defines the codes; they are passed on as they are, and what each
means to a person is decided by whoever shows it.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from sqlalchemy import text

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection

ProbeOutcome = Literal[
    "signed_in", "auth_failed", "unreachable", "tls_failed", "timeout",
    "mailbox_unavailable", "not_found", "failed",
]

_POLL_SECONDS = 0.5


@dataclass(frozen=True)
class HalfResult:
    """How one half of a probe ended.

    Attributes:
        result: The contract's result code
        error: What the server said, or what went wrong on the way to it;
            None when signed in
    """

    result: ProbeOutcome
    error: str | None

    @property
    def signed_in(self) -> bool:
        """Whether the server accepted the credentials."""
        return self.result == "signed_in"


@dataclass(frozen=True)
class ProbeResult:
    """A finished probe, per half; None for a half it did not ask about."""

    imap: HalfResult | None
    smtp: HalfResult | None
    dav: HalfResult | None


def _half(result: str | None, error: str | None) -> HalfResult | None:
    if result is None:
        return None
    return HalfResult(result=result, error=error)  # type: ignore[arg-type]


async def wait_for_sign_in_probe(
    db: DatabaseConnection, probe_id: uuid.UUID, *, wait_seconds: float,
) -> ProbeResult | None:
    """
    Wait until PostIMAP has finished a probe, and read its result.

    Polls the row's status, which the contract names as equivalent to
    listening on postimap_probes. The password columns are never selected:
    the consumer role has no grant on them.

    Args:
        db: Database connection
        probe_id: The probe
        wait_seconds: How long to wait for it to finish

    Returns:
        The result, or None when the probe did not finish in time or its
        row is gone -- PostIMAP never ran it, so nothing was tested
    """
    deadline = time.monotonic() + wait_seconds
    while True:
        async with db.session() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT status, imap_result, imap_error, smtp_result, smtp_error, "
                        "dav_result, dav_error FROM sign_in_probes WHERE id = :id"
                    ),
                    {"id": probe_id},
                )
            ).one_or_none()
        if row is None:
            return None
        if row.status == "done":
            return ProbeResult(
                imap=_half(row.imap_result, row.imap_error),
                smtp=_half(row.smtp_result, row.smtp_error),
                dav=_half(row.dav_result, row.dav_error),
            )
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(_POLL_SECONDS)
