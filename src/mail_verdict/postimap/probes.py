"""
Reading a sign-in probe's result -- the read side of sign_in_probes, whose
insert and delete are in postimap/actions.py.

PostIMAP signs in to each half a probe names and writes, per half, whether it
worked, the kind of failure and the server's own words, sealed with the probe's
key. The consumer contract defines the kinds; they are passed on as they are,
and what each means to a person is decided by whoever shows it.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from sqlalchemy import select

from mail_verdict.database.models import SignInProbe

if TYPE_CHECKING:
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.seal.keeper import NewProbe

ProbeOutcome = Literal[
    "signed_in", "sign_in_refused", "host_unreachable", "tls_failed", "timeout",
    "server_refused", "not_found", "internal",
]

_POLL_SECONDS = 0.5


@dataclass(frozen=True)
class HalfResult:
    """How one half of a probe ended.

    Attributes:
        result: `signed_in`, or the contract's kind of failure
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


def _half(result: str | None, error: str | None, error_class: str | None) -> HalfResult | None:
    if result == "ok":
        return HalfResult("signed_in", None)
    if result == "failed":
        return HalfResult(error_class or "internal", error)  # type: ignore[arg-type]
    return None  # not asked about, or cut short by a restart: not tested


async def wait_for_sign_in_probe(
    db: DatabaseConnection, probe: NewProbe, *, wait_seconds: float,
) -> ProbeResult | None:
    """
    Wait until PostIMAP has finished a probe, and read its result.

    Polls the row's status, which says the same as listening on
    postimap_probes.

    Args:
        db: Database connection
        probe: The probe, whose key opens the server's words
        wait_seconds: How long to wait for it to finish

    Returns:
        The result, or None when the probe did not finish in time or its
        row is gone -- PostIMAP never ran it, so nothing was tested
    """
    deadline = time.monotonic() + wait_seconds
    while True:
        with probe.unsealed():
            async with db.session() as session:
                row = (
                    await session.execute(
                        select(
                            SignInProbe.status,
                            SignInProbe.imap_result, SignInProbe.imap_error,
                            SignInProbe.imap_error_class,
                            SignInProbe.smtp_result, SignInProbe.smtp_error,
                            SignInProbe.smtp_error_class,
                            SignInProbe.dav_result, SignInProbe.dav_error,
                            SignInProbe.dav_error_class,
                        ).where(SignInProbe.id == probe.probe_id)
                    )
                ).one_or_none()
        if row is None:
            return None
        if row.status == "done":
            return ProbeResult(
                imap=_half(row.imap_result, row.imap_error, row.imap_error_class),
                smtp=_half(row.smtp_result, row.smtp_error, row.smtp_error_class),
                dav=_half(row.dav_result, row.dav_error, row.dav_error_class),
            )
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(_POLL_SECONDS)
