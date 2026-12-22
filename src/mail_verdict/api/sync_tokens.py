"""
Sync tokens for the two DAV changes feeds, `GET /contacts/changes` and
`GET /calendar/events/changes`.

A token is the database's clock at the moment it was minted, plus a digest
of the caller's DAV accounts. Both feeds rest on two PostIMAP facts: its
trigger stamps `dav_objects.updated_at` on every write, and a deleted
object stays as a tombstone until `retention.purge_dav_objects_after_days`
purges it -- so a token older than `dav.changes_max_age_days` (config),
which must stay below that purge age, can no longer be answered, and
neither can one minted over other DAV accounts, since an account added,
removed or handed over leaves no trace in the rows.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from datetime import datetime, timedelta

from fastapi import HTTPException

from mail_verdict.auth.scope import Scope
from mail_verdict.config import get_config

# A write's updated_at is its transaction's start, so a row committed just
# after a token was minted can carry an earlier stamp; a feed reads this
# far before the token to catch it.
CHANGES_OVERLAP = timedelta(minutes=5)

# More changed rows than this in one answer and the client reads everything
# again instead.
MAX_CHANGES = 1000


def _accounts_digest(scope: Scope) -> str:
    """Which DAV accounts a sync token was minted over."""
    ids = ",".join(sorted(str(dav_id) for dav_id in scope.dav_account_ids))
    return hashlib.sha256(ids.encode()).hexdigest()[:16]


def mint_sync_token(moment: datetime, scope: Scope) -> str:
    """A token standing for everything written after `moment`."""
    body = {"at": moment.isoformat(), "accounts": _accounts_digest(scope)}
    return base64.urlsafe_b64encode(json.dumps(body).encode()).decode()


def read_sync_token(token: str, scope: Scope, now: datetime) -> datetime:
    """
    The moment a sync token stands for.

    Raises:
        HTTPException: 400 for a token this server never minted; 410 for
            one it can no longer answer -- older than the tombstones it
            relies on, or minted over other DAV accounts than the caller
            holds now
    """
    try:
        body = json.loads(base64.urlsafe_b64decode(token.encode()).decode())
        moment = datetime.fromisoformat(body["at"])
        accounts = str(body["accounts"])
    except (ValueError, TypeError, KeyError, UnicodeDecodeError, binascii.Error) as exc:
        raise HTTPException(status_code=400, detail="Invalid sync token") from exc
    if moment.tzinfo is None:
        raise HTTPException(status_code=400, detail="Invalid sync token")
    if accounts != _accounts_digest(scope):
        raise HTTPException(
            status_code=410, detail="Your accounts changed since this sync; read everything again",
        )
    if now - moment > timedelta(days=get_config().dav.changes_max_age_days):
        raise HTTPException(status_code=410, detail="This sync is too old; read everything again")
    return moment
