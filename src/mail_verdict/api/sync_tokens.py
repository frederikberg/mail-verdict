"""
Sync tokens for the two DAV changes feeds, `GET /contacts/changes` and
`GET /calendar/events/changes`.

A token is the database's clock at the moment it was minted, plus a digest
of the caller's DAV accounts, and for the contacts feed a digest of the
caller's live address books. Both feeds rest on two PostIMAP facts: its
trigger stamps `dav_objects.updated_at` on every write, and a deleted
object stays as a tombstone until `retention.purge_dav_objects_after_days`
purges it -- so a token older than `dav.changes_max_age_days` (config),
which must stay below that purge age, can no longer be answered, and
neither can one minted over other DAV accounts, since an account added,
removed or handed over leaves no trace in the rows. Nor can a contacts
token minted over other address books: PostIMAP tombstones a book that
leaves the server's listing and clears the tombstone when it comes back,
and neither stamps a card of it.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import uuid
from collections.abc import Collection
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


def _digest(ids: Collection[uuid.UUID]) -> str:
    """Which set of ids a sync token was minted over."""
    joined = ",".join(sorted(str(one) for one in ids))
    return hashlib.sha256(joined.encode()).hexdigest()[:16]


def mint_sync_token(
    moment: datetime, scope: Scope, address_books: Collection[uuid.UUID] | None = None,
) -> str:
    """A token standing for everything written after `moment`; the
    contacts feed names the caller's live address books."""
    body = {"at": moment.isoformat(), "accounts": _digest(scope.dav_account_ids)}
    if address_books is not None:
        body["books"] = _digest(address_books)
    return base64.urlsafe_b64encode(json.dumps(body).encode()).decode()


def read_sync_token(
    token: str, scope: Scope, now: datetime,
    address_books: Collection[uuid.UUID] | None = None,
) -> datetime:
    """
    The moment a sync token stands for.

    Raises:
        HTTPException: 400 for a token this server never minted; 410 for
            one it can no longer answer -- older than the tombstones it
            relies on, or minted over other DAV accounts than the caller
            holds now, or (given `address_books`) over other live address
            books, a token naming none included
    """
    try:
        body = json.loads(base64.urlsafe_b64decode(token.encode()).decode())
        moment = datetime.fromisoformat(body["at"])
        accounts = str(body["accounts"])
    except (ValueError, TypeError, KeyError, UnicodeDecodeError, binascii.Error) as exc:
        raise HTTPException(status_code=400, detail="Invalid sync token") from exc
    if moment.tzinfo is None:
        raise HTTPException(status_code=400, detail="Invalid sync token")
    if accounts != _digest(scope.dav_account_ids):
        raise HTTPException(
            status_code=410, detail="Your accounts changed since this sync; read everything again",
        )
    if address_books is not None and body.get("books") != _digest(address_books):
        raise HTTPException(
            status_code=410,
            detail="Your address books changed since this sync; read the list again",
        )
    if now - moment > timedelta(days=get_config().dav.changes_max_age_days):
        raise HTTPException(status_code=410, detail="This sync is too old; read everything again")
    return moment
