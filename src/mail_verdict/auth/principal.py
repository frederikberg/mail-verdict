"""
Who is calling: the principal a validated token resolves to.

A token's subject resolves to a user through user_identities, the owner's
subjects included (auth/bootstrap.py links auth.owner_subjects to the owner
on a new instance; after that they are ordinary rows an admin can remove).
An unknown subject becomes a new ordinary user when auth.auto_provision
allows it. The owner (OWNER_USER_ID) is always admin and never disabled.

A subject is also full or scoped (auth/grants.py): a scoped subject's
principal carries its Grant and is never admin, whatever its user's role.

The resolved principal is bound for the request by auth/middleware.py, which
also matches it to its sign-in (auth/sign_ins.py), and read back with
current_principal(). Code acting on data does not read it directly: it asks
for a Scope (auth/scope.py), which carries the accounts the principal owns.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from mail_verdict.auth.grants import Grant, grant_from_columns
from mail_verdict.content import CURRENT_VERSION
from mail_verdict.database.connection import DatabaseConnection, get_db_connection
from mail_verdict.database.models import User, UserIdentity

logger = logging.getLogger(__name__)

# The instance owner. auth/bootstrap.py creates the row and links
# auth.owner_subjects to it.
OWNER_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")

class AuthError(Exception):
    """A request that cannot proceed as anyone. `status` and `detail` are
    what the client is told."""

    status = 401
    detail = "not_authenticated"


class UserDisabled(AuthError):
    """The user exists and is switched off."""

    status = 403
    detail = "user_disabled"


class UnknownUser(AuthError):
    """A valid token for a subject no user has, with auto-provisioning off."""

    status = 403
    detail = "unknown_user"


@dataclass(frozen=True)
class Principal:
    """The user a request acts as.

    Attributes:
        user_id: The users row.
        subject: The token subject that signed in.
        is_admin: Whether this user may use the admin routes and settings;
            never true for a scoped subject.
        sign_in_id: The sign_ins row the request's token belongs to, once
            the gate has matched it (auth/sign_ins.py).
        grant: What a scoped subject may do; None for full access.
    """

    user_id: uuid.UUID
    subject: str
    is_admin: bool
    sign_in_id: uuid.UUID | None = None
    grant: Grant | None = None


_current_principal: ContextVar[Principal | None] = ContextVar(
    "mail_verdict_principal", default=None,
)


@contextmanager
def bind_principal(principal: Principal) -> Iterator[None]:
    """Make `principal` the current one for the code run inside this block."""
    token = _current_principal.set(principal)
    try:
        yield
    finally:
        _current_principal.reset(token)


def current_principal() -> Principal | None:
    """
    The principal of the request being handled, or None outside one.

    MCP tool calls see the principal of the HTTP request that carried the
    call, not of the request that opened the MCP session --
    tests/unit/test_auth_middleware.py holds FastMCP to that.
    """
    return _current_principal.get()


@dataclass(frozen=True)
class _DirectoryEntry:
    """What the user directory knows about a subject."""

    user_id: uuid.UUID
    role: str
    disabled: bool
    grant: Grant | None = None


class UserDirectory(Protocol):
    """The reads and writes PrincipalResolver needs from the users tables."""

    async def find(self, subject: str) -> _DirectoryEntry | None:
        """The user a subject signs in as, or None."""

    async def provision(
        self, subject: str, email: str | None, display_name: str,
    ) -> _DirectoryEntry:
        """Create an ordinary user for a new subject (or return the one a
        concurrent request just created)."""

    async def touch(self, user_id: uuid.UUID, email: str | None) -> None:
        """Record that the user was seen, and their email if none is stored."""


class DatabaseUserDirectory:
    """UserDirectory over the users and user_identities tables, through the
    application's database connection (looked up per call, since the gate is
    built before the lifespan opens it)."""

    @property
    def _db(self) -> DatabaseConnection:
        return get_db_connection()

    async def find(self, subject: str) -> _DirectoryEntry | None:
        """The user a subject signs in as, or None."""
        async with self._db.session() as session:
            row = (
                await session.execute(
                    select(
                        User.id, User.role, User.disabled, UserIdentity.access,
                        UserIdentity.scopes, UserIdentity.calendar_write_ids,
                        UserIdentity.addressbook_write_ids,
                    )
                    .join(UserIdentity, UserIdentity.user_id == User.id)
                    .where(UserIdentity.subject == subject)
                )
            ).one_or_none()
        if row is None:
            return None
        return _DirectoryEntry(
            user_id=row.id, role=row.role, disabled=row.disabled,
            grant=grant_from_columns(
                row.access, row.scopes, row.calendar_write_ids, row.addressbook_write_ids,
            ),
        )

    async def provision(
        self, subject: str, email: str | None, display_name: str,
    ) -> _DirectoryEntry:
        """Create a user and its identity in one transaction. A concurrent
        first request for the same subject loses the identity insert and is
        answered with the winner's user; its own user row is rolled back."""
        user_id = uuid.uuid4()
        async with self._db.session() as session:
            session.add(User(
                id=user_id, email=email, display_name=display_name, role="user",
                content_version=CURRENT_VERSION,
            ))
            await session.flush()
            inserted = await session.scalar(
                pg_insert(UserIdentity)
                .values(subject=subject, user_id=user_id)
                .on_conflict_do_nothing(index_elements=[UserIdentity.subject])
                .returning(UserIdentity.user_id)
            )
            if inserted is None:
                await session.rollback()
        if inserted is None:
            existing = await self.find(subject)
            if existing is None:
                raise AuthError("identity vanished during provisioning")
            return existing
        logger.info("Provisioned user %s for a new subject", user_id)
        return _DirectoryEntry(user_id=user_id, role="user", disabled=False)

    async def touch(self, user_id: uuid.UUID, email: str | None) -> None:
        """Record that the user was seen, and their email if none is stored."""
        values: dict[str, Any] = {"last_seen_at": datetime.now(timezone.utc)}
        async with self._db.session() as session:
            await session.execute(update(User).where(User.id == user_id).values(**values))
            if email:
                await session.execute(
                    update(User)
                    .where(User.id == user_id, User.email.is_(None))
                    .values(email=email)
                )


def display_name_from_claims(claims: Mapping[str, Any]) -> str:
    """What to call a new user: their name, else their login, else their
    email, else the bare subject."""
    for claim in ("name", "preferred_username", "email", "sub"):
        value = claims.get(claim)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "user"


class PrincipalResolver:
    """
    Turns validated token claims into a Principal.

    Results for subjects that go through the database are remembered for
    `cache_seconds`, so a disabled user or a role change takes effect within
    that window; `forget()` drops them at once on the replica that changed one.
    """

    def __init__(
        self,
        directory: UserDirectory,
        *,
        auto_provision: bool,
        cache_seconds: float,
    ) -> None:
        self._directory = directory
        self._auto_provision = auto_provision
        self._cache_seconds = cache_seconds
        self._cache: dict[str, tuple[float, Principal | AuthError]] = {}
        # Bumped by forget(): a lookup that began before it holds what the
        # database said before the change, and must not be remembered.
        self._generation = 0

    async def resolve(self, claims: Mapping[str, Any]) -> Principal:
        """
        The principal for a validated token's claims.

        Raises:
            UserDisabled: The subject's user is disabled.
            UnknownUser: The subject is unknown and auto-provisioning is off.
        """
        subject = str(claims["sub"])
        cached = self._cache.get(subject)
        if cached is not None and cached[0] > time.monotonic():
            outcome = cached[1]
        else:
            generation = self._generation
            outcome = await self._lookup(subject, claims)
            if generation == self._generation:
                self._cache[subject] = (time.monotonic() + self._cache_seconds, outcome)
        if isinstance(outcome, AuthError):
            raise outcome
        return outcome

    def forget(self, user_id: uuid.UUID | None = None) -> None:
        """Drop remembered results -- one user's, or every one."""
        self._generation += 1
        if user_id is None:
            self._cache.clear()
            return
        for subject, (_, outcome) in list(self._cache.items()):
            if isinstance(outcome, Principal) and outcome.user_id == user_id:
                del self._cache[subject]
        # A disabled user is remembered as an error that names no user id.
        self._cache = {
            subject: entry for subject, entry in self._cache.items()
            if not isinstance(entry[1], AuthError)
        }

    async def _lookup(self, subject: str, claims: Mapping[str, Any]) -> Principal | AuthError:
        """Resolve a subject through the directory, provisioning if allowed."""
        email = claims.get("email") if isinstance(claims.get("email"), str) else None
        entry = await self._directory.find(subject)
        if entry is None:
            if not self._auto_provision:
                return UnknownUser()
            entry = await self._directory.provision(
                subject, email, display_name_from_claims(claims),
            )
        if entry.disabled and entry.user_id != OWNER_USER_ID:
            return UserDisabled()
        await self._directory.touch(entry.user_id, email)
        return Principal(
            user_id=entry.user_id,
            subject=subject,
            is_admin=entry.grant is None
            and (entry.role == "admin" or entry.user_id == OWNER_USER_ID),
            grant=entry.grant,
        )


_resolver: PrincipalResolver | None = None


def init_principal_resolver(resolver: PrincipalResolver) -> PrincipalResolver:
    """Install the application's resolver (server.py, once per app)."""
    global _resolver
    _resolver = resolver
    return resolver


def get_principal_resolver() -> PrincipalResolver | None:
    """The application's resolver, for code that changes a user and must
    drop what it remembers about them (forget())."""
    return _resolver
