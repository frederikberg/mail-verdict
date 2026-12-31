"""
The second proof beside a sign-in: a device session or an agent key.

A sign-in says who is calling, and whoever runs the identity provider can make
one. So every request under /api and /mcp also presents what only a set-up
device or an agent of the person holds:

- a phone the token of its device session, in `X-Device-Session`;
- a browser the same token in the cookie `mv_session_<way-in id>`;
- an agent its agent key in `X-Agent-Key`, which works only with the sign-in
  of the access key it was made for, until somebody else than its person has
  that one do more (api/access_keys.py).

Each is a `device_sessions` row carrying a check value made with the person's
key, so a row written into the database is refused. The keeper checks it
(`/tags/check`), which it can only while it holds the person's key: until
then the request is answered 423 like any request of a locked person, and
the device unlocks. An agent key that is a way in unlocks here, by itself.
A value that was checked is remembered for as long as the row keeps it.

`SIGN_IN_ONLY` lists what works without: finding out where one stands,
setting up, asking to be let in, starting over. docs/unlock.md has the
contract.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone

from mail_verdict_keeper.client import (
    LockedError,
    OutdatedError,
    RejectedError,
    UnreachableError,
    Version,
)
from sqlalchemy import or_, select, update

from mail_verdict.auth.principal import AuthError, Principal
from mail_verdict.auth.ways_in import (
    Refused,
    Unreachable,
    entry_of,
    get_ways_in,
    parse_agent_key,
    token_hash,
)
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import DeviceSession, KeyHolder, Opener
from mail_verdict.seal.keeper import get_key_service
from mail_verdict.seal.keys import unlocked

logger = logging.getLogger(__name__)

SESSION_HEADER = b"x-device-session"
AGENT_KEY_HEADER = b"x-agent-key"
SESSION_COOKIE = "mv_session_"
OPENER_COOKIE = "mv_opener_"

_UUID = "[0-9a-f-]{36}"
# Method and path of what a sign-in reaches without a device session.
SIGN_IN_ONLY = tuple(re.compile(f"^{pattern}$") for pattern in (
    "GET /api/me",
    "POST /api/me/sign-ins/current/revoke",
    "GET /api/unlock/state",
    "POST /api/unlock/setup",
    "POST /api/unlock/approvals",
    f"(GET|DELETE) /api/unlock/approvals/{_UUID}",
    "POST /api/unlock/devices",
    "(GET|POST) /api/unlock/start-over",
    f"POST /api/unlock/parked/{_UUID}/open",
))
# How often at most a session's "last used" is written.
_TOUCH_EVERY_S = 300.0


class DeviceRequired(AuthError):
    """A sign-in without a device session that counts."""

    status = 403
    detail = "device_required"


class Locked(AuthError):
    """The person is locked, so their device session cannot be checked."""

    status = 423
    detail = "locked"


@dataclass(frozen=True)
class Device:
    """The session a request was let in with. One that is not `confirmed`
    could not be checked, since its person is locked: it reaches the MCP server
    only to be told so, and `api/deps.py` gives it nothing of anybody's."""

    session_id: uuid.UUID
    opener_id: uuid.UUID | None
    kind: str | None
    confirmed: bool = True


# What an agent of a locked person comes in with, where its key cannot unlock.
UNCONFIRMED = Device(uuid.UUID(int=0), None, None, confirmed=False)


_current: ContextVar[Device | None] = ContextVar("mail_verdict_device", default=None)


@contextmanager
def bind_device(device: Device | None) -> Iterator[None]:
    """Make `device` the current one for the code run inside this block."""
    token = _current.set(device)
    try:
        yield
    finally:
        _current.reset(token)


def current_device() -> Device | None:
    """The device session of the request being handled, if it presented one
    that counts."""
    return _current.get()


def sign_in_suffices(method: str, path: str) -> bool:
    """Whether a route works for a sign-in without a device session."""
    return any(pattern.match(f"{method} {path}") for pattern in SIGN_IN_ONLY)


def cookies(raw: bytes | None, prefix: str) -> dict[str, str]:
    """The cookies of a request whose names start with `prefix`, by the rest
    of their name."""
    found = {}
    for part in (raw or b"").decode("latin-1").split(";"):
        name, _, value = part.strip().partition("=")
        if name.startswith(prefix) and value:
            found[name[len(prefix):]] = value
    return found


class DeviceGate:
    """Decides whether a signed-in request presented a second proof."""

    def __init__(self) -> None:
        # Session id -> what the keeper confirmed: the row's content and its check value.
        self._checked: dict[uuid.UUID, dict[str, str]] = {}
        self._touched: dict[uuid.UUID, float] = {}

    async def admit(
        self, principal: Principal, headers: list[tuple[bytes, bytes]],
    ) -> Device | None:
        """
        The device session a request presents, or None when it presents none
        that could count.

        Raises:
            Locked: It presents one, and the person is locked
        """
        by_name = {name: value for name, value in reversed(headers)}
        agent = parse_agent_key(by_name.get(AGENT_KEY_HEADER, b"").decode("latin-1"))
        tokens = [
            *([by_name[SESSION_HEADER].decode("latin-1")] if SESSION_HEADER in by_name else []),
            *cookies(by_name.get(b"cookie"), SESSION_COOKIE).values(),
        ]
        if agent is None and not tokens:
            return None
        hashes = [token_hash(token) for token in tokens]
        async with get_db_connection().session() as session:
            found = (await session.execute(
                select(DeviceSession, Opener.kind, Opener.sign_in_id)
                .outerjoin(Opener, Opener.id == DeviceSession.opener_id)
                .where(
                    DeviceSession.user_id == principal.user_id,
                    DeviceSession.ended_at.is_(None),
                    or_(
                        DeviceSession.token_hash.in_(hashes),
                        DeviceSession.id == (agent[0] if agent else None),
                    ),
                )
            )).all()
        now = datetime.now(timezone.utc)
        for row, kind, sign_in_id in found:
            if row.expires_at is not None and row.expires_at < now:
                continue
            is_agent = row.access_subject is not None
            if is_agent and (
                agent is None or row.access_subject != principal.subject
                or not secrets.compare_digest(row.token_hash, token_hash(agent[1]))
            ):
                continue
            if is_agent and row.opener_id is None and principal.grant is None:
                # Made for a limited access key. Whoever gave that one full
                # access, its person did not make an agent key for it.
                continue
            if not is_agent and row.token_hash not in hashes:
                continue
            await self._check(row, agent[1] if is_agent and agent else None)
            await self._touch(row)
            if (
                row.opener_id is not None and not is_agent
                and principal.sign_in_id not in (None, sign_in_id)
            ):
                assert principal.sign_in_id is not None
                await get_ways_in().signed_in_as(
                    principal.user_id, row.opener_id, principal.sign_in_id,
                )
            return Device(row.id, row.opener_id, kind)
        return None

    async def _check(self, row: DeviceSession, agent_secret: bytes | None) -> None:
        """Have the keeper confirm a session's check value, once.

        Raises:
            Locked: The keeper holds no key of the person and the session is
                no agent's way in
            DeviceRequired: The value is not the person key's
        """
        keys = get_key_service()
        held = unlocked().vault_of(row.user_id) is not None
        entry = entry_of(row)
        if self._checked.get(row.id) == entry and held:
            return
        can_unlock = agent_secret is not None and row.opener_id is not None
        for attempt in range(2):
            async with get_db_connection().session() as session:
                holder = await session.get(KeyHolder, row.user_id)
            if holder is None:
                raise DeviceRequired
            try:
                reply = await keys.client.request(
                    "/tags/check", str(row.user_id),
                    Version(holder.generation, holder.key_id), tagged=[entry],
                )
            except (LockedError, OutdatedError) as error:
                if not can_unlock or attempt:
                    raise Locked from error
                await self._unlock(row, agent_secret)
                continue
            except (UnreachableError, RejectedError) as error:
                raise Locked from error
            if not reply["valid"][0]:
                logger.error(
                    "A device session carries a check value that is not its person's",
                    extra={"user_id": str(row.user_id)},
                )
                raise DeviceRequired
            self._checked[row.id] = entry
            if not held and can_unlock:
                # The keeper has the key and this server not yet: fetch it now,
                # so that the agent's call is answered instead of "locked".
                await keys.refresh()
            return

    async def _unlock(self, row: DeviceSession, agent_secret: bytes | None) -> None:
        assert row.opener_id is not None and agent_secret is not None
        try:
            await get_ways_in().unlock(row.opener_id, agent_secret)
        except (Refused, Unreachable) as error:
            raise Locked from error

    async def _touch(self, row: DeviceSession) -> None:
        """Note the use, at most every few minutes. The way in first, as a key
        change locks them (auth/ways_in.py): the other way round the two could
        wait for each other."""
        now = time.monotonic()
        if now - self._touched.get(row.id, -_TOUCH_EVERY_S) < _TOUCH_EVERY_S:
            return
        self._touched[row.id] = now
        when = datetime.now(timezone.utc)
        async with get_db_connection().session() as session:
            if row.opener_id is not None:
                await session.execute(
                    update(Opener).where(Opener.id == row.opener_id).values(last_used_at=when)
                )
            await session.execute(
                update(DeviceSession).where(DeviceSession.id == row.id).values(last_seen_at=when)
            )
