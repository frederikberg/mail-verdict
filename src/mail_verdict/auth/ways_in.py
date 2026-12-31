"""
A person's ways in: making, using, adding and removing them.

A way in (`openers`) is a secret somebody holds -- a set-up phone or browser,
the Mail Key, an agent key, or the server itself for a person in custody --
and what that secret opens: the person's key, sealed to it. Only the keeper
(keeper/) ever opens one. This module asks it, and commits what it answers:

- `set_up` makes a person's keys with a first device and the Mail Key;
- `unlock` shows a secret, which refills a keeper that lost the keys, and
  issues the device session a device presents with every request;
- `add_device`, `request_approval` and `approve` let another device in, each
  with the secret of a way in that exists;
- `change` gives the person a new key without the removed ways in, and with
  `renew` new keys for everything stored ("change all locks");
- `place_in_custody` and `settle` hold a person the operator set up until
  they have two proven ways in of their own.

What the keeper makes goes with one version of the person's key, and the locks
may change while it is made. So it is stored through `_storing`, which holds
that version until the transaction ends or raises `_Overtaken`, and
`_from_the_start` runs the step again. `change` looks the other way: it is
committed only if the rows it was made from are still all there are.

A secret arrives sealed to the keeper (phones), or readable and is sealed here
(a browser's cookie, a Mail Key, an agent key). The rows carry check values
made with the person's key, so one written into the database from outside is
refused; `change` drops such a row instead of failing on it for ever.

A device's way in names the sign-in it is used with (`openers.sign_in_id`):
removing the device ends that sign-in with it.

docs/unlock.md is the contract the routes in api/unlock.py keep.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import secrets
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import TYPE_CHECKING, Any, Concatenate

from mail_verdict_keeper.client import (
    LockedError,
    OutdatedError,
    RejectedError,
    UnreachableError,
    Version,
    seal_secret,
)
from mail_verdict_keeper.sealing import b64, opener_pair, public_half, unb64
from sqlalchemy import delete, exists, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from mail_verdict.auth import mail_key
from mail_verdict.auth.sign_ins import revoke_sign_ins
from mail_verdict.core.encryption import decrypt, encrypt
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    AccountKey,
    DavAccount,
    DeviceApproval,
    DeviceSession,
    KeyHolder,
    Opener,
    PersonKey,
    PushSubscription,
    SignIn,
    UnlockEvent,
    User,
    UserIdentity,
)
from mail_verdict.seal.codec import KEY_ID_LEN
from mail_verdict.seal.errors import PersonLocked
from mail_verdict.seal.keeper import (
    KeyService,
    held_version,
    key_items,
    key_rows,
    new_key_names,
)
from mail_verdict.seal.keys import ring_for, unlocked, unsealed

if TYPE_CHECKING:
    from mail_verdict.api.event_ring import EventRing

logger = logging.getLogger(__name__)

DEVICE_KINDS = ("phone", "browser")
VISIT = timedelta(hours=12)
APPROVAL_LIFETIME = timedelta(minutes=10)
DIGIT_ENTRIES = 3
WAITING_AT_ONCE = 5
AGENT_KEY_PREFIX = "mvk1"
_SECRET_BYTES = 32
_CHANGED = re.compile(r"^(?:way in|entry) '([0-9a-f-]{36})' was changed$")
_ATTEMPTS = 6
# What a second set-up of the same person, or of the same device, runs into.
_ONE_PERSON = ("key_holders_pkey", "uq_person_keys_current", "openers_pkey")


class Refused(Exception):
    """No such way in, or the secret does not open it. One answer for both."""


class ProofRefused(Exception):
    """The secret shown again for a sensitive step is not this device's."""


class TransportChanged(Exception):
    """The keeper copy a secret was sealed to is gone: seal it again."""


class Unreachable(Exception):
    """The keeper does not answer."""


class AlreadySetUp(Exception):
    """The person has keys; this device is a new one."""


class LastWayIn(Exception):
    """Removing it would leave the person without any way in."""


class WrongDigits(Exception):
    """Other digits than the waiting device shows."""

    def __init__(self, left: int) -> None:
        super().__init__("wrong digits")
        self.left = left


class NotFound(Exception):
    """No such approval, device or key of this person."""


class _Overtaken(Exception):
    """The person's key is another one than the one read: read again."""

    def __init__(self, person: uuid.UUID) -> None:
        super().__init__()
        self.person = person


@dataclass(frozen=True)
class SealedSecret:
    """A secret as a phone sends it: sealed to one copy of the keeper."""

    copy: str
    secret: str
    classic: bool = False

    def fields(self) -> dict[str, Any]:
        """The three fields as a keeper request carries them."""
        return {"copy": self.copy, "secret": self.secret, "classic": self.classic}


# A secret sealed by a phone, or one that reached this server readable.
Secret = SealedSecret | bytes


@dataclass(frozen=True)
class Issued:
    """What a device gets when it was let in."""

    user_id: uuid.UUID
    opener_id: uuid.UUID
    session: str | None = None
    expires_at: datetime | None = None
    secret: bytes | None = None
    mail_key: str | None = None


@dataclass(frozen=True)
class Asked:
    """A device waiting for approval, as it is told."""

    id: uuid.UUID
    digits: str
    copy: str
    expires_at: datetime
    secret: bytes | None


@dataclass
class _Rows:
    """Everything of one person the keeper is shown."""

    holder: KeyHolder
    openers: list[Opener]
    sessions: list[DeviceSession]
    person_keys: list[PersonKey]
    account_keys: list[AccountKey]
    # The person's access keys that were not signed out: full or scoped, by subject.
    access: dict[str, str]

    @property
    def version(self) -> Version:
        return Version(self.holder.generation, self.holder.key_id)

    @property
    def ids(self) -> set[uuid.UUID]:
        """Every row a key change has to reach."""
        return {
            *(o.id for o in self.openers), *(s.id for s in self.sessions),
            *(k.id for k in self.person_keys), *(k.id for k in self.account_keys),
        }

    def way(self, kind: str) -> Opener | None:
        """The newest way in of one kind."""
        found = [o for o in self.openers if o.kind == kind]
        return max(found, key=lambda o: o.created_at) if found else None

    def unlocks(self, way: Opener) -> bool:
        """Whether a way in still counts as one. An agent's does for as long as
        its key goes with an access key of the person that has full access."""
        return way.kind != "agent" or any(
            s.opener_id == way.id and self.access.get(s.access_subject or "") == "full"
            for s in self.sessions
        )

    @property
    def is_unfinished(self) -> bool:
        """Whether a set-up was made that no device ever came back from: a new
        set-up takes its place. Never so once the person has an account, or
        after its device was removed: what is stored then opens with the ways
        in that are left and with nothing else."""
        return (
            not self.account_keys and self.way("custody") is None
            and any(o.kind in DEVICE_KINDS for o in self.openers)
            and not any(o.last_used_at for o in self.openers)
        )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _entry(way: Opener) -> dict[str, str]:
    """A way in as the keeper is shown it."""
    return {
        "id": str(way.id), "public": b64(way.public), "sealed": b64(way.sealed),
        "tag": b64(way.tag),
    }


def _url64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def token_hash(token: str | bytes) -> bytes:
    """What is stored of a session token or an agent key's secret."""
    return hashlib.sha256(token.encode() if isinstance(token, str) else token).digest()


def session_entry(
    session_id: uuid.UUID, opener_id: uuid.UUID | None, hashed: bytes, subject: str | None,
    expires_at: datetime | None, tag: bytes | None = None,
) -> dict[str, str]:
    """A device session as the keeper tags it: whose way in it belongs to,
    what its token hashes to, which sign-in it is limited to and when it ends.
    Changing any of them in the database voids the tag."""
    value = ".".join([
        str(opener_id) if opener_id else "-", _url64(hashed),
        _url64(subject.encode()) if subject else "-",
        str(int(expires_at.timestamp())) if expires_at else "0",
    ])
    entry = {"kind": "session", "id": str(session_id), "value": value}
    if tag is not None:
        entry["tag"] = tag.decode()
    return entry


def entry_of(row: DeviceSession) -> dict[str, str]:
    """A stored session as the keeper checks it."""
    return session_entry(
        row.id, row.opener_id, row.token_hash, row.access_subject, row.expires_at, row.tag,
    )


def parse_agent_key(text: str) -> tuple[uuid.UUID, bytes] | None:
    """The session id and the secret of an agent key, or None for anything else."""
    parts = text.strip().split(".")
    if len(parts) != 3 or parts[0] != AGENT_KEY_PREFIX:
        return None
    try:
        secret = base64.urlsafe_b64decode(parts[2] + "=" * (-len(parts[2]) % 4))
        return uuid.UUID(hex=parts[1]), secret
    except ValueError:
        return None


def _from_the_start[**P, T](
    step: Callable[Concatenate[WaysIn, P], Awaitable[T]],
) -> Callable[Concatenate[WaysIn, P], Awaitable[T]]:
    """Run a step again when the person's key changed under it. A database
    that stays behind the keeper, as after a failover that lost a change, is
    no word about anybody's secret: `Unreachable`, try later."""

    @wraps(step)
    async def run(self: WaysIn, *args: P.args, **kwargs: P.kwargs) -> T:
        person = None
        for _ in range(_ATTEMPTS):
            try:
                return await step(self, *args, **kwargs)
            except _Overtaken as overtaken:
                person = overtaken.person
        logger.error("The database is behind the keeper about a person's key",
                     extra={"user_id": str(person)})
        raise Unreachable

    return run


class WaysIn:
    """Every person's ways in, through the keeper."""

    def __init__(
        self, db: DatabaseConnection, keys: KeyService, instance_key: str,
        events: EventRing | None,
    ) -> None:
        """
        Args:
            db: Database connection, to the primary
            keys: The process's key service
            instance_key: `security.encryption_key`, for what belongs to nobody
            events: Live updates to clients
        """
        self._db, self._keys, self._instance_key, self._events = db, keys, instance_key, events
        self._locked_since: dict[uuid.UUID, datetime] = {}
        # Called when all locks of a person were changed: what is stored is
        # sealed again from then on (auth/background.py).
        self.on_renewed: Callable[[uuid.UUID], None] | None = None
        # Called when a device asked to be let in or was answered
        # (alerts/device_approvals.py).
        self.on_approvals: Callable[[uuid.UUID], None] | None = None

    # --- what the keeper is asked ----------------------------------------------------------

    async def _ask(self, path: str, rows: _Rows, **fields: Any) -> dict[str, Any]:
        """One request about a person, with the keeper's answers as this module's errors.

        Raises:
            RejectedError: 422 alone: something shown does not open or fit
            _Overtaken: The rows are of an earlier version of the key
        """
        try:
            return await self._keys.client.request(
                path, str(rows.holder.id), rows.version, **fields,
            )
        except LockedError as error:
            raise PersonLocked("the person's keys are locked") from error
        except UnreachableError as error:
            raise Unreachable from error
        except OutdatedError as error:
            raise _Overtaken(rows.holder.id) from error
        except RejectedError as error:
            if error.status == 421:
                raise TransportChanged from error
            if error.status != 422:
                logger.error("The keeper did not take a request",
                             extra={"path": path, "status": error.status})
                raise Unreachable from error
            raise

    async def _seal(
        self, person: uuid.UUID, opener_id: uuid.UUID, secret: Secret, copy: str | None = None,
    ) -> SealedSecret:
        """A secret sealed to the keeper, to `copy` if one is named."""
        if isinstance(secret, SealedSecret):
            if copy is not None and secret.copy != copy:
                raise TransportChanged
            return secret
        try:
            transport = await self._keys.client.transport(copy)
        except (LockedError, UnreachableError) as error:
            raise Unreachable from error
        except RejectedError as error:
            raise TransportChanged from error
        return SealedSecret(**seal_secret(
            self._keys.client.arena, transport, str(person), str(opener_id), secret,
        ))

    async def _seal_two(
        self, person: uuid.UUID, first: tuple[uuid.UUID, Secret], second: tuple[uuid.UUID, Secret],
    ) -> tuple[SealedSecret, SealedSecret]:
        """Two secrets of one request, sealed to the same copy."""
        named = next((s.copy for _, s in (first, second) if isinstance(s, SealedSecret)), None)
        one = await self._seal(person, *first, named)
        return one, await self._seal(person, *second, one.copy)

    async def _load(
        self, session: AsyncSession, user_id: uuid.UUID, *, changing: bool = False,
    ) -> _Rows | None:
        """A person's key rows, or None for somebody who has none. Labels stay
        unread: they are sealed, and this runs for locked people too. With
        `changing`, what others are storing for the person is waited for and
        nothing more is stored until the transaction ends."""
        holder = await session.get(
            KeyHolder, user_id, with_for_update={"key_share": True} if changing else None,
        )
        if holder is None:
            return None
        openers = await session.scalars(
            select(Opener).where(Opener.user_id == user_id)
            .options(defer(Opener.label, raiseload=True))
        )
        sessions = await session.scalars(
            select(DeviceSession).where(DeviceSession.user_id == user_id)
        )
        person_keys = await session.scalars(select(PersonKey).where(PersonKey.user_id == user_id))
        account_keys = await session.scalars(select(AccountKey).where(or_(
            AccountKey.account_id.in_(
                select(Account.id).where(Account.key_holder_id == user_id)
            ),
            AccountKey.dav_account_id.in_(
                select(DavAccount.id).where(DavAccount.key_holder_id == user_id)
            ),
        )))
        access = await session.execute(
            select(UserIdentity.subject, UserIdentity.access)
            .where(UserIdentity.user_id == user_id, ~exists().where(
                SignIn.kind == "machine", SignIn.handle == UserIdentity.subject,
                SignIn.revoked_at.is_not(None),
            ))
        )
        return _Rows(
            holder, list(openers), list(sessions), list(person_keys), list(account_keys),
            dict(access.tuples().all()),
        )

    async def rows(self, user_id: uuid.UUID) -> _Rows | None:
        """A person's key rows as they are now, all of one moment: a change
        committed between two reads would look like altered rows."""
        async with self._db.session() as session:
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            return await self._load(session, user_id)

    @asynccontextmanager
    async def _storing(self, rows: _Rows) -> AsyncIterator[AsyncSession]:
        """The transaction for what the keeper made from `rows`. No key change
        is committed until it ends.

        Raises:
            _Overtaken: One was, since `rows` were read
        """
        async with self._db.session() as session:
            if await held_version(session, rows.holder.id) != rows.version:
                raise _Overtaken(rows.holder.id)
            yield session

    async def _in_step(self, user_id: uuid.UUID) -> None:
        """Have every process fetch what changed, this one before it answers."""
        await self._keys.announce()
        await self._keys.refresh()

    async def _changed(self, user_id: uuid.UUID) -> None:
        """Tell the person's devices that their lists of ways in changed."""
        event_ring = self._events
        if event_ring is not None:
            await event_ring.add(user_id, "devices.changed", {})

    async def note(self, user_id: uuid.UUID, locked: bool) -> None:
        """The key service's word that somebody was locked or unlocked here."""
        if locked:
            self._locked_since.setdefault(user_id, _now())
        else:
            self._locked_since.pop(user_id, None)
            await self._note_open([user_id])

    async def note_open(self) -> None:
        """Write down that everybody who is unlocked still is, every minute:
        what is left of it after an outage is when work on their mail stopped."""
        await self._note_open(unlocked().people())

    async def _note_open(self, people: Sequence[uuid.UUID]) -> None:
        if people:
            async with self._db.session() as session:
                await session.execute(
                    update(User).where(User.id.in_(people)).values(last_open_at=_now())
                )

    async def recall_locked_since(self) -> None:
        """At start: since when those are locked whom no keeper could give
        back. Nobody told this process, it was not running."""
        async with self._db.session() as session:
            rows = (await session.execute(
                select(User.id, User.last_open_at).join(KeyHolder, KeyHolder.id == User.id)
                .where(User.last_open_at.is_not(None))
            )).tuples().all()
        for user_id, last_open in rows:
            if last_open is not None and unlocked().vault_of(user_id) is None:
                self._locked_since.setdefault(user_id, last_open)

    def locked_since(self, user_id: uuid.UUID) -> datetime | None:
        """Since when nothing was done with the person's mail, while they are
        locked: the last moment this server had their keys, across a restart
        to the minute."""
        return self._locked_since.get(user_id)

    def wanted(self, user_id: uuid.UUID) -> bool:
        """Whether one of the person's devices should unlock now: the server
        or the keeper is without their keys."""
        return (
            unlocked().vault_of(user_id) is None or user_id in self._keys.missing_in_keeper
        )

    # --- first set-up ----------------------------------------------------------------------

    async def set_up(
        self, user_id: uuid.UUID, kind: str, label: str | None, opener_id: uuid.UUID,
        secret: Secret | None, sign_in_id: uuid.UUID | None = None,
    ) -> Issued:
        """
        Make a person's keys with this device as the first way in, and the
        Mail Key. For a person in custody: add the device and make the key.

        Args:
            user_id: The person
            kind: `phone` or `browser`
            label: What the device calls itself
            opener_id: Id of the new way in
            secret: A phone's sealed secret; None for a browser, whose secret
                is made here and returned for its cookie
            sign_in_id: The sign-in the device asks with

        Raises:
            AlreadySetUp: The person has keys that were used
        """
        rows = await self.rows(user_id)
        if rows is not None:
            if secret is not None and any(o.id == opener_id for o in rows.openers):
                user, token, expires = await self.unlock(opener_id, secret, want_session=True)
                return Issued(user, opener_id, token, expires)
            custody = rows.way("custody")
            if custody is not None:
                try:
                    issued = await self._let_in(
                        user_id, custody.id, self._held(custody), kind, label, opener_id, secret,
                        sign_in_id=sign_in_id,
                    )
                    text = await self._make_mail_key(user_id, custody.id, self._held(custody))
                except (Refused, ProofRefused) as error:
                    # Another device of theirs ended the custody in this very moment.
                    raise AlreadySetUp from error
                await self.settle(user_id)
                return Issued(**{**vars(issued), "mail_key": text})
            if not rows.is_unfinished:
                raise AlreadySetUp
        own = None if secret is not None else os.urandom(_SECRET_BYTES)
        made: Secret = secret if own is None else own  # type: ignore[assignment]
        text, mail_secret = mail_key.new()
        mail_id, session_id, token = uuid.uuid4(), uuid.uuid4(), secrets.token_urlsafe(32)
        try:
            async with self._db.session() as session:
                if rows is not None:
                    # A set-up nobody ever used gives way to this one. Held
                    # before the keeper is asked: from then on it refuses the
                    # version before, so there is no way back.
                    rows = await self._load(session, user_id, changing=True)
                    if rows is None or not rows.is_unfinished:
                        raise AlreadySetUp
                first, second = await self._seal_two(
                    user_id, (opener_id, made), (mail_id, mail_secret),
                )
                entry, tagged, version, wrapped = await self._create(
                    user_id, opener_id, first,
                    [session_entry(session_id, opener_id, token_hash(token), None, None)],
                    1 if rows is None else rows.holder.generation + 1,
                )
                try:
                    added = await self._keys.client.request(
                        "/openers/add", str(user_id), version, opener=str(mail_id), tag=[],
                        approver={
                            "entry": entry, "secret": first.secret, "classic": first.classic,
                        },
                        **second.fields(),
                    )
                except (OutdatedError, LockedError) as error:
                    raise AlreadySetUp from error
                except RejectedError as error:
                    raise TransportChanged from error
                if rows is None:
                    session.add(KeyHolder(
                        id=user_id, generation=version.generation, key_id=version.key_id,
                    ))
                else:
                    await session.execute(delete(Opener).where(Opener.user_id == user_id))
                    await session.execute(delete(PersonKey).where(PersonKey.user_id == user_id))
                    await session.execute(
                        update(KeyHolder).where(KeyHolder.id == user_id)
                        .values(generation=version.generation, key_id=version.key_id)
                    )
                session.add_all(
                    PersonKey(user_id=user_id, **row)
                    for row in key_rows(wrapped["names"], wrapped["wrapped"])
                )
                session.add(_opener(
                    opener_id, user_id, kind, entry, proven_at=_now(), sign_in_id=sign_in_id,
                ))
                session.add(_opener(mail_id, user_id, "mail_key", added["opener"]))
                await session.flush()
                session.add(DeviceSession(
                    id=session_id, user_id=user_id, opener_id=opener_id,
                    token_hash=token_hash(token), tag=tagged[0]["tag"].encode(),
                ))
                session.add(UnlockEvent(
                    user_id=user_id, opener_id=opener_id, opener_kind=kind, cause="enrolment",
                ))
        except IntegrityError as error:
            if not _violates(error, *_ONE_PERSON):
                raise
            raise AlreadySetUp from error
        await self._in_step(user_id)
        await self._label(user_id, opener_id, label)
        return Issued(
            user_id, opener_id, token, None, own, text,
        )

    async def _create(
        self, user_id: uuid.UUID, opener_id: uuid.UUID, sealed: SealedSecret,
        tags: list[dict[str, str]], generation: int = 1,
    ) -> tuple[dict[str, str], list[dict[str, str]], Version, dict[str, Any]]:
        """A new person key with its first way in and the person's own keys,
        none of it stored yet. The keeper takes another key for a person only
        under a generation above the ones it has heard of."""
        person = str(user_id)
        try:
            made = await self._keys.client.call("/create", {
                "person": person, "generation": generation, "opener": str(opener_id),
                "tag": tags,
                **sealed.fields(),
            })
            version = Version(made["generation"], made["key_id"])
            names = new_key_names()
            reply = await self._keys.client.request(
                "/keys/new", person, version, items=key_items("person", names),
            )
        except OutdatedError as error:
            # Somebody else set the person up in this very moment.
            raise AlreadySetUp from error
        except (LockedError, UnreachableError) as error:
            raise Unreachable from error
        except RejectedError as error:
            raise TransportChanged from error
        return made["opener"], made["tagged"], version, {
            "names": names, "wrapped": reply["wrapped"],
        }

    async def _label(self, user_id: uuid.UUID, opener_id: uuid.UUID, label: str | None) -> None:
        """Store what a device calls itself, sealed with its person's key."""
        ring = ring_for(user_id, frozenset())
        if label is None or ring is None:
            return
        with unsealed(ring):
            async with self._db.session() as session:
                await session.execute(
                    update(Opener).where(Opener.id == opener_id).values(label=label[:200])
                )

    # --- unlocking -------------------------------------------------------------------------

    @_from_the_start
    async def unlock(
        self, opener_id: uuid.UUID, secret: Secret, *, want_session: bool = False,
    ) -> tuple[uuid.UUID, str | None, datetime | None]:
        """
        Show a way in's secret: the keeper holds the person's key afterwards.

        Args:
            opener_id: The way in
            secret: Its secret
            want_session: Issue a device session, ending the one before

        Returns:
            The person, and the session token with its end if one was issued

        Raises:
            Refused: No such way in, an ended one, an agent's whose access
                key is gone or limited, or not its secret. A device that is
                told so forgets its secret
            Unreachable: The keeper does not answer, or not for these rows
        """
        async with self._db.session() as session:
            owner = await session.scalar(select(Opener.user_id).where(Opener.id == opener_id))
        rows = None if owner is None else await self.rows(owner)
        way = None if rows is None else next((o for o in rows.openers if o.id == opener_id), None)
        if (
            way is None or rows is None or way.kind == "custody" or _ended(way)
            or not rows.unlocks(way)
        ):
            raise Refused
        user_id = way.user_id
        issue = want_session and way.kind in DEVICE_KINDS
        session_id, token = uuid.uuid4(), secrets.token_urlsafe(32)
        tags = [
            session_entry(session_id, way.id, token_hash(token), None, way.expires_at),
        ] if issue else []
        cold = self.wanted(user_id)
        sealed = await self._seal(user_id, way.id, secret)
        try:
            reply = await self._ask("/unlock", rows, entry=_entry(way), tag=tags, **sealed.fields())
        except RejectedError as error:
            raise Refused from error
        async with self._storing(rows) as session:
            await session.execute(
                update(Opener).where(Opener.id == way.id).values(last_used_at=_now())
            )
            if issue:
                await session.execute(
                    delete(DeviceSession).where(DeviceSession.opener_id == way.id)
                )
                session.add(DeviceSession(
                    id=session_id, user_id=user_id, opener_id=way.id,
                    token_hash=token_hash(token), tag=reply["tagged"][0]["tag"].encode(),
                    expires_at=way.expires_at,
                ))
            if cold:
                session.add(UnlockEvent(
                    user_id=user_id, opener_id=way.id, opener_kind=way.kind, cause="cold_start",
                    locked_since=self._locked_since.get(user_id),
                ))
        await self._in_step(user_id)
        await self.settle(user_id)
        return user_id, token if issue else None, way.expires_at

    @_from_the_start
    async def prove(self, user_id: uuid.UUID, opener_id: uuid.UUID, secret: Secret) -> bool:
        """
        Have a way in show that it still opens, and repair its entry if not.

        Returns:
            Whether the stored entry opened as it was

        Raises:
            ProofRefused: Not this way in's secret
            PersonLocked: The keeper is without the person's key
        """
        rows = await self.rows(user_id)
        way = None if rows is None else next((o for o in rows.openers if o.id == opener_id), None)
        if rows is None or way is None or way.kind == "custody" or _ended(way):
            raise ProofRefused
        sealed = await self._seal(user_id, way.id, secret)
        try:
            reply = await self._ask("/drill", rows, entry=_entry(way), **sealed.fields())
        except RejectedError as error:
            raise ProofRefused from error
        values: dict[str, Any] = {"proven_at": _now(), "last_used_at": _now()}
        if not reply["opens"]:
            repaired = reply["opener"]
            values |= {"sealed": unb64(repaired["sealed"]), "tag": unb64(repaired["tag"])}
            logger.warning("A way in did not open and was sealed again",
                           extra={"user_id": str(user_id)})
        async with self._storing(rows) as session:
            await session.execute(update(Opener).where(Opener.id == way.id).values(**values))
        return bool(reply["opens"])

    async def drill(self, user_id: uuid.UUID, opener_id: uuid.UUID, secret: Secret) -> bool:
        """`prove`, written into the person's list of unlocks."""
        opens = await self.prove(user_id, opener_id, secret)
        async with self._db.session() as session:
            kind = await session.scalar(select(Opener.kind).where(Opener.id == opener_id))
            session.add(UnlockEvent(
                user_id=user_id, opener_id=opener_id, opener_kind=kind, cause="drill",
            ))
        return opens

    # --- another way in --------------------------------------------------------------------

    async def _add(
        self, rows: _Rows, approver: Opener, approver_secret: Secret, new_id: uuid.UUID,
        new_secret: Secret, tags: list[dict[str, str]],
    ) -> tuple[dict[str, str], list[dict[str, str]]]:
        """A new way in, let in by one that exists and shows its secret. The
        keeper is unlocked with the approver first, so this works for a locked
        person too.

        Raises:
            Refused: Not the approver's secret
        """
        user_id = rows.holder.id
        if approver.user_id != user_id or _ended(approver):
            raise Refused
        shown, new = await self._seal_two(
            user_id, (approver.id, approver_secret), (new_id, new_secret),
        )
        try:
            await self._ask("/unlock", rows, entry=_entry(approver), tag=[], **shown.fields())
            reply = await self._ask(
                "/openers/add", rows, opener=str(new_id), tag=tags, **new.fields(),
                approver={
                    "entry": _entry(approver), "secret": shown.secret, "classic": shown.classic,
                },
            )
        except RejectedError as error:
            raise Refused from error
        return reply["opener"], reply["tagged"]

    async def add_device(
        self, user_id: uuid.UUID, approver_id: uuid.UUID, approver_secret: Secret, kind: str,
        label: str | None, opener_id: uuid.UUID, secret: Secret | None, *, visit: bool = False,
        sign_in_id: uuid.UUID | None = None,
    ) -> Issued:
        """
        Let a device in with the secret of a way in that exists, and give it
        a session.

        Raises:
            Refused: No such approver, or not its secret
        """
        issued = await self._let_in(
            user_id, approver_id, approver_secret, kind, label, opener_id, secret, visit=visit,
            sign_in_id=sign_in_id,
        )
        await self.settle(user_id)
        return issued

    @_from_the_start
    async def _let_in(
        self, user_id: uuid.UUID, approver_id: uuid.UUID, approver_secret: Secret, kind: str,
        label: str | None, opener_id: uuid.UUID, secret: Secret | None, *, visit: bool = False,
        sign_in_id: uuid.UUID | None = None,
    ) -> Issued:
        """`add_device`, with nothing settled yet."""
        rows = await self.rows(user_id)
        approver = None if rows is None else next(
            (o for o in rows.openers if o.id == approver_id), None,
        )
        if rows is None or approver is None:
            raise Refused
        own = None if secret is not None else os.urandom(_SECRET_BYTES)
        made: Secret = secret if own is None else own  # type: ignore[assignment]
        expires = _now() + VISIT if visit else None
        session_id, token = uuid.uuid4(), secrets.token_urlsafe(32)
        cold = self.wanted(user_id)
        entry, tagged = await self._add(
            rows, approver, approver_secret, opener_id, made,
            [session_entry(session_id, opener_id, token_hash(token), None, expires)],
        )
        try:
            async with self._storing(rows) as session:
                session.add(_opener(
                    opener_id, user_id, kind, entry, proven_at=_now(), expires_at=expires,
                    sign_in_id=sign_in_id,
                ))
                await session.flush()
                session.add(DeviceSession(
                    id=session_id, user_id=user_id, opener_id=opener_id,
                    token_hash=token_hash(token), tag=tagged[0]["tag"].encode(),
                    expires_at=expires,
                ))
                session.add(UnlockEvent(
                    user_id=user_id, opener_id=opener_id, opener_kind=kind,
                    cause="cold_start" if cold else "enrolment",
                    locked_since=self._locked_since.get(user_id) if cold else None,
                ))
                if approver.kind == "mail_key":
                    await session.execute(
                        update(Opener).where(Opener.id == approver.id)
                        .values(proven_at=_now(), last_used_at=_now())
                    )
        except IntegrityError as error:
            if not _violates(error, "openers_pkey"):
                raise
            raise Refused from error
        await self._in_step(user_id)
        await self._label(user_id, opener_id, label)
        await self._changed(user_id)
        return Issued(user_id, opener_id, token, expires, own)

    async def by_mail_key(self, user_id: uuid.UUID, text: str) -> tuple[uuid.UUID, bytes]:
        """The person's Mail Key way in and the secret a typed key stands for.
        There are two for as long as a replacement is not finished, and either
        opens: the public half says whose secret it is.

        Raises:
            Refused: Not a Mail Key, or the person has none
        """
        try:
            secret = mail_key.read(text)
        except mail_key.NotAMailKey as error:
            raise Refused from error
        rows = await self.rows(user_id)
        arena = self._keys.client.arena
        with arena.scratch(len(secret)) as shown:
            shown.view[:] = secret
            with opener_pair(arena, shown, str(user_id)).dropping() as pair:
                public = public_half(pair)
        for way in rows.openers if rows is not None else ():
            if way.kind == "mail_key" and way.public == public:
                return way.id, secret
        raise Refused

    async def request_approval(
        self, user_id: uuid.UUID, sign_in_id: uuid.UUID | None, kind: str, label: str | None,
        opener_id: uuid.UUID, secret: Secret | None, *, visit: bool,
    ) -> Asked:
        """
        Have a new device wait for one that is set up to let it in.

        Raises:
            Refused: The person has no keys, or too many devices wait already
        """
        if await self.rows(user_id) is None:
            raise Refused
        own = None if secret is not None else os.urandom(_SECRET_BYTES)
        made: Secret = secret if own is None else own  # type: ignore[assignment]
        sealed = await self._seal(user_id, opener_id, made)
        expires = _now() + APPROVAL_LIFETIME
        digits = f"{secrets.randbelow(100):02d}"
        try:
            async with self._db.session() as session:
                await session.execute(delete(DeviceApproval).where(
                    DeviceApproval.user_id == user_id, DeviceApproval.expires_at < _now(),
                ))
                waiting = await session.scalars(select(DeviceApproval.id).where(
                    DeviceApproval.user_id == user_id, DeviceApproval.state == "waiting",
                ))
                if len(waiting.all()) >= WAITING_AT_ONCE:
                    raise Refused
                session.add(DeviceApproval(
                    id=opener_id, user_id=user_id, sign_in_id=sign_in_id, kind=kind,
                    label=encrypt(label[:200], self._instance_key) if label else None,
                    is_visit=visit, digits=digits, copy=sealed.copy,
                    secret=unb64(sealed.secret), is_classic=sealed.classic, expires_at=expires,
                ))
        except IntegrityError as error:
            if not _violates(error, "device_approvals_pkey"):
                raise
            raise Refused from error
        event_ring = self._events
        if event_ring is not None:
            await event_ring.add(user_id, "devices.approval", {"id": str(opener_id)})
        self.approvals_changed(user_id)
        return Asked(opener_id, digits, sealed.copy, expires, own)

    @_from_the_start
    async def approve(
        self, user_id: uuid.UUID, approval_id: uuid.UUID, digits: str, approver_id: uuid.UUID,
        approver_secret: Secret,
    ) -> None:
        """
        Let a waiting device in. The caller's own keys are bound: the new
        device's label is sealed with them.

        Raises:
            NotFound: Nothing waits under this id
            WrongDigits: Other digits; after a few the device is refused
            ProofRefused: Not the approving device's secret
            TransportChanged: The keeper restarted since the device asked
        """
        async with self._db.session() as session:
            waiting = await session.get(DeviceApproval, approval_id, with_for_update=True)
            if waiting is None or waiting.user_id != user_id or waiting.expires_at < _now():
                raise NotFound
            if waiting.state == "approved":
                return
            if waiting.state != "waiting":
                raise NotFound
            if not secrets.compare_digest(waiting.digits, digits):
                waiting.wrong_digits += 1
                left = DIGIT_ENTRIES - waiting.wrong_digits
                if left <= 0:
                    waiting.state = "refused"
                await session.commit()
                if left <= 0:
                    self.approvals_changed(user_id)
                raise WrongDigits(max(left, 0))
            asked = SealedSecret(waiting.copy, b64(waiting.secret), waiting.is_classic)
            kind, visit, raw_label = waiting.kind, waiting.is_visit, waiting.label
            sign_in_id = waiting.sign_in_id
        rows = await self.rows(user_id)
        approver = None if rows is None else next(
            (o for o in rows.openers if o.id == approver_id and o.kind in DEVICE_KINDS), None,
        )
        if rows is None or approver is None:
            raise ProofRefused
        try:
            entry, _ = await self._add(rows, approver, approver_secret, approval_id, asked, [])
        except Refused as error:
            raise ProofRefused from error
        except TransportChanged:
            await self._decide(approval_id, "refused")
            self.approvals_changed(user_id)
            raise
        expires = _now() + VISIT if visit else None
        label = decrypt(raw_label, self._instance_key) if raw_label else None
        async with self._storing(rows) as session:
            session.add(_opener(
                approval_id, user_id, kind, entry, proven_at=_now(), expires_at=expires,
                label=label, sign_in_id=sign_in_id,
            ))
            await session.execute(
                update(DeviceApproval).where(DeviceApproval.id == approval_id)
                .values(state="approved")
            )
            session.add(UnlockEvent(
                user_id=user_id, opener_id=approval_id, opener_kind=kind, cause="enrolment",
            ))
        self.approvals_changed(user_id)
        await self._changed(user_id)
        await self.settle(user_id)

    def approvals_changed(self, user_id: uuid.UUID) -> None:
        """A device asks to be let in, or is no longer waiting."""
        if self.on_approvals is not None:
            self.on_approvals(user_id)

    async def _decide(self, approval_id: uuid.UUID, state: str) -> None:
        async with self._db.session() as session:
            await session.execute(
                update(DeviceApproval).where(DeviceApproval.id == approval_id)
                .values(state=state)
            )

    async def refuse(self, user_id: uuid.UUID, approval_id: uuid.UUID) -> None:
        """Say no to a waiting device.

        Raises:
            NotFound: Nothing waits under this id
        """
        async with self._db.session() as session:
            done = await session.execute(
                update(DeviceApproval).where(
                    DeviceApproval.id == approval_id, DeviceApproval.user_id == user_id,
                    DeviceApproval.state == "waiting",
                ).values(state="refused")
            )
        if not done.rowcount:  # type: ignore[attr-defined]
            raise NotFound
        self.approvals_changed(user_id)
        await self._changed(user_id)

    # --- the Mail Key ----------------------------------------------------------------------

    @_from_the_start
    async def _store_mail_key(
        self, user_id: uuid.UUID, approver_id: uuid.UUID, approver_secret: Secret,
    ) -> tuple[str, set[uuid.UUID]]:
        """A new Mail Key beside any before, and the ids of those."""
        rows = await self.rows(user_id)
        approver = None if rows is None else next(
            (o for o in rows.openers if o.id == approver_id), None,
        )
        if rows is None or approver is None:
            raise ProofRefused
        text, secret = mail_key.new()
        new_id = uuid.uuid4()
        try:
            entry, _ = await self._add(rows, approver, approver_secret, new_id, secret, [])
        except Refused as error:
            raise ProofRefused from error
        async with self._storing(rows) as session:
            session.add(_opener(new_id, user_id, "mail_key", entry))
        return text, {o.id for o in rows.openers if o.kind == "mail_key"}

    async def _make_mail_key(
        self, user_id: uuid.UUID, approver_id: uuid.UUID, approver_secret: Secret,
    ) -> str:
        """A new Mail Key in place of any before; not proven yet."""
        text, older = await self._store_mail_key(user_id, approver_id, approver_secret)
        if older:
            await self.change(user_id, remove=older)
        await self._changed(user_id)
        return text

    async def new_mail_key(
        self, user_id: uuid.UUID, device_id: uuid.UUID, device_secret: Secret,
    ) -> str:
        """
        Replace the Mail Key from a set-up device, without the old one.

        Raises:
            ProofRefused: Not the device's secret
        """
        rows = await self.rows(user_id)
        if rows is None or not any(
            o.id == device_id and o.kind in DEVICE_KINDS for o in rows.openers
        ):
            raise ProofRefused
        return await self._make_mail_key(user_id, device_id, device_secret)

    async def prove_mail_key(self, user_id: uuid.UUID, text: str) -> None:
        """
        Count the Mail Key as a way back in: the person showed they have it.

        Raises:
            Refused: Not the person's Mail Key
        """
        way_id, secret = await self.by_mail_key(user_id, text)
        try:
            await self.prove(user_id, way_id, secret)
        except ProofRefused as error:
            raise Refused from error
        await self._changed(user_id)
        await self.settle(user_id)

    # --- agent keys ------------------------------------------------------------------------

    @_from_the_start
    async def new_agent_key(
        self, user_id: uuid.UUID, subject: str, device_id: uuid.UUID, device_secret: Secret,
    ) -> tuple[uuid.UUID, str]:
        """
        Make the key an agent sends with every request, for one access key of
        the person; the one that access key had is removed. An access key with
        full access gets a way in, so its agent unlocks by itself; a limited
        one gets a session only.

        Returns:
            The key's id and its text, which is not stored

        Raises:
            NotFound: The subject is not an access key of this person
            ProofRefused: Not the device's secret
        """
        async with self._db.session() as session:
            identity = await session.scalar(
                select(UserIdentity).where(UserIdentity.subject == subject)
                .options(defer(UserIdentity.label, raiseload=True))
            )
        rows = await self.rows(user_id)
        if identity is None or identity.user_id != user_id or rows is None:
            raise NotFound
        device = next(
            (o for o in rows.openers if o.id == device_id and o.kind in DEVICE_KINDS), None,
        )
        if device is None:
            raise ProofRefused
        before = [s for s in rows.sessions if s.access_subject == subject]
        secret = os.urandom(_SECRET_BYTES)
        session_id = uuid.uuid4()
        opener_id = uuid.uuid4() if identity.access == "full" else None
        tags = [session_entry(session_id, opener_id, token_hash(secret), subject, None)]
        try:
            if opener_id is not None:
                entry, tagged = await self._add(
                    rows, device, device_secret, opener_id, secret, tags,
                )
            else:
                shown = await self._seal(user_id, device.id, device_secret)
                tagged = (await self._ask(
                    "/unlock", rows, entry=_entry(device), tag=tags, **shown.fields(),
                ))["tagged"]
        except (Refused, RejectedError) as error:
            raise ProofRefused from error
        async with self._storing(rows) as session:
            if opener_id is not None:
                session.add(_opener(opener_id, user_id, "agent", entry, proven_at=_now()))
                await session.flush()
            session.add(DeviceSession(
                id=session_id, user_id=user_id, opener_id=opener_id, access_subject=subject,
                token_hash=token_hash(secret), tag=tagged[0]["tag"].encode(),
            ))
        for old in before:
            await self.remove_agent_key(user_id, old.id)
        await self.settle(user_id)
        await self._changed(user_id)
        return session_id, f"{AGENT_KEY_PREFIX}.{session_id.hex}.{_url64(secret)}"

    async def remove_agent_key(self, user_id: uuid.UUID, session_id: uuid.UUID) -> None:
        """Remove an agent key, with its way in if it has one.

        Raises:
            NotFound: No such key of this person
        """
        async with self._db.session() as session:
            row = await session.get(DeviceSession, session_id)
            if row is None or row.user_id != user_id or row.access_subject is None:
                raise NotFound
            opener_id = row.opener_id
            if opener_id is None:
                await session.delete(row)
        if opener_id is not None:
            await self.change(user_id, remove={opener_id})
        await self._changed(user_id)

    # --- removing, and changing the locks ----------------------------------------------------

    async def remove_devices(self, user_id: uuid.UUID, opener_ids: set[uuid.UUID]) -> None:
        """Remove set-up devices with their sign-ins; the person's key changes
        with it.

        Raises:
            NotFound: One is no device of this person
            LastWayIn: No way in would be left
        """
        rows = await self.rows(user_id)
        if rows is None or not opener_ids <= {
            o.id for o in rows.openers if o.kind in DEVICE_KINDS
        }:
            raise NotFound
        await self.change(user_id, remove=opener_ids)
        await self._changed(user_id)

    async def signed_in_as(
        self, user_id: uuid.UUID, opener_id: uuid.UUID, sign_in_id: uuid.UUID,
    ) -> None:
        """A device came with another sign-in than the one known for it: its
        person signed in on it again. The earlier one is over, and what the
        device registered for notifications goes on under the new one."""
        columns = SignIn.kind, SignIn.first_seen_at, SignIn.revoked_at
        async with self._db.session() as session:
            way = (await session.execute(
                select(Opener.sign_in_id).where(Opener.id == opener_id).with_for_update()
            )).one_or_none()
            now = (await session.execute(select(*columns).where(SignIn.id == sign_in_id))).one()
            if way is None or way.sign_in_id == sign_in_id or now.revoked_at is not None:
                return
            before = None if way.sign_in_id is None else (await session.execute(
                select(*columns).where(SignIn.id == way.sign_in_id)
            )).one()
            # A request sent just before does not bring the earlier one back.
            if before is not None and before.revoked_at is None and (
                before.first_seen_at >= now.first_seen_at
            ):
                return
            await session.execute(
                update(Opener).where(Opener.id == opener_id).values(sign_in_id=sign_in_id)
            )
            left = await self._unused_sign_ins(session, user_id, {way.sign_in_id})
            if left:
                await session.execute(
                    update(PushSubscription).where(PushSubscription.sign_in_id.in_(left))
                    .values(sign_in_id=sign_in_id).execution_options(synchronize_session=False)
                )
        if left:
            await revoke_sign_ins(SignIn.id.in_(left))

    async def _unused_sign_ins(
        self, session: AsyncSession, user_id: uuid.UUID, sign_in_ids: set[uuid.UUID | None],
    ) -> set[uuid.UUID]:
        """Those of a person's sign-ins no device of theirs is left for. An
        access key's is never one: it belongs to no device."""
        used = select(Opener.sign_in_id).where(Opener.sign_in_id.is_not(None))
        return set(await session.scalars(select(SignIn.id).where(
            SignIn.id.in_(sign_in_ids - {None}), SignIn.user_id == user_id,
            SignIn.kind != "machine", SignIn.id.not_in(used),
        )))

    async def _end_sign_ins(self, user_id: uuid.UUID, gone: Sequence[Opener]) -> None:
        """End the sign-ins of devices that were removed."""
        async with self._db.session() as session:
            ended = await self._unused_sign_ins(session, user_id, {o.sign_in_id for o in gone})
        if ended:
            await revoke_sign_ins(SignIn.id.in_(ended))

    async def end_session(self, user_id: uuid.UUID, session_id: uuid.UUID) -> None:
        """Sign a device out. A device let in for one visit goes altogether;
        any other stays set up."""
        async with self._db.session() as session:
            row = await session.get(DeviceSession, session_id)
            if row is None or row.user_id != user_id:
                return
            visit = row.expires_at is not None and row.opener_id is not None
            opener_id = row.opener_id
            await session.delete(row)
        if visit and opener_id is not None:
            rows = await self.rows(user_id)
            try:
                await self.change(user_id, remove={opener_id})
            except (LastWayIn, PersonLocked):
                gone = [o for o in rows.openers if o.id == opener_id] if rows else []
                await self._drop_rows(Opener, [opener_id])
                await self._end_sign_ins(user_id, gone)
            await self._changed(user_id)

    async def change(
        self, user_id: uuid.UUID, *, remove: set[uuid.UUID] | frozenset[uuid.UUID] = frozenset(),
        renew: bool = False,
    ) -> None:
        """
        Give a person a new key, sealed to every way in but the removed ones.
        With `renew`, also a new key for their own content and for each of
        their accounts: what is stored is sealed again with them afterwards
        (seal/reseal.py here, the sync service for what it shares).

        Committed where the person's rows are still the ones read; whatever
        was changed or added meanwhile is read again. A way in or session whose
        check value the keeper refuses was written from outside and is deleted.
        An account whose key does not open keeps it as it is: it is unreadable
        already, and must not keep a lost device from being removed.

        Raises:
            LastWayIn: No way in would be left
            PersonLocked: The keeper is without the person's key
            Unreachable: The keeper does not answer, or the database stays
                behind it
        """
        broken: set[uuid.UUID] = set()
        for _ in range(_ATTEMPTS):
            async with self._db.session() as session:
                await session.execute(delete(DeviceSession).where(
                    DeviceSession.user_id == user_id,
                    or_(DeviceSession.expires_at < _now(), DeviceSession.ended_at.is_not(None)),
                ))
            rows = await self.rows(user_id)
            if rows is None:
                raise PersonLocked("the person has no keys")
            if not any(rows.unlocks(o) for o in rows.openers if o.id not in remove):
                raise LastWayIn
            account_keys = [k for k in rows.account_keys if k.id not in broken]
            fresh = _next_keys(rows.person_keys, account_keys) if renew else []
            try:
                reply = await self._ask(
                    "/change", rows,
                    openers=[_entry(o) for o in rows.openers],
                    remove=[str(i) for i in remove],
                    wrapped=[
                        {"kind": "person", "id": k.wrap_id, "key": b64(bytes(k.wrapped))}
                        for k in rows.person_keys
                    ] + [
                        {"kind": "account", "id": k.wrap_id, "key": b64(bytes(k.wrapped))}
                        for k in account_keys
                    ],
                    new=[{"kind": f.kind, "id": f.wrap_id} for f in fresh],
                    tagged=[entry_of(s) for s in rows.sessions],
                )
            except _Overtaken:
                continue
            except RejectedError as error:
                altered = _CHANGED.match(error.state)
                if altered is not None:
                    await self._drop_altered(user_id, uuid.UUID(altered[1]))
                    continue
                if error.state.startswith("no way in"):
                    raise LastWayIn from error
                try:
                    found = await self._broken(rows, account_keys)
                except _Overtaken:
                    continue
                if not found:
                    raise
                broken |= found
                continue
            if await self._commit(rows, remove, fresh, reply):
                await self._in_step(user_id)
                await self._end_sign_ins(user_id, [o for o in rows.openers if o.id in remove])
                if renew and self.on_renewed is not None:
                    self.on_renewed(user_id)
                return
        logger.error("A person's key could not be changed", extra={"user_id": str(user_id)})
        raise Unreachable

    async def _broken(self, rows: _Rows, account_keys: Sequence[AccountKey]) -> set[uuid.UUID]:
        """Those of the account keys that do not open with the person's key."""
        found = set()
        for key in account_keys:
            try:
                await self._ask("/check", rows, openers=[], tagged=[], wrapped=[
                    {"kind": "account", "id": key.wrap_id, "key": b64(bytes(key.wrapped))},
                ])
            except RejectedError:
                logger.error(
                    "The key of an account does not open",
                    extra={"account_id": str(key.account_id or key.dav_account_id)},
                )
                found.add(key.id)
        return found

    async def _commit(
        self, rows: _Rows, remove: set[uuid.UUID] | frozenset[uuid.UUID], fresh: list[_Fresh],
        reply: dict[str, Any],
    ) -> bool:
        """Store a key change, if it reaches every row there is: nobody
        changed the key meanwhile, or stored something that goes with it."""
        user_id = rows.holder.id
        wrapped = {item["id"]: unb64(item["key"]) for item in reply["wrapped"]}
        async with self._db.session() as session:
            now = await self._load(session, user_id, changing=True)
            if now is None or now.version != rows.version or now.ids != rows.ids:
                return False
            await session.execute(
                update(KeyHolder).where(KeyHolder.id == user_id)
                .values(generation=reply["generation"], key_id=reply["key_id"])
            )
            if remove:
                await session.execute(delete(Opener).where(
                    Opener.user_id == user_id, Opener.id.in_(remove),
                ))
            for entry in reply["openers"]:
                await session.execute(
                    update(Opener).where(Opener.id == uuid.UUID(entry["id"]))
                    .values(sealed=unb64(entry["sealed"]), tag=unb64(entry["tag"]))
                )
            for entry in reply["tagged"]:
                await session.execute(
                    update(DeviceSession).where(DeviceSession.id == uuid.UUID(entry["id"]))
                    .values(tag=entry["tag"].encode())
                )
            for key in rows.person_keys:
                await session.execute(
                    update(PersonKey).where(PersonKey.id == key.id)
                    .values(wrapped=wrapped[key.wrap_id])
                )
            for account_key in rows.account_keys:
                if account_key.wrap_id in wrapped:
                    await session.execute(
                        update(AccountKey).where(AccountKey.id == account_key.id)
                        .values(wrapped=wrapped[account_key.wrap_id])
                    )
            for new in fresh:
                model = PersonKey if new.kind == "person" else AccountKey
                await session.execute(
                    update(model).where(model.id == new.replaces).values(retired_at=_now())
                )
                await session.flush()
                session.add(model(
                    **new.owner, purpose="seal", key_id=os.urandom(KEY_ID_LEN),
                    wrap_id=new.wrap_id, wrapped=wrapped[new.wrap_id],
                ))
        return True

    async def _drop_altered(self, user_id: uuid.UUID, row_id: uuid.UUID) -> None:
        logger.error(
            "A way in or session was changed in the database and is removed",
            extra={"user_id": str(user_id)},
        )
        await self._drop_rows(Opener, [row_id])
        await self._drop_rows(DeviceSession, [row_id])

    async def _drop_rows(self, model: Any, ids: Sequence[uuid.UUID]) -> None:
        async with self._db.session() as session:
            await session.execute(delete(model).where(model.id.in_(ids)))

    # --- custody ---------------------------------------------------------------------------

    def _held(self, custody: Opener) -> bytes:
        """The secret of a way in this server keeps."""
        assert custody.held_secret is not None
        return base64.b64decode(decrypt(custody.held_secret, self._instance_key))

    async def place_in_custody(self, user_id: uuid.UUID) -> None:
        """
        Give a person who has not come yet keys whose one way in this server
        keeps, so that their mail can be fetched and filed meanwhile.

        Raises:
            AlreadySetUp: The person has keys
        """
        if await self.rows(user_id) is not None:
            raise AlreadySetUp
        opener_id, secret = uuid.uuid4(), os.urandom(_SECRET_BYTES)
        sealed = await self._seal(user_id, opener_id, secret)
        entry, _, version, wrapped = await self._create(user_id, opener_id, sealed, [])
        try:
            async with self._db.session() as session:
                session.add(KeyHolder(
                    id=user_id, generation=version.generation, key_id=version.key_id,
                ))
                session.add_all(
                    PersonKey(user_id=user_id, **row)
                    for row in key_rows(wrapped["names"], wrapped["wrapped"])
                )
                session.add(_opener(
                    opener_id, user_id, "custody", entry,
                    held_secret=encrypt(base64.b64encode(secret).decode(), self._instance_key),
                ))
        except IntegrityError as error:
            if not _violates(error, *_ONE_PERSON):
                raise
            raise AlreadySetUp from error
        await self._in_step(user_id)

    async def keep_custody_open(self) -> None:
        """Unlock everybody in custody whose keys the keeper or this server
        lost. They have no device that would."""
        async with self._db.session() as session:
            held = (await session.scalars(
                select(Opener).join(User, User.id == Opener.user_id)
                .where(Opener.kind == "custody", User.parked_at.is_(None))
                .options(defer(Opener.label, raiseload=True))
            )).all()
        for custody in held:
            if not self.wanted(custody.user_id):
                continue
            rows = await self.rows(custody.user_id)
            if rows is None:
                continue
            try:
                sealed = await self._seal(custody.user_id, custody.id, self._held(custody))
                await self._ask("/unlock", rows, entry=_entry(custody), tag=[], **sealed.fields())
                await self._in_step(custody.user_id)
            except Exception:
                logger.exception("Could not unlock a person in custody",
                                 extra={"user_id": str(custody.user_id)})

    async def settle(self, user_id: uuid.UUID) -> None:
        """
        What is due once a person's key is at hand: a visit that is over is
        removed, and what `end_agent_keys` left of an agent key; and custody
        ends when the person has two proven ways in of their own, with all
        locks changed. A failure is logged and tried at the next occasion;
        whatever called this has done its own work.
        """
        try:
            rows = await self.rows(user_id)
            if rows is None:
                return
            in_use = {s.opener_id for s in rows.sessions}
            over = {
                o.id for o in rows.openers
                if _ended(o) or (o.kind == "agent" and o.id not in in_use)
            }
            if over:
                await self.change(user_id, remove=over)
            custody = rows.way("custody")
            if custody is not None and proven_ways_in(rows.openers) >= 2:
                await self.change(user_id, remove={custody.id}, renew=True)
                await self._changed(user_id)
        except (PersonLocked, LastWayIn, Unreachable):
            pass
        except Exception:
            logger.exception("Settling a person's ways in failed", extra={"user_id": str(user_id)})


@dataclass(frozen=True)
class _Fresh:
    """A key that takes over for new content."""

    kind: str
    wrap_id: str
    replaces: uuid.UUID
    owner: dict[str, uuid.UUID]


def _next_keys(
    person_keys: Sequence[PersonKey], account_keys: Sequence[AccountKey],
) -> list[_Fresh]:
    """A successor for every key content is sealed with now."""
    fresh = [
        _Fresh("person", f"seal-{uuid.uuid4()}", key.id, {"user_id": key.user_id})
        for key in person_keys if key.purpose == "seal" and key.retired_at is None
    ]
    for key in account_keys:
        if key.purpose == "seal" and key.retired_at is None:
            owner = (
                {"account_id": key.account_id} if key.account_id is not None
                else {"dav_account_id": key.dav_account_id}
            )
            fresh.append(_Fresh("account", f"seal-{uuid.uuid4()}", key.id, owner))  # type: ignore[arg-type]
    return fresh


async def end_agent_keys(
    session: AsyncSession, subject: str, *, limited_only: bool = False,
) -> None:
    """
    End the agent keys made for an access key: its person agreed to what it
    could do when they made them. It needs nobody's keys. A way in that belongs
    to one opens nothing afterwards, and `settle` removes it.

    Args:
        session: The caller's transaction
        subject: The access key
        limited_only: Leave those that were made for full access
    """
    ended = delete(DeviceSession).where(DeviceSession.access_subject == subject)
    if limited_only:
        ended = ended.where(DeviceSession.opener_id.is_(None))
    await session.execute(ended)


def _opener(
    opener_id: uuid.UUID, user_id: uuid.UUID, kind: str, entry: dict[str, str], **more: Any,
) -> Opener:
    """A way in as the keeper made it."""
    return Opener(
        id=opener_id, user_id=user_id, kind=kind, public=unb64(entry["public"]),
        sealed=unb64(entry["sealed"]), tag=unb64(entry["tag"]), **more,
    )


def _violates(error: IntegrityError, *constraints: str) -> bool:
    """Whether it was one of these that refused a row. Any other one is a
    defect, which is not to be told as a wrong key."""
    refused = getattr(getattr(error.orig, "__cause__", None), "constraint_name", None)
    return refused in constraints


def _ended(way: Opener) -> bool:
    """Whether a visit is over."""
    return way.expires_at is not None and way.expires_at < _now()


def proven_ways_in(openers: Sequence[Opener]) -> int:
    """How many ways in of their own a person has that have shown they open:
    set-up devices that stay and came back after they were let in, and the
    Mail Key once it was proven. A device that never came back may have been
    set up by an answer it did not get, and then holds nothing."""
    return sum(
        1 for o in openers
        if o.proven_at is not None and o.last_used_at is not None and o.expires_at is None
        and o.kind in (*DEVICE_KINDS, "mail_key")
    )


_ways_in: WaysIn | None = None


def set_ways_in(ways_in: WaysIn | None) -> None:
    """Configure the process's ways in."""
    global _ways_in
    _ways_in = ways_in


def get_ways_in() -> WaysIn:
    """The process's ways in."""
    if _ways_in is None:
        raise RuntimeError("ways in are not set up")
    return _ways_in
