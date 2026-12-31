"""
Admin routes -- users, and who owns which account.

Every route here requires an admin, and none of them reads mail, events,
contacts or anything else inside an account: an admin manages who exists and
who owns what, by display name, never what they hold.

GET   /api/admin/users                         -- every user, their subjects and account counts
POST  /api/admin/users                         -- add a user before their first sign-in
PATCH /api/admin/users/{user_id}               -- rename, change role, disable or enable
DELETE /api/admin/users/{user_id}              -- remove a user and everything that is theirs
POST  /api/admin/users/{user_id}/subjects      -- let another token subject sign in as a user,
                                                  fully or scoped (api/access_keys.py)
DELETE /api/admin/users/{user_id}/subjects/{subject} -- stop a subject signing in as a user
GET   /api/admin/accounts                      -- per person, how their accounts are doing
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from mail_verdict_keeper.client import Version
from pydantic import BaseModel, Field
from sqlalchemy import Table, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer

from mail_verdict.api.access_keys import (
    announce_access_key_changed,
    check_grant,
    ensure_collections,
    grant_detail,
    require_limits_named,
)
from mail_verdict.api.accounts import remove_mail_account, require_account_delete_support
from mail_verdict.api.dav_accounts import require_dav_support
from mail_verdict.api.deps import require_admin, require_principal
from mail_verdict.auth.access_events import record_access_key_event
from mail_verdict.auth.grants import AccessMode, ScopeName
from mail_verdict.auth.ownership import (
    forget_account_owner,
    forget_dav_account_owner,
    user_changed_on_commit,
)
from mail_verdict.auth.principal import OWNER_USER_ID, Principal, get_principal_resolver
from mail_verdict.auth.sign_ins import get_sign_in_registry, revoke_sign_ins
from mail_verdict.auth.ways_in import end_agent_keys
from mail_verdict.content import CURRENT_VERSION
from mail_verdict.database.connection import get_db_connection
from mail_verdict.database.models import (
    Account,
    AccountOwner,
    Base,
    DavAccount,
    DavAccountOwner,
    GlacierMessage,
    KeyHolder,
    Opener,
    SignIn,
    User,
    UserIdentity,
)
from mail_verdict.postimap.actions import delete_dav_account
from mail_verdict.seal.keeper import get_key_service
from mail_verdict.seal.keys import ring_for, unlocked, unsealed

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


class AdminUserResponse(BaseModel):
    """A user as an admin sees them: who, which subjects sign in as them, and
    how many accounts they own -- nothing inside those accounts. `parked_for`
    marks a mailbox that person set aside when they started over: nobody signs
    in to it, and it goes with them."""

    id: uuid.UUID
    email: str | None
    display_name: str
    role: Literal["admin", "user"]
    disabled: bool
    is_owner: bool
    subjects: list[str]
    account_count: int
    dav_account_count: int
    created_at: datetime
    last_seen_at: datetime | None
    parked_for: uuid.UUID | None
    parked_at: datetime | None


class AdminUserCreateRequest(BaseModel):
    """A user added ahead of their first sign-in, so an account can be given
    to them first. `subject` is the `sub` claim their tokens will carry."""

    subject: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    email: str | None = None
    role: Literal["admin", "user"] = "user"


class AdminUserUpdateRequest(BaseModel):
    """The fields an admin may change on a user."""

    display_name: str | None = Field(default=None, min_length=1)
    role: Literal["admin", "user"] | None = None
    disabled: bool | None = None


class AdminSubjectRequest(BaseModel):
    """A token subject (`sub` claim) to sign in as a user. `access` is `full`
    (everything the user may do, the default) or `scoped` to `scopes`
    (auth/grants.py); `label` names it in the list of access keys, and the
    write limits confine a scoped subject's writes to those calendars or
    address books (null: every one)."""

    subject: str = Field(min_length=1)
    label: str | None = Field(default=None, min_length=1)
    access: AccessMode = "full"
    scopes: list[ScopeName] = Field(default_factory=list)
    calendar_write_ids: list[uuid.UUID] | None = None
    addressbook_write_ids: list[uuid.UUID] | None = None


class AdminAccountState(BaseModel):
    """How one mail or calendar account is doing, as an admin sees it."""

    id: uuid.UUID
    kind: Literal["mail", "dav"]
    is_active: bool
    state: str
    error_class: str | None = Field(
        description="The kind of failure (sign-in refused, host unreachable, ...), for "
        "state `error`.",
    )


class AdminPersonAccounts(BaseModel):
    """The accounts of one person, by state."""

    user_id: uuid.UUID | None
    locked: bool = Field(
        description="Their mail waits for one of their devices to unlock it.",
    )
    accounts: list[AdminAccountState]


async def _user_responses(user_id: uuid.UUID | None = None) -> list[AdminUserResponse]:
    """Users with their subjects and account counts -- every one, or one."""
    accounts = (
        select(AccountOwner.user_id, func.count().label("n"))
        .group_by(AccountOwner.user_id)
        .subquery()
    )
    dav_accounts = (
        select(DavAccountOwner.user_id, func.count().label("n"))
        .group_by(DavAccountOwner.user_id)
        .subquery()
    )
    query = (
        select(User, accounts.c.n, dav_accounts.c.n)
        .outerjoin(accounts, accounts.c.user_id == User.id)
        .outerjoin(dav_accounts, dav_accounts.c.user_id == User.id)
        .order_by(User.created_at, User.id)
    )
    if user_id is not None:
        query = query.where(User.id == user_id)
    async with get_db_connection().session() as session:
        rows = (await session.execute(query)).all()
        subjects: dict[uuid.UUID, list[str]] = {}
        for subject, owner in (
            await session.execute(
                select(UserIdentity.subject, UserIdentity.user_id).order_by(UserIdentity.subject)
            )
        ).tuples():
            subjects.setdefault(owner, []).append(subject)
    return [
        AdminUserResponse(
            id=user.id,
            email=user.email,
            display_name=user.display_name,
            role="admin" if user.role == "admin" or user.id == OWNER_USER_ID else "user",
            disabled=user.disabled,
            is_owner=user.id == OWNER_USER_ID,
            subjects=subjects.get(user.id, []),
            account_count=account_count or 0,
            dav_account_count=dav_account_count or 0,
            created_at=user.created_at,
            last_seen_at=user.last_seen_at,
            parked_for=user.parked_for,
            parked_at=user.parked_at,
        )
        for user, account_count, dav_account_count in rows
    ]


@router.get("/users", response_model=list[AdminUserResponse])
async def list_users() -> list[AdminUserResponse]:
    """Every user."""
    return await _user_responses()


@router.post("/users", response_model=AdminUserResponse, status_code=201)
async def create_user(request: AdminUserCreateRequest) -> AdminUserResponse:
    """Add a user ahead of their first sign-in. 409 if the subject already
    signs in as someone."""
    user_id = uuid.uuid4()
    subject = request.subject
    try:
        async with get_db_connection().session() as session:
            session.add(
                User(
                    id=user_id, email=request.email, display_name=request.display_name,
                    role=request.role, content_version=CURRENT_VERSION,
                )
            )
            await session.flush()
            session.add(UserIdentity(subject=subject, user_id=user_id))
            await session.flush()
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail="subject already belongs to a user") from exc
    resolver = get_principal_resolver()
    if resolver is not None:
        resolver.forget()
    return (await _user_responses(user_id))[0]


@router.patch("/users/{user_id}", response_model=AdminUserResponse)
async def update_user(user_id: uuid.UUID, request: AdminUserUpdateRequest) -> AdminUserResponse:
    """Rename a user, change their role, or disable or enable them. The owner
    can be neither demoted nor disabled -- they are an enabled admin
    regardless (auth/principal.py), so either change would only make this
    table lie."""
    values = request.model_dump(exclude_unset=True, exclude_none=True)
    if not values:
        raise HTTPException(status_code=400, detail="No fields to update")
    if user_id == OWNER_USER_ID and (values.get("role") == "user" or values.get("disabled")):
        raise HTTPException(status_code=400, detail="the owner is always an enabled admin")
    async with get_db_connection().session() as session:
        user = await session.get(User, user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="User not found")
        for name, value in values.items():
            setattr(user, name, value)
        user_changed_on_commit(session)
    resolver = get_principal_resolver()
    if resolver is not None:
        resolver.forget(user_id)
    return (await _user_responses(user_id))[0]


def _user_owned_tables() -> list[Table]:
    """Every table with a foreign key onto users.id, dependents first --
    derived from the models, so a table added for users is covered by
    remove_user without being listed anywhere."""
    users = Base.metadata.tables["users"]
    return [
        table for table in reversed(Base.metadata.sorted_tables)
        if table is not users and any(fk.column.table is users for fk in table.foreign_keys)
    ]


@router.delete("/users/{user_id}", status_code=204)
async def remove_user(
    user_id: uuid.UUID, with_archive: bool = Query(False),
    principal: Principal = Depends(require_principal),
) -> None:
    """
    Remove a user completely, in one transaction: their mail accounts (as
    deleting each one does: its orders, then the account and its mirrored
    mailbox), their calendar and contact accounts, and then every row that
    names them -- orders, files, rules, views, settings, alerts, push
    devices, sign-ins and subjects -- their ways in and keys, and the user.
    The mailboxes they set aside when they started over go with them. Nothing
    on any mail or DAV server is touched. The keeper drops their key at once,
    so nothing stored for them opens any more; only a backup made earlier
    together with one of their devices or their Mail Key does. Their tokens
    are refused from then on, as an unknown subject's (with
    auth.auto_provision on, a later sign-in starts an empty new user).

    400 for the owner or the caller themselves; 409 while the glacier holds
    mail of one of their accounts, which exists only here, unless
    `with_archive` says that it goes too; 501 if PostIMAP cannot delete what they
    own.
    """
    if user_id == OWNER_USER_ID:
        raise HTTPException(status_code=400, detail="the owner cannot be removed")
    if user_id == principal.user_id:
        raise HTTPException(status_code=400, detail="you cannot remove yourself")
    async with get_db_connection().session() as session:
        people = (await session.scalars(
            select(User.id).where(or_(User.id == user_id, User.parked_for == user_id))
        )).all()
        if user_id not in people:
            raise HTTPException(status_code=404, detail="User not found")
        if OWNER_USER_ID in people:
            raise HTTPException(status_code=400, detail="the owner cannot be removed")
        accounts = (
            await session.execute(
                select(AccountOwner.account_id).where(AccountOwner.user_id.in_(people))
            )
        ).scalars().all()
        dav_accounts = (
            await session.execute(
                select(DavAccountOwner.dav_account_id).where(DavAccountOwner.user_id.in_(people))
            )
        ).scalars().all()
        holders = (await session.scalars(
            select(KeyHolder).where(KeyHolder.id.in_(people)).with_for_update()
        )).all()
        versions = {row.id: Version(row.generation, row.key_id) for row in holders}
        if accounts:
            await require_account_delete_support(session)
        if dav_accounts:
            await require_dav_support()
        if with_archive:
            await session.execute(
                delete(GlacierMessage).where(GlacierMessage.user_id.in_(people))
            )
        for account_id in accounts:
            if await session.scalar(select(Account.id).where(Account.id == account_id)) is None:
                await forget_account_owner(session, account_id)
            else:
                await remove_mail_account(session, account_id)
        for dav_account_id in dav_accounts:
            await forget_dav_account_owner(session, dav_account_id)
            await delete_dav_account(session, dav_account_id)
        # Ways in first, their sessions with them: the order in which a
        # request of that person locks the two (auth/devices.py).
        await session.execute(delete(Opener).where(Opener.user_id.in_(people)))
        for table in _user_owned_tables():
            await session.execute(delete(table).where(table.c.user_id.in_(people)))
        await session.execute(delete(KeyHolder).where(KeyHolder.id.in_(people)))
        await session.execute(delete(User).where(User.id.in_(people)))
        user_changed_on_commit(session)
    if versions:
        await get_key_service().forget(versions)
    resolver = get_principal_resolver()
    if resolver is not None:
        resolver.forget()
    registry = get_sign_in_registry()
    if registry is not None:
        registry.forget()


@router.post("/users/{user_id}/subjects", response_model=AdminUserResponse, status_code=201)
async def add_subject(
    user_id: uuid.UUID,
    request: AdminSubjectRequest,
    principal: Principal = Depends(require_principal),
) -> AdminUserResponse:
    """Let another token subject sign in as this user -- a second login, or
    a machine client's, with the access it is given. 409 if the subject
    already signs in as someone; 422 for a grant that cannot be stored or a
    write limit naming a collection that is not the user's own, or a write
    scope without its limit (the reasons are listed at PATCH
    /api/admin/users/{user_id}/subjects/{subject})."""
    scopes = check_grant(
        request.access, request.scopes, request.calendar_write_ids,
        request.addressbook_write_ids,
    )
    require_limits_named(scopes, [], set(request.model_fields_set))
    try:
        async with get_db_connection().session() as session:
            if await session.get(User, user_id) is None:
                raise HTTPException(status_code=404, detail="User not found")
            await ensure_collections(session, user_id, "calendar", request.calendar_write_ids)
            await ensure_collections(
                session, user_id, "addressbook", request.addressbook_write_ids,
            )
            # An agent key from when the subject was attached before.
            await end_agent_keys(session, request.subject)
            # The label is the person's, whoever gives it.
            await session.flush()
            with unsealed(ring_for(user_id, frozenset())):
                session.add(
                    UserIdentity(
                        subject=request.subject, user_id=user_id, label=request.label,
                        access=request.access, scopes=scopes,
                        calendar_write_ids=request.calendar_write_ids,
                        addressbook_write_ids=request.addressbook_write_ids,
                    )
                )
                await session.flush()
            await record_access_key_event(
                session, request.subject, user_id, "created", actor_user_id=principal.user_id,
                detail=grant_detail(
                    request.label, request.access, scopes, request.calendar_write_ids,
                    request.addressbook_write_ids,
                ),
            )
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail="subject already belongs to a user") from exc
    resolver = get_principal_resolver()
    if resolver is not None:
        resolver.forget()
    await announce_access_key_changed(user_id, request.subject, "created")
    return (await _user_responses(user_id))[0]


@router.delete("/users/{user_id}/subjects/{subject}", response_model=AdminUserResponse)
async def remove_subject(
    user_id: uuid.UUID, subject: str, principal: Principal = Depends(require_principal),
) -> AdminUserResponse:
    """Stop a token subject signing in as this user -- the owner's included
    -- and revoke the phones and machine clients recorded for it. 404 if it
    is not this user's; 400 for the subject this request signed in with,
    which would lock the caller out mid-request."""
    if user_id == principal.user_id and subject == principal.subject:
        raise HTTPException(
            status_code=400, detail="this is the subject you are signed in with",
        )
    async with get_db_connection().session() as session:
        identity = await session.get(
            UserIdentity, subject, options=[defer(UserIdentity.label, raiseload=True)],
        )
        if identity is None or identity.user_id != user_id:
            raise HTTPException(status_code=404, detail="Subject not found for this user")
        # Its agent key opens nothing from here on. Removing what is left of
        # that takes the person's keys: it stays in their list until they do.
        await session.delete(identity)
        await record_access_key_event(
            session, subject, user_id, "revoked", actor_user_id=principal.user_id,
            detail={"reason": "removed"},
        )
        user_changed_on_commit(session)
    await revoke_sign_ins(SignIn.subject == subject, SignIn.kind != "browser", audit=False)
    resolver = get_principal_resolver()
    if resolver is not None:
        resolver.forget()
    await announce_access_key_changed(user_id, subject, "removed")
    return (await _user_responses(user_id))[0]


def _account_state(kind: Literal["mail", "dav"], row: Any) -> AdminAccountState:
    return AdminAccountState(
        id=row.id, kind=kind, is_active=row.is_active, state=row.state,
        error_class=row.state_error_class,
    )


@router.get("/accounts", response_model=list[AdminPersonAccounts])
async def list_accounts() -> list[AdminPersonAccounts]:
    """Per person, how their mail and calendar accounts are doing: how many,
    in which state, and the kind of failure. What an account is called, which
    server it is on and what that server said are sealed and stay with the
    person. Accounts nobody owns come last, with no user."""
    people: dict[uuid.UUID | None, list[AdminAccountState]] = {}
    async with get_db_connection().session() as session:
        mail = (
            await session.execute(
                select(
                    Account.id, Account.is_active, Account.state, Account.state_error_class,
                    AccountOwner.user_id,
                )
                .outerjoin(AccountOwner, AccountOwner.account_id == Account.id)
                .order_by(Account.created_at, Account.id)
            )
        ).all()
        dav = (
            await session.execute(
                select(
                    DavAccount.id, DavAccount.is_active, DavAccount.state,
                    DavAccount.state_error_class, DavAccountOwner.user_id,
                )
                .outerjoin(DavAccountOwner, DavAccountOwner.dav_account_id == DavAccount.id)
                .order_by(DavAccount.created_at, DavAccount.id)
            )
        ).all()
    for row in mail:
        people.setdefault(row.user_id, []).append(_account_state("mail", row))
    for row in dav:
        people.setdefault(row.user_id, []).append(_account_state("dav", row))
    return [
        AdminPersonAccounts(
            user_id=user_id, accounts=owned,
            locked=user_id is not None and unlocked().vault_of(user_id) is None,
        )
        for user_id, owned in sorted(people.items(), key=lambda item: str(item[0] or "~"))
    ]
