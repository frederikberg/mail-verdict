"""
/api/unlock -- setting a person up, unlocking, devices, the Mail Key, agent
keys, starting over. docs/unlock.md is the contract; auth/ways_in.py does the
work, auth/devices.py decides which of these a sign-in reaches without a
device session.

A browser's secret and session never reach its page: this module sets them as
cookies (`mv_opener_<id>` on this path only, `mv_session_<id>` on /api) and
reads them back. A phone sends its secret sealed and gets its session in the
answer.

A step that could let somebody else in takes the calling device's secret
again (`_own_secret`). For such a step in another module there is
`proven("<purpose>")`: a route dependency that accepts the `X-Proof` ticket
`POST /api/unlock/proof` hands out.
"""

from __future__ import annotations

import base64
import secrets
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from mail_verdict_keeper.client import LockedError, RejectedError, UnreachableError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select, update
from sqlalchemy.orm import load_only

from mail_verdict.api.ai_providers import providers_out
from mail_verdict.api.deps import current_scope, require_admin, require_principal
from mail_verdict.api.events import get_event_ring
from mail_verdict.auth import parking
from mail_verdict.auth.devices import (
    OPENER_COOKIE,
    SESSION_COOKIE,
    Device,
    cookies,
    current_device,
)
from mail_verdict.auth.principal import Principal
from mail_verdict.auth.scope import Scope
from mail_verdict.auth.sign_ins import revoke_sign_ins
from mail_verdict.auth.ways_in import (
    DEVICE_KINDS,
    AlreadySetUp,
    Issued,
    LastWayIn,
    NotFound,
    ProofRefused,
    Refused,
    SealedSecret,
    Secret,
    TransportChanged,
    Unreachable,
    WrongDigits,
    get_ways_in,
    proven_ways_in,
)
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import (
    DeviceApproval,
    KeyHolder,
    Opener,
    SignIn,
    UnlockEvent,
    User,
    UserIdentity,
)
from mail_verdict.seal.keeper import get_key_service
from mail_verdict.seal.keys import unlocked
from mail_verdict.seal.operator_view import operator_view
from mail_verdict.settings.agreements import providers_for_a_newcomer
from mail_verdict.settings.credentials import get_provider_credential_repo
from mail_verdict.settings.service import get_settings_service

public_router = APIRouter(prefix="/unlock", tags=["unlock"])
router = APIRouter(prefix="/unlock", tags=["unlock"])
admin_router = APIRouter(prefix="/admin", tags=["unlock"], dependencies=[Depends(require_admin)])

# Browsers end a cookie after 400 days; every unlock and proof sets it again.
_COOKIE_SECONDS = 400 * 24 * 3600
_PROOF_EVERY = timedelta(days=30)
_TICKET_SECONDS = 60
_REFUSALS, _WITHIN_SECONDS = 20, 600.0


# --- answers --------------------------------------------------------------------------------

def answer_ways_in(app: FastAPI) -> None:
    """Have an app answer what auth/ways_in.py raises the way docs/unlock.md says."""
    plain: dict[type[Exception], tuple[int, str]] = {
        Refused: (403, "refused"),
        ProofRefused: (403, "proof_refused"),
        TransportChanged: (409, "transport_changed"),
        Unreachable: (503, "unreachable"),
        AlreadySetUp: (409, "already_set_up"),
        LastWayIn: (409, "last_way_in"),
        NotFound: (404, "not_found"),
        parking.NotParked: (404, "not_found"),
    }

    def handler(status: int, detail: str) -> Callable[[Request, Exception], Awaitable[Response]]:
        async def answer(_request: Request, _error: Exception) -> Response:
            return JSONResponse({"detail": detail}, status_code=status)
        return answer

    for error, (status, detail) in plain.items():
        app.add_exception_handler(error, handler(status, detail))

    @app.exception_handler(WrongDigits)
    async def _wrong_digits(_request: Request, error: WrongDigits) -> JSONResponse:
        return JSONResponse({"detail": "wrong_digits", "left": error.left}, status_code=422)


class _Refusals:
    """Counts refused Mail Key attempts per signed-in person. A Mail Key
    cannot be guessed; this keeps a loop of wrong ones from occupying the
    keeper. Unlocking with a device's secret is never counted: behind a proxy
    every caller has one address, and a limit there would let anybody keep
    everybody's devices from unlocking."""

    def __init__(self) -> None:
        self._by_person: dict[uuid.UUID, deque[float]] = {}

    def check(self, user_id: uuid.UUID) -> None:
        """429 for a person with too many refusals lately."""
        recent = self._by_person.get(user_id)
        if recent is None:
            return
        while recent and recent[0] < time.monotonic() - _WITHIN_SECONDS:
            recent.popleft()
        if len(recent) >= _REFUSALS:
            wait = int(recent[0] + _WITHIN_SECONDS - time.monotonic()) + 1
            raise HTTPException(429, "slow_down", headers={"Retry-After": str(wait)})

    def note(self, user_id: uuid.UUID) -> None:
        """One more refusal."""
        self._by_person.setdefault(user_id, deque()).append(time.monotonic())


_refusals = _Refusals()
# Ticket -> (person, purpose, good until).
_tickets: dict[str, tuple[uuid.UUID, str, float]] = {}


# --- bodies ---------------------------------------------------------------------------------

class SealedFields(BaseModel):
    """A phone's way in and its secret, sealed to one copy of the keeper."""

    model_config = ConfigDict(populate_by_name=True)

    opener_id: uuid.UUID | None = None
    # A copy's name has this form. It is stored as it is, so no other text may
    # come along.
    sealed_to: str | None = Field(None, alias="copy", pattern="^[0-9a-f]{16}$")
    secret: str | None = None
    classic: bool = False

    def sealed(self) -> SealedSecret | None:
        """The sealed secret, if the body carries one."""
        if self.sealed_to is None or self.secret is None:
            return None
        return SealedSecret(self.sealed_to, self.secret, self.classic)


class UnlockRequest(SealedFields):
    """POST /api/unlock."""

    session: bool = False


class NewDeviceRequest(SealedFields):
    """A device asking to be set up or let in."""

    kind: Literal["phone", "browser"]
    label: str | None = Field(None, max_length=200)
    visit: bool = False
    mail_key: str | None = None

    def own(self) -> tuple[uuid.UUID, SealedSecret | None]:
        """The id of the new way in and, for a phone, its sealed secret."""
        sealed = self.sealed()
        if self.kind == "phone":
            if self.opener_id is None or sealed is None:
                raise HTTPException(422, "a phone names its way in and seals its secret")
            return self.opener_id, sealed
        return uuid.uuid4(), None


class WithProof(BaseModel):
    """A sensitive step: a phone shows its secret again."""

    proof: SealedFields | None = None


class ApproveRequest(WithProof):
    """The digits the waiting device shows."""

    digits: str = Field(pattern="^[0-9]{2}$")


class AgentKeyRequest(WithProof):
    """Which access key the agent signs in with."""

    subject: str


class ChangeLocksRequest(WithProof):
    """Ways in to remove with the change."""

    remove: list[uuid.UUID] = []


class ProofRequest(WithProof):
    """What the proof is for."""

    purpose: str = Field(min_length=1, max_length=64)


class MailKeyRequest(BaseModel):
    """A typed, pasted or scanned Mail Key."""

    mail_key: str


class OpenParkedRequest(SealedFields):
    """A way in of the parked mailbox."""

    mail_key: str | None = None


class LabelRequest(BaseModel):
    """What a device is called."""

    label: str = Field(min_length=1, max_length=200)


class ConfirmRequest(BaseModel):
    """Said on purpose."""

    confirm: Literal[True]


# --- cookies and proofs ---------------------------------------------------------------------

def _set_cookie(response: Response, name: str, value: str, path: str, *, visit: bool) -> None:
    response.set_cookie(
        name, value, max_age=None if visit else _COOKIE_SECONDS, path=path, secure=True,
        httponly=True, samesite="strict",
    )


def _keep(response: Response, issued: Issued) -> None:
    """Give a browser what it holds from now on."""
    visit = issued.expires_at is not None
    if issued.secret is not None:
        _set_cookie(
            response, f"{OPENER_COOKIE}{issued.opener_id}",
            base64.urlsafe_b64encode(issued.secret).decode(), "/api/unlock", visit=visit,
        )
        if issued.session is not None:
            _set_cookie(
                response, f"{SESSION_COOKIE}{issued.opener_id}", issued.session, "/api",
                visit=visit,
            )


def _forget(response: Response, opener_id: uuid.UUID | str, *, secret: bool) -> None:
    gone = [(SESSION_COOKIE, "/api")] + ([(OPENER_COOKIE, "/api/unlock")] if secret else [])
    for name, path in gone:
        response.delete_cookie(
            f"{name}{opener_id}", path=path, secure=True, httponly=True, samesite="strict",
        )


def _cookie_secrets(request: Request) -> dict[uuid.UUID, bytes]:
    """The device secrets a browser's request carries, by way in."""
    found = {}
    for name, value in cookies(request.headers.get("cookie", "").encode(), OPENER_COOKIE).items():
        try:
            found[uuid.UUID(name)] = base64.urlsafe_b64decode(value)
        except ValueError:
            continue
    return found


def _issued(issued: Issued) -> dict[str, Any]:
    """What a device is told when it was let in: a phone its session, a
    browser nothing it could read."""
    return {
        "opener_id": issued.opener_id,
        "session": issued.session if issued.secret is None else None,
        "expires_at": issued.expires_at,
        "mail_key": issued.mail_key,
    }


def _device() -> Device:
    device = current_device()
    if device is None:
        raise HTTPException(403, "device_required")
    return device


def _own_secret(request: Request, proof: SealedFields | None) -> tuple[uuid.UUID, Secret]:
    """The calling device's way in and its secret, shown again: a phone's in
    the body, a browser's in its cookie.

    Raises:
        HTTPException: 403 `proof_refused` when the request shows none
    """
    device = _device()
    if device.opener_id is not None and device.kind in DEVICE_KINDS:
        sealed = proof.sealed() if proof is not None else None
        if sealed is not None and proof is not None and proof.opener_id == device.opener_id:
            return device.opener_id, sealed
        kept = _cookie_secrets(request).get(device.opener_id)
        if kept is not None:
            return device.opener_id, kept
    raise HTTPException(403, "proof_refused")


def proven(purpose: str) -> Callable[..., Awaitable[None]]:
    """A route dependency for a sensitive step outside /api/unlock: the
    request carries the `X-Proof` ticket its device got for this purpose a
    moment ago. Each ticket works once."""

    async def check(request: Request, principal: Principal = Depends(require_principal)) -> None:
        ticket = _tickets.pop(request.headers.get("x-proof", ""), None)
        if ticket is None or ticket != (principal.user_id, purpose, ticket[2]) or (
            ticket[2] < time.monotonic()
        ):
            raise HTTPException(403, "proof_refused")

    return check


# --- public ---------------------------------------------------------------------------------

@public_router.get("/transport")
async def transport(copy: str | None = None) -> dict[str, Any]:
    """The key a phone seals its secret to: of any copy of the keeper, or of
    the one named."""
    try:
        return await get_key_service().client.transport(copy)
    except RejectedError as error:
        raise HTTPException(404, "transport_changed") from error
    except (LockedError, UnreachableError) as error:
        raise HTTPException(503, "unreachable") from error


@public_router.post("")
async def unlock(request: Request, response: Response, body: UnlockRequest) -> dict[str, Any]:
    """Unlock with a device's secret, and issue its session when asked."""
    sealed = body.sealed()
    shown: dict[uuid.UUID, Secret] = (
        {body.opener_id: sealed} if body.opener_id is not None and sealed is not None
        else dict(_cookie_secrets(request))
    )
    from_browser = sealed is None
    people, sessions = [], []
    unanswered: Unreachable | None = None
    for opener_id, secret in shown.items():
        try:
            user_id, token, expires = await get_ways_in().unlock(
                opener_id, secret, want_session=body.session,
            )
        except Refused:
            if from_browser and not await _still_waiting(opener_id):
                _forget(response, opener_id, secret=True)
            continue
        except Unreachable as error:
            # Nothing was said about this secret, and another person's in the
            # same browser may open.
            unanswered = error
            continue
        people.append(user_id)
        if from_browser and isinstance(secret, bytes):
            _keep(response, Issued(user_id, opener_id, token, expires, secret))
        elif token is not None:
            sessions.append({"opener_id": opener_id, "session": token, "expires_at": expires})
    if not people:
        if unanswered is not None:
            raise unanswered
        response.status_code = 403
        return {"detail": "refused"}
    return {"unlocked": people, "sessions": sessions}


async def _still_waiting(opener_id: uuid.UUID) -> bool:
    """Whether a browser's secret belongs to a request to be let in that is
    not decided yet: its cookie is kept, though it opens nothing so far."""
    async with get_db_connection().session() as session:
        return await session.scalar(select(DeviceApproval.id).where(
            DeviceApproval.id == opener_id, DeviceApproval.state == "waiting",
            DeviceApproval.expires_at > datetime.now(timezone.utc),
        )) is not None


async def _announce(user_id: uuid.UUID) -> None:
    """Have the person's other devices read their lists again."""
    event_ring = get_event_ring()
    if event_ring is not None:
        await event_ring.add(user_id, "devices.changed", {})


# --- sign-in only ---------------------------------------------------------------------------

@router.get("/state")
async def state(principal: Principal = Depends(require_principal)) -> dict[str, Any]:
    """Where the caller stands: new, set up, locked, and what this device is."""
    ways_in, user_id = get_ways_in(), principal.user_id
    rows = await ways_in.rows(user_id)
    locked = rows is not None and unlocked().vault_of(user_id) is None
    device, own = current_device(), None
    person = "new" if rows is None else "custody" if rows.way("custody") else "set_up"
    if rows is not None and device is not None and not locked:
        way = next((o for o in rows.openers if o.id == device.opener_id), None)
        if way is not None:
            async with get_db_connection().session() as session:
                await current_scope()
                label = await session.scalar(select(Opener.label).where(Opener.id == way.id))
            own = {
                "opener_id": way.id, "kind": way.kind, "label": label,
                "visit": way.expires_at is not None, "expires_at": way.expires_at,
                "proof_due": way.proven_at is None
                or way.proven_at < datetime.now(timezone.utc) - _PROOF_EVERY,
            }
    counts = None
    if rows is not None and device is not None:
        mail_key = rows.way("mail_key")
        counts = {
            "devices": sum(1 for o in rows.openers if o.kind in DEVICE_KINDS),
            "mail_key": "none" if mail_key is None
            else "proven" if mail_key.proven_at else "unproven",
            "agent_keys": sum(1 for s in rows.sessions if s.access_subject in rows.access),
            "proven": proven_ways_in(rows.openers),
            "custody": person == "custody",
        }
    return {
        "user_id": user_id, "person": person,
        "unfinished": rows is not None and rows.is_unfinished, "locked": locked,
        "wanted": rows is not None and ways_in.wanted(user_id),
        "locked_since": ways_in.locked_since(user_id) if locked else None,
        "device": own, "ways_in": counts,
        # For the screen on which somebody sets themselves up.
        "ai_providers": None if person == "set_up" else providers_out(
            await providers_for_a_newcomer(
                get_settings_service().get, get_provider_credential_repo(),
            )
        ),
        "parked": [
            {"id": parked_id, "parked_at": at}
            for parked_id, at in await parking.parked_of(get_db_connection(), user_id)
        ],
    }


@router.post("/setup")
async def set_up(
    response: Response, body: NewDeviceRequest,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """First set-up: the person's keys, this device, the Mail Key."""
    opener_id, sealed = body.own()
    issued = await get_ways_in().set_up(
        principal.user_id, body.kind, body.label, opener_id, sealed, principal.sign_in_id,
    )
    _keep(response, issued)
    return _issued(issued)


@router.post("/approvals")
async def ask_for_approval(
    response: Response, body: NewDeviceRequest,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """A new device asks to be let in by one that is set up."""
    opener_id, sealed = body.own()
    asked = await get_ways_in().request_approval(
        principal.user_id, principal.sign_in_id, body.kind, body.label, opener_id, sealed,
        visit=body.visit,
    )
    if asked.secret is not None:
        _keep(response, Issued(
            principal.user_id, asked.id, None,
            asked.expires_at if body.visit else None, asked.secret,
        ))
    return {
        "id": asked.id, "digits": asked.digits, "copy": asked.copy,
        "expires_at": asked.expires_at,
    }


@router.get("/approvals/{approval_id}")
async def approval_state(
    approval_id: uuid.UUID, principal: Principal = Depends(require_principal),
) -> dict[str, str]:
    """What became of the caller's request to be let in."""
    async with get_db_connection().session() as session:
        row = await session.get(DeviceApproval, approval_id)
    if row is None or row.user_id != principal.user_id:
        return {"state": "expired"}
    if row.state == "waiting" and row.expires_at < datetime.now(timezone.utc):
        return {"state": "expired"}
    return {"state": row.state}


@router.delete("/approvals/{approval_id}", status_code=204)
async def withdraw_approval(
    approval_id: uuid.UUID, principal: Principal = Depends(require_principal),
) -> None:
    """The waiting device gives up."""
    async with get_db_connection().session() as session:
        await session.execute(delete(DeviceApproval).where(
            DeviceApproval.id == approval_id, DeviceApproval.user_id == principal.user_id,
            DeviceApproval.state == "waiting",
        ))
    get_ways_in().approvals_changed(principal.user_id)
    await _announce(principal.user_id)


@router.post("/devices")
async def device_by_mail_key(
    request: Request, response: Response, body: NewDeviceRequest,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Set this device up with the Mail Key. Works for a locked person."""
    _refusals.check(principal.user_id)
    opener_id, sealed = body.own()
    ways_in = get_ways_in()
    try:
        way_id, secret = await ways_in.by_mail_key(principal.user_id, body.mail_key or "")
        issued = await ways_in.add_device(
            principal.user_id, way_id, secret, body.kind, body.label, opener_id, sealed,
            visit=body.visit, sign_in_id=principal.sign_in_id,
        )
    except Refused:
        _refusals.note(principal.user_id)
        raise
    _keep(response, issued)
    return _issued(issued)


@router.get("/start-over")
async def what_starting_over_means(
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """What is still at the mail provider and what exists only here."""
    return await parking.what_is_lost(get_db_connection(), principal.user_id)


@router.post("/start-over")
async def start_over(
    _body: ConfirmRequest, principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Set the mailbox aside; the person is new afterwards."""
    if await get_ways_in().rows(principal.user_id) is None:
        raise HTTPException(409, "nothing_to_set_aside")
    new_id = await parking.start_over(get_db_connection(), principal.user_id)
    await _announce(principal.user_id)
    return {"user_id": new_id}


@router.post("/parked/{parked_id}/open", status_code=204)
async def open_parked(
    parked_id: uuid.UUID, request: Request, body: OpenParkedRequest,
    principal: Principal = Depends(require_principal),
) -> None:
    """Bring a parked mailbox back with one of its ways in."""
    _refusals.check(principal.user_id)
    db, ways_in = get_db_connection(), get_ways_in()
    if parked_id not in {p for p, _ in await parking.parked_of(db, principal.user_id)}:
        raise parking.NotParked
    sealed = body.sealed()
    shown: dict[uuid.UUID, Secret]
    try:
        if body.mail_key is not None:
            shown = dict([await ways_in.by_mail_key(parked_id, body.mail_key)])
        elif body.opener_id is not None and sealed is not None:
            shown = {body.opener_id: sealed}
        else:
            shown = dict(_cookie_secrets(request))
        unanswered: Unreachable | None = None
        for opener_id, secret in shown.items():
            try:
                user_id, _, _ = await ways_in.unlock(opener_id, secret)
            except Refused:
                continue
            except Unreachable as error:
                unanswered = error
                continue
            if user_id == parked_id:
                await parking.open_parked(db, principal.user_id, parked_id)
                await _announce(principal.user_id)
                return
        raise unanswered or Refused()
    except Refused:
        _refusals.note(principal.user_id)
        raise


# --- with a device session ------------------------------------------------------------------

@router.get("/approvals")
async def waiting_devices(scope: Scope = Depends(current_scope)) -> list[dict[str, Any]]:
    """Devices waiting to be let in. Their digits are not told: the person
    reads them off the waiting device."""
    from mail_verdict.config import get_config
    from mail_verdict.core.encryption import decrypt

    key = get_config().security.encryption_key
    async with get_db_connection().session() as session:
        rows = await session.scalars(select(DeviceApproval).where(
            DeviceApproval.user_id == scope.require_user(), DeviceApproval.state == "waiting",
            DeviceApproval.expires_at > datetime.now(timezone.utc),
        ).order_by(DeviceApproval.created_at))
        return [
            {
                "id": row.id, "kind": row.kind, "visit": row.is_visit, "copy": row.copy,
                "label": decrypt(row.label, key) if row.label else None,
                "created_at": row.created_at,
            }
            for row in rows
        ]


@router.post("/approvals/{approval_id}/approve", status_code=204)
async def approve(
    approval_id: uuid.UUID, request: Request, body: ApproveRequest,
    scope: Scope = Depends(current_scope),
) -> None:
    """Let a waiting device in: its digits, and this device's secret again."""
    opener_id, secret = _own_secret(request, body.proof)
    await get_ways_in().approve(scope.require_user(), approval_id, body.digits, opener_id, secret)


@router.post("/approvals/{approval_id}/refuse", status_code=204)
async def refuse(approval_id: uuid.UUID, scope: Scope = Depends(current_scope)) -> None:
    """Say no to a waiting device."""
    await get_ways_in().refuse(scope.require_user(), approval_id)


@router.get("/devices")
async def devices(scope: Scope = Depends(current_scope)) -> list[dict[str, Any]]:
    """The person's phones and browsers: the set-up ones, then those that are
    signed in and were never set up."""
    device, user_id = _device(), scope.require_user()
    async with get_db_connection().session() as session:
        set_up = (await session.scalars(select(Opener).where(
            Opener.user_id == user_id, Opener.kind.in_(DEVICE_KINDS),
        ).order_by(Opener.created_at))).all()
        signed_in = {row.id: row for row in await session.scalars(select(SignIn).where(
            SignIn.user_id == user_id, SignIn.kind != "machine", SignIn.revoked_at.is_(None),
        ).order_by(SignIn.first_seen_at))}
    of_a_device = {row.sign_in_id for row in set_up}
    return [
        {
            "id": row.id, "kind": row.kind, "label": row.label, "set_up": True,
            "signed_in": row.sign_in_id in signed_in,
            "visit": row.expires_at is not None, "current": row.id == device.opener_id,
            "created_at": row.created_at, "last_used_at": row.last_used_at,
            "proven_at": row.proven_at, "expires_at": row.expires_at,
        }
        for row in set_up
    ] + [
        {
            "id": row.id, "kind": row.kind, "label": row.name, "set_up": False,
            "signed_in": True, "visit": False, "current": False,
            "created_at": row.first_seen_at, "last_used_at": row.last_seen_at,
            "proven_at": None, "expires_at": None,
        }
        for row in signed_in.values() if row.id not in of_a_device
    ]


@router.patch("/devices/{opener_id}", status_code=204)
async def rename_device(
    opener_id: uuid.UUID, body: LabelRequest, scope: Scope = Depends(current_scope),
) -> None:
    """Call a device something else."""
    async with get_db_connection().session() as session:
        done = await session.execute(
            update(Opener).where(
                Opener.id == opener_id, Opener.user_id == scope.require_user(),
                Opener.kind.in_(DEVICE_KINDS),
            ).values(label=body.label)
        )
    if not done.rowcount:  # type: ignore[attr-defined]
        raise NotFound
    await _announce(scope.require_user())


@router.delete("/devices/{opener_id}", status_code=204)
async def remove_device(
    opener_id: uuid.UUID, response: Response, scope: Scope = Depends(current_scope),
) -> None:
    """Remove an entry of the list: a set-up device with its session and its
    sign-in, or a sign-in that was never set up."""
    user_id = scope.require_user()
    async with get_db_connection().session() as session:
        never_set_up = await session.scalar(select(SignIn.id).where(
            SignIn.id == opener_id, SignIn.user_id == user_id, SignIn.kind != "machine",
            SignIn.revoked_at.is_(None),
            SignIn.id.not_in(select(Opener.sign_in_id).where(Opener.sign_in_id.is_not(None))),
        ))
    if never_set_up is not None:
        await revoke_sign_ins(SignIn.id == never_set_up)
        await _announce(user_id)
        return
    await get_ways_in().remove_devices(user_id, {opener_id})
    if opener_id == _device().opener_id:
        _forget(response, opener_id, secret=True)


@router.post("/sign-out", status_code=204)
async def sign_out(response: Response, scope: Scope = Depends(current_scope)) -> None:
    """End this device's session. A device let in for one visit is removed."""
    device = _device()
    await get_ways_in().end_session(scope.require_user(), device.session_id)
    if device.opener_id is not None:
        _forget(response, device.opener_id, secret=False)
    # A photo or a document may lie in the browser's cache for a day.
    response.headers["Clear-Site-Data"] = '"cache"'


@router.post("/mail-key")
async def new_mail_key(
    request: Request, body: WithProof, scope: Scope = Depends(current_scope),
) -> dict[str, str]:
    """A new Mail Key in place of the one before, shown once."""
    opener_id, secret = _own_secret(request, body.proof)
    return {"mail_key": await get_ways_in().new_mail_key(scope.require_user(), opener_id, secret)}


@router.post("/mail-key/prove")
async def prove_mail_key(
    body: MailKeyRequest, scope: Scope = Depends(current_scope),
) -> dict[str, bool]:
    """The person shows they have the Mail Key; it counts from now on."""
    try:
        await get_ways_in().prove_mail_key(scope.require_user(), body.mail_key)
    except Refused as error:
        raise HTTPException(422, "wrong_mail_key") from error
    return {"proven": True}


@router.get("/agent-keys")
async def agent_keys(scope: Scope = Depends(current_scope)) -> list[dict[str, Any]]:
    """The person's agent keys, by the access key each goes with."""
    user_id = scope.require_user()
    rows = await get_ways_in().rows(user_id)
    async with get_db_connection().session() as session:
        labels = dict((await session.execute(
            select(UserIdentity.subject, UserIdentity.label)
            .where(UserIdentity.user_id == user_id)
        )).tuples().all())
    # One whose access key is gone is there too, for its person to remove.
    return [
        {
            "id": row.id, "subject": row.access_subject,
            "label": labels.get(row.access_subject or ""),
            "can_unlock": row.opener_id is not None
            and rows.access.get(row.access_subject or "") == "full",
            "created_at": row.created_at, "last_used_at": row.last_seen_at,
        }
        for row in sorted(rows.sessions, key=lambda s: s.created_at)
        if row.access_subject is not None
    ] if rows is not None else []


@router.post("/agent-keys")
async def new_agent_key(
    request: Request, body: AgentKeyRequest, scope: Scope = Depends(current_scope),
) -> dict[str, Any]:
    """The key an agent sends with every request, shown once."""
    opener_id, secret = _own_secret(request, body.proof)
    key_id, text = await get_ways_in().new_agent_key(
        scope.require_user(), body.subject, opener_id, secret,
    )
    return {"id": key_id, "agent_key": text}


@router.delete("/agent-keys/{key_id}", status_code=204)
async def remove_agent_key(key_id: uuid.UUID, scope: Scope = Depends(current_scope)) -> None:
    """Remove an agent key."""
    await get_ways_in().remove_agent_key(scope.require_user(), key_id)


@router.post("/locks/change", status_code=204)
async def change_all_locks(
    request: Request, body: ChangeLocksRequest, scope: Scope = Depends(current_scope),
) -> None:
    """Remove the named ways in and replace every key."""
    ways_in, user_id = get_ways_in(), scope.require_user()
    opener_id, secret = _own_secret(request, body.proof)
    await ways_in.prove(user_id, opener_id, secret)
    if opener_id in body.remove:
        raise HTTPException(422, "the device that changes the locks stays")
    await ways_in.change(user_id, remove=set(body.remove), renew=True)


@router.post("/proof")
async def prove(
    request: Request, response: Response, body: ProofRequest,
    scope: Scope = Depends(current_scope),
) -> dict[str, Any]:
    """Show this device's secret again: as the monthly check that its way in
    still opens, or for a ticket to a sensitive step elsewhere."""
    ways_in, user_id = get_ways_in(), scope.require_user()
    opener_id, secret = _own_secret(request, body.proof)
    if isinstance(secret, bytes):
        # A browser's cookies are set again, so that they do not run out.
        kept = cookies(request.headers.get("cookie", "").encode(), SESSION_COOKIE)
        async with get_db_connection().session() as session:
            ends = await session.scalar(select(Opener.expires_at).where(Opener.id == opener_id))
        _keep(response, Issued(user_id, opener_id, kept.get(str(opener_id)), ends, secret))
    if body.purpose == "drill":
        return {"opens": await ways_in.drill(user_id, opener_id, secret)}
    await ways_in.prove(user_id, opener_id, secret)
    ticket = secrets.token_urlsafe(32)
    for old, (_, _, until) in list(_tickets.items()):
        if until < time.monotonic():
            del _tickets[old]
    _tickets[ticket] = (user_id, body.purpose, time.monotonic() + _TICKET_SECONDS)
    return {"ticket": ticket, "expires_in": _TICKET_SECONDS}


@router.get("/history")
async def history(scope: Scope = Depends(current_scope)) -> list[dict[str, Any]]:
    """When the server got the person's keys back, newest first."""
    async with get_db_connection().session() as session:
        rows = await session.scalars(
            select(UnlockEvent).where(UnlockEvent.user_id == scope.require_user())
            .order_by(UnlockEvent.at.desc()).limit(200)
        )
        return [
            {
                "at": row.at, "cause": row.cause, "kind": row.opener_kind,
                "opener_id": row.opener_id, "locked_since": row.locked_since,
            }
            for row in rows
        ]


@router.get("/operator-view")
async def what_the_operator_sees(scope: Scope = Depends(current_scope)) -> dict[str, Any]:
    """What whoever runs the server can still see, in plain words."""
    rows = await get_ways_in().rows(scope.require_user())
    return operator_view(custody=rows is not None and rows.way("custody") is not None)


# --- whoever runs the server ----------------------------------------------------------------

@admin_router.get("/unlock")
async def people() -> list[dict[str, Any]]:
    """Everybody's state, in counts: nothing to do and nothing to hold."""
    ways_in = get_ways_in()
    async with get_db_connection().session() as session:
        users = (await session.execute(
            select(User.id, KeyHolder.id.label("holder"))
            .outerjoin(KeyHolder, KeyHolder.id == User.id)
            .where(User.parked_at.is_(None)).order_by(User.created_at)
        )).all()
        openers: dict[uuid.UUID, list[Opener]] = {}
        # Not the label: it is sealed with the person's key.
        for way in await session.scalars(select(Opener).options(load_only(
            Opener.user_id, Opener.kind, Opener.proven_at, Opener.last_used_at,
            Opener.expires_at,
        ))):
            openers.setdefault(way.user_id, []).append(way)
        parked: dict[uuid.UUID, int] = {}
        for owner in await session.scalars(
            select(User.parked_for).where(User.parked_for.is_not(None))
        ):
            if owner is not None:
                parked[owner] = parked.get(owner, 0) + 1
    answer = []
    for user_id, holder in users:
        own = openers.get(user_id, [])
        custody = any(way.kind == "custody" for way in own)
        answer.append({
            "user_id": user_id,
            "person": "new" if holder is None else "custody" if custody else "set_up",
            "locked": holder is not None and unlocked().vault_of(user_id) is None,
            "waiting_for_device": holder is not None and not custody
            and ways_in.wanted(user_id),
            "ways_in": proven_ways_in(own),
            "parked": parked.get(user_id, 0),
        })
    return answer


@admin_router.post("/users/{user_id}/custody", status_code=204)
async def place_in_custody(user_id: uuid.UUID) -> None:
    """Keep a way in for a person who has not come yet, so that their mail is
    fetched and filed until they have two of their own."""
    async with get_db_connection().session() as session:
        if await session.get(User, user_id) is None:
            raise NotFound
    await get_ways_in().place_in_custody(user_id)
