"""
The correspondents table: filled by a periodic harvest of the mirrored mail,
read by the compose autocomplete.

The harvest has to stay cheap against a mailbox of a million messages, and
no index can be added to PostIMAP's `messages` (DDL there needs ownership),
so it reads only through the `(folder_id, imap_uid)` index that exists:
each folder is walked upwards from a stored cursor, a bounded number of rows
at a time, and a folder whose `uidnext` shows nothing past its cursor costs
no query at all. Expunged rows are read and stepped over rather than
filtered in SQL, so a run of them above the cursor is passed once instead
of being scanned again on every tick. A tick reads a bounded number of rows across all folders, so
the first harvest of a large mailbox spreads over many ticks while new mail
is picked up on the next one. A changed UIDVALIDITY restarts that folder
from the bottom.

A message moved between folders gets a new UID in its new folder and is
counted there again, so the counts are a ranking signal rather than a
tally. Drafts, Trash and Junk are never read.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert

from mail_verdict.core.folder_roles import EFFECTIVE_ROLE_SQL
from mail_verdict.correspondents.harvest import HEADERS_READ, Sighting, sightings
from mail_verdict.database.models import Account, Correspondent, CorrespondentCursor, Identity
from mail_verdict.queue.notify import ReconciliationTimer

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mail_verdict.auth.scope import Scope
    from mail_verdict.database.connection import DatabaseConnection

logger = logging.getLogger(__name__)

# Distinct from every other advisory-lock key in the package
# (tests/unit/test_lock_keys.py).
_HARVEST_LOCK_KEY = 761_035_800

_HARVEST_INTERVAL_SECONDS = 30.0

# Rows read from one folder per query, and from all folders per tick.
_WINDOW = 1000
_TICK_BUDGET = 5000

_HEADERS_SQL = ", ".join(f"'{name}', m.raw_headers -> '{name}'" for name in HEADERS_READ)

# Sent folders first: they hold the strongest suggestions, and on a first
# harvest they are what a person typing a recipient benefits from soonest.
_FOLDERS_SQL = text(
    f"SELECT f.id, f.account_id, coalesce({EFFECTIVE_ROLE_SQL}, '') AS role, "
    "f.uidvalidity, f.uidnext, c.uidvalidity AS cursor_uidvalidity, c.last_uid "
    "FROM folders f "
    "LEFT JOIN folder_prefs fp ON fp.folder_id = f.id "
    "LEFT JOIN correspondent_cursors c ON c.folder_id = f.id "
    "WHERE f.deleted_at IS NULL "
    f"AND coalesce({EFFECTIVE_ROLE_SQL}, '') NOT IN ('drafts', 'trash', 'junk') "
    f"ORDER BY (coalesce({EFFECTIVE_ROLE_SQL}, '') = 'sent') DESC, f.id"
)

_WINDOW_SQL = text(
    "SELECT m.imap_uid, m.expunged_at IS NOT NULL AS expunged, m.from_addr, m.to_addrs, "
    "m.cc_addrs, m.bcc_addrs, m.received_at, "
    f"jsonb_strip_nulls(jsonb_build_object({_HEADERS_SQL})) AS headers "
    "FROM messages m "
    "WHERE m.folder_id = :folder_id AND m.imap_uid > :after "
    "ORDER BY m.imap_uid LIMIT :limit"
)


@dataclass
class _Tally:
    """What one harvest window adds to one address's row."""

    name: str | None = None
    sent: int = 0
    received: int = 0
    last_sent: datetime | None = None
    last_received: datetime | None = None

    def add(self, sighting: Sighting) -> None:
        """Count one sighting, keeping the name of the latest one that had one."""
        if sighting.name:
            self.name = sighting.name
        if sighting.direction == "sent":
            self.sent += 1
            self.last_sent = _later(self.last_sent, sighting.at)
        else:
            self.received += 1
            self.last_received = _later(self.last_received, sighting.at)


def _later(a: datetime | None, b: datetime | None) -> datetime | None:
    """The later of two optional instants."""
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)


async def _upsert(
    session: AsyncSession, account_id: uuid.UUID, tallies: dict[str, _Tally],
) -> None:
    """Add one window's tallies onto the account's rows."""
    if not tallies:
        return
    stmt = insert(Correspondent).values([
        {
            "account_id": account_id, "address": address, "display_name": tally.name,
            "sent_count": tally.sent, "received_count": tally.received,
            "last_sent_at": tally.last_sent, "last_received_at": tally.last_received,
        }
        for address, tally in tallies.items()
    ])
    excluded = stmt.excluded
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[Correspondent.account_id, Correspondent.address],
            set_={
                "display_name": func.coalesce(excluded.display_name, Correspondent.display_name),
                "sent_count": Correspondent.sent_count + excluded.sent_count,
                "received_count": Correspondent.received_count + excluded.received_count,
                "last_sent_at": func.greatest(Correspondent.last_sent_at, excluded.last_sent_at),
                "last_received_at": func.greatest(
                    Correspondent.last_received_at, excluded.last_received_at,
                ),
            },
        )
    )


async def _save_cursor(
    session: AsyncSession, folder_id: uuid.UUID, account_id: uuid.UUID,
    uidvalidity: int | None, last_uid: int,
) -> None:
    """Record how far a folder has been read."""
    stmt = insert(CorrespondentCursor).values(
        folder_id=folder_id, account_id=account_id, uidvalidity=uidvalidity, last_uid=last_uid,
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[CorrespondentCursor.folder_id],
            set_={"uidvalidity": uidvalidity, "last_uid": last_uid},
        )
    )


async def harvest_once(db: DatabaseConnection, *, budget: int = _TICK_BUDGET) -> int:
    """
    One harvest tick: read new mail past each folder's cursor, up to
    `budget` rows in all, and fold it into the correspondents table.

    Args:
        db: Database connection
        budget: Rows to read at most in this tick

    Returns:
        How many messages were read
    """
    async with db.session() as session:
        folders = (await session.execute(_FOLDERS_SQL)).all()

    read = 0
    for folder in folders:
        if read >= budget:
            break
        same_validity = folder.cursor_uidvalidity == folder.uidvalidity
        after = folder.last_uid if folder.last_uid is not None and same_validity else 0
        if folder.uidnext is not None and same_validity and folder.uidnext - 1 <= after:
            continue
        async with db.session() as session:
            rows = (
                await session.execute(
                    _WINDOW_SQL,
                    {"folder_id": folder.id, "after": after, "limit": min(_WINDOW, budget - read)},
                )
            ).all()
            tallies: dict[str, _Tally] = {}
            for row in rows:
                if row.expunged:
                    continue
                for sighting in sightings(
                    sent=folder.role == "sent", from_addr=row.from_addr, to_addrs=row.to_addrs,
                    cc_addrs=row.cc_addrs, bcc_addrs=row.bcc_addrs, raw_headers=row.headers,
                    at=row.received_at,
                ):
                    tallies.setdefault(sighting.address, _Tally()).add(sighting)
            await _upsert(session, folder.account_id, tallies)
            last_uid = rows[-1].imap_uid if rows else after
            if rows or not same_validity:
                await _save_cursor(
                    session, folder.id, folder.account_id, folder.uidvalidity, last_uid,
                )
        read += len(rows)

    if read:
        logger.info("Correspondents harvested", extra={"messages": read})
    return read


def build_harvest_timer(db: DatabaseConnection) -> ReconciliationTimer:
    """The advisory-locked periodic harvest -- one per process, safe with
    more than one replica."""

    async def _callback() -> None:
        await harvest_once(db)

    return ReconciliationTimer(db, _HARVEST_LOCK_KEY, _callback, _HARVEST_INTERVAL_SECONDS)


async def forget_account(session: AsyncSession, account_id: uuid.UUID) -> None:
    """Remove everything harvested from an account -- with the account."""
    await session.execute(delete(Correspondent).where(Correspondent.account_id == account_id))
    await session.execute(
        delete(CorrespondentCursor).where(CorrespondentCursor.account_id == account_id)
    )


async def own_addresses(session: AsyncSession, scope: Scope) -> set[str]:
    """The caller's own addresses, lower-case: every identity's and every
    mail account's sign-in -- never offered as someone to mail."""
    identities = await session.execute(
        select(func.lower(Identity.email)).where(scope.account_filter(Identity.account_id))
    )
    accounts = await session.execute(
        select(func.lower(Account.imap_user)).where(scope.account_filter(Account.id))
    )
    return set(identities.scalars()) | set(accounts.scalars())


@dataclass(frozen=True)
class Suggestion:
    """One correspondent offered for a typed fragment, across the
    caller's accounts."""

    address: str
    name: str | None
    sent_count: int
    received_count: int
    last_at: datetime | None


async def suggest(
    db: DatabaseConnection, scope: Scope, query: str, *, exclude: Iterable[str], limit: int,
) -> list[Suggestion]:
    """
    Correspondents of the caller's mail accounts whose address or name
    contains `query`, never one of the caller's own addresses.

    Ranked: a match at the start of the address or of a word of the name
    first, then anyone mail was ever sent to, then by the last exchange.

    Args:
        db: Database connection
        scope: The caller's scope; only its mail accounts are read
        query: The typed fragment
        exclude: Addresses (lower-case) the caller already has as suggestions
        limit: Most suggestions returned

    Returns:
        The suggestions, best first
    """
    if not scope.account_ids:
        return []
    pattern = f"%{query}%"
    prefix = f"{query}%"
    async with db.session() as session:
        own = await own_addresses(session, scope)
        skip = list(own | {address.lower() for address in exclude})
        name = func.max(Correspondent.display_name)
        sent = func.sum(Correspondent.sent_count)
        received = func.sum(Correspondent.received_count)
        last_at = func.greatest(
            func.max(Correspondent.last_sent_at), func.max(Correspondent.last_received_at),
        )
        starts = or_(
            Correspondent.address.ilike(prefix),
            func.bool_or(Correspondent.display_name.ilike(prefix)),
            func.bool_or(Correspondent.display_name.ilike(f"% {prefix}")),
        )
        rows = (
            await session.execute(
                select(Correspondent.address, name, sent, received, last_at)
                .where(
                    scope.account_filter(Correspondent.account_id),
                    or_(
                        Correspondent.address.ilike(pattern),
                        Correspondent.display_name.ilike(pattern),
                    ),
                    Correspondent.address.not_in(skip),
                )
                .group_by(Correspondent.address)
                .order_by(starts.desc(), (sent > 0).desc(), last_at.desc().nulls_last())
                .limit(limit)
            )
        ).all()
    return [
        Suggestion(address=r[0], name=r[1], sent_count=int(r[2]), received_count=int(r[3]),
                   last_at=r[4])
        for r in rows
    ]
