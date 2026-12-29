"""
Whether what is stored of somebody lags behind their providers, after they were
locked or the sync service was away, and since when.

While a person is locked nothing of theirs is fetched. Once their keys are back
each account is brought up to date in one pass, which can take minutes, and
until it has ended an empty answer may only mean "not here yet". What speaks to
an agent says so (`api/locked.py` for the MCP tools, `assistant/loop.py` for
the assistant). An account in error is none of it: that is said by its state.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import select

from mail_verdict.database.models import Account, DavAccount, SyncState, UnlockEvent

if TYPE_CHECKING:
    from mail_verdict.auth.scope import Scope
    from mail_verdict.database.connection import DatabaseConnection

_AT_IT = ("locked", "syncing")
_NOT_COMING = ("error", "disabled")


async def catching_up_since(db: DatabaseConnection, scope: Scope) -> datetime | None:
    """
    Up to when the accounts in reach are known to be complete, while one of
    them is being brought up to date; None once all are.

    An account's first copy is not counted: it has no moment it was complete at.
    """
    if not scope.account_ids and not scope.dav_account_ids:
        return None
    async with db.session() as session:
        came_back = (await session.execute(
            select(UnlockEvent.at, UnlockEvent.locked_since)
            .where(UnlockEvent.user_id == scope.user_id, UnlockEvent.cause == "cold_start")
            .order_by(UnlockEvent.at.desc()).limit(1)
        )).one_or_none()
        # `last_full_sync` moves with every folder of a pass, the others at its end.
        accounts = [
            (row.state, row.last_incr_sync, row.last_full_sync) for row in await session.execute(
                select(Account.state, SyncState.last_incr_sync, SyncState.last_full_sync)
                .outerjoin(SyncState, SyncState.account_id == Account.id)
                .where(
                    scope.account_filter(Account.id), Account.is_active,
                    Account.state.not_in(_NOT_COMING),
                )
            )
        ] + [
            (row.state, row.last_polled_at, None) for row in await session.execute(
                select(DavAccount.state, DavAccount.last_polled_at).where(
                    scope.dav_account_filter(DavAccount.id), DavAccount.is_active,
                    DavAccount.state.not_in(_NOT_COMING),
                )
            )
        ]
    back = (came_back.at, came_back.locked_since) if came_back else None
    lagging = [
        since for state, last_pass, last_folder in accounts
        if (since := _lagging_since(state, last_pass, last_folder, back))
    ]
    return min(lagging, default=None)


def _lagging_since(
    state: str, last_pass: datetime | None, last_folder: datetime | None,
    came_back: tuple[datetime, datetime | None] | None,
) -> datetime | None:
    """Since when one account lags, if it does. `came_back`: when the person's
    keys last came back, and since when they had been gone."""
    known = [t for t in (last_pass, last_folder) if t is not None]
    if not known:
        return None
    if came_back is not None:
        at, locked_since = came_back
        if max(known) < at or (state in _AT_IT and (last_pass is None or last_pass < at)):
            return min([locked_since or at, *known])
    return last_pass if state in _AT_IT else None
