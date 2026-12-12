"""
An account's own settings: its name, icon and switches, the addresses it
sends as, and what each of its folders is for.

Every change goes through the function the REST route uses
(`api/accounts.py`, `api/identities.py`, `api/folder_management.py`), a
folder's role through `core/folder_roles.py`, so the assistant can set
exactly what the person can in Settings, no more. Each receipt can be taken
back: undo writes the values the change replaced.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select

from mail_verdict.api.access import ensure_folder_access
from mail_verdict.api.accounts import update_account
from mail_verdict.api.assistant_schemas import Chip, FieldChange, ItemWarning
from mail_verdict.api.events import get_event_ring
from mail_verdict.api.folder_management import update_folder_prefs
from mail_verdict.api.identities import create_identity, delete_identity, update_identity
from mail_verdict.api.schemas import (
    AccountUpdateRequest,
    FolderPrefsUpdate,
    IdentityCreate,
    IdentityUpdate,
)
from mail_verdict.assistant.setup.card import account_chip
from mail_verdict.assistant.tools.base import (
    Plan,
    PlannedChange,
    ReceiptDraft,
    ToolContext,
    ToolResult,
    ToolSpec,
)
from mail_verdict.assistant.tools.common import (
    NOT_FOUND,
    Guard,
    ToolRefusal,
    as_json,
    folder_chip,
    parse_id,
    refused_change,
    refusing,
)
from mail_verdict.assistant.tools.setup import account_icon, one_line_name
from mail_verdict.auth.ownership import account_display_name, owned_account_name
from mail_verdict.core.folder_names import folder_display_name
from mail_verdict.core.folder_roles import (
    NO_ROLE,
    RoleChange,
    RoleRefused,
    effective_role_of,
    restore_roles,
    role_folder,
    set_folder_role,
)
from mail_verdict.database.models import (
    Account,
    AccountOwner,
    AccountPrefs,
    Folder,
    FolderPrefs,
    Identity,
)
from mail_verdict.pipeline.scope import folder_in_pipeline_scope

_ON_OFF = {True: "on", False: "off"}


# --- The account ---------------------------------------------------------------


@dataclass(frozen=True)
class _AccountState:
    account_id: uuid.UUID
    name: str
    address: str
    emoji: str | None
    spam: bool
    orders: bool

    def chip(self) -> Chip:
        return account_chip(self.account_id, self.name, dav=False, address=self.address)


async def _account(ctx: ToolContext, account_id: uuid.UUID) -> _AccountState:
    with refusing():
        ctx.scope.require_account(account_id)
    async with ctx.db.session() as session:
        row = (
            await session.execute(
                select(Account.name, Account.imap_user, AccountPrefs)
                .outerjoin(AccountPrefs, AccountPrefs.account_id == Account.id)
                .where(Account.id == account_id)
            )
        ).one_or_none()
    if row is None:
        raise ToolRefusal(NOT_FOUND)
    prefs = row.AccountPrefs
    return _AccountState(
        account_id, account_display_name(row.name), row.imap_user,
        prefs.emoji if prefs else None, bool(prefs and prefs.spam_enabled),
        bool(prefs and prefs.orders_enabled),
    )


class ChangeAccountArgs(BaseModel):
    account_id: str
    name: str | None = Field(
        default=None, min_length=1, max_length=60, description="What to call it, one line",
    )
    emoji: str | None = Field(default=None, max_length=16, description="Its icon, one emoji")
    spam_detection: bool | None = None
    order_bundling: bool | None = None

    _name = field_validator("name")(lambda v: None if v is None else one_line_name(v))
    _emoji = field_validator("emoji")(account_icon)


def _account_values(args: ChangeAccountArgs, state: _AccountState) -> dict[str, Any]:
    """The request fields that differ from what the account has."""
    wanted = {
        "name": (args.name, state.name), "emoji": (args.emoji, state.emoji),
        "spam_enabled": (args.spam_detection, state.spam),
        "orders_enabled": (args.order_bundling, state.orders),
    }
    return {key: new for key, (new, old) in wanted.items() if new is not None and new != old}


def _account_changes(values: dict[str, Any], state: _AccountState) -> list[FieldChange]:
    labels = {
        "name": ("Name", state.name), "emoji": ("Icon", state.emoji),
        "spam_enabled": ("Spam detection", _ON_OFF[state.spam]),
        "orders_enabled": ("Order bundling", _ON_OFF[state.orders]),
    }
    return [
        FieldChange(
            label=labels[key][0], before=labels[key][1],
            after=_ON_OFF[value] if isinstance(value, bool) else value,
        )
        for key, value in values.items()
    ]


async def _name_taken(ctx: ToolContext, account_id: uuid.UUID, name: str) -> bool:
    owner = ctx.scope.require_user()
    async with ctx.db.session() as session:
        return bool(
            await session.scalar(
                select(Account.id)
                .join(AccountOwner, AccountOwner.account_id == Account.id)
                .where(
                    AccountOwner.user_id == owner, Account.id != account_id,
                    Account.name == owned_account_name(owner, name),
                )
            )
        )


async def _plan_account(ctx: ToolContext, args: ChangeAccountArgs) -> Plan:
    state = await _account(ctx, parse_id(args.account_id, "account_id"))
    values = _account_values(args, state)
    if not values:
        raise ToolRefusal("The account is already like that.")
    if "name" in values and await _name_taken(ctx, state.account_id, values["name"]):
        raise ToolRefusal(f"Another account is already called “{values['name']}”.")
    return Plan(kind="account.prefs", changes=[PlannedChange(
        sentence=f"Change the account {state.name}", chips=[state.chip()],
        changes=_account_changes(values, state),
    )])


async def _run_account(ctx: ToolContext, args: ChangeAccountArgs, guard: Guard) -> ToolResult:
    try:
        state = await _account(ctx, parse_id(args.account_id, "account_id"))
        values = _account_values(args, state)
        if not values:
            raise ToolRefusal("The account is already like that.")
        with refusing():
            await update_account(state.account_id, AccountUpdateRequest(**values))
    except ToolRefusal as exc:
        return refused_change("Could not change the account", "account", exc)
    before = {
        "name": state.name, "emoji": state.emoji, "spam_enabled": state.spam,
        "orders_enabled": state.orders,
    }
    changed = ", ".join(
        f"{c.label.lower()} {c.after}" for c in _account_changes(values, state)
    )
    after = await _account(ctx, state.account_id)
    return ToolResult(
        content=as_json({"changed": changed}),
        receipts=[ReceiptDraft(
            f"Changed the account {after.name}: {changed}", "account", [after.chip()],
            undo={"account_id": str(state.account_id), "values": {
                key: before[key] for key in values
            }},
        )],
    )


async def _undo_account(ctx: ToolContext, data: dict[str, Any]) -> bool:
    try:
        account_id = parse_id(data["account_id"])
        await _account(ctx, account_id)
        with refusing():
            await update_account(account_id, AccountUpdateRequest(**data["values"]))
    except ToolRefusal:
        return False
    return True


# --- Sending addresses -----------------------------------------------------------


class ChangeSendingAddressArgs(BaseModel):
    action: Literal["add", "update", "make_default"]
    account_id: str
    identity_id: str | None = Field(
        default=None, description="For update and make_default (see list_accounts)",
    )
    address: str | None = Field(
        default=None, max_length=320, description="For add; for update, to change it",
    )
    name: str | None = Field(
        default=None, max_length=120,
        description="The name recipients see beside the address",
    )

    _name = field_validator("name")(lambda v: None if v is None else one_line_name(v))


def _shown(address: str, name: str | None) -> str:
    return f"{name} <{address}>" if name else address


async def _identity(ctx: ToolContext, account_id: uuid.UUID, identity_id: str | None) -> Identity:
    if not identity_id:
        raise ToolRefusal("This needs identity_id (see list_accounts).")
    wanted = parse_id(identity_id, "identity_id")
    async with ctx.db.session() as session:
        identity = await session.get(Identity, wanted)
    if identity is None or identity.account_id != account_id:
        raise ToolRefusal("That sending address does not belong to the account.")
    return identity


async def _address_plan(
    ctx: ToolContext, args: ChangeSendingAddressArgs,
) -> tuple[_AccountState, str, list[FieldChange], Identity | None]:
    """The account, the sentence, the field changes and the identity a call
    would change."""
    state = await _account(ctx, parse_id(args.account_id, "account_id"))
    if args.action == "add":
        address = (args.address or "").strip()
        if "@" not in address:
            raise ToolRefusal("A sending address needs the address itself.")
        async with ctx.db.session() as session:
            known = await session.scalar(
                select(Identity.id).where(
                    Identity.account_id == state.account_id,
                    func.lower(Identity.email) == address.lower(),
                )
            )
        if known is not None:
            raise ToolRefusal(
                f"{address} is already a sending address of this account (identity_id {known}); "
                "change it with action update.",
            )
        return state, f"Add the sending address {_shown(address, args.name)}", [], None
    identity = await _identity(ctx, state.account_id, args.identity_id)
    if args.action == "make_default":
        if identity.is_default:
            raise ToolRefusal("It is already the default address.")
        return state, f"Send from {identity.email} by default", [], identity
    changes = []
    if args.address and args.address.strip() != identity.email:
        changes.append(FieldChange(label="Address", before=identity.email,
                                   after=args.address.strip()))
    if args.name is not None and args.name != (identity.display_name or ""):
        changes.append(FieldChange(label="Name", before=identity.display_name,
                                   after=args.name or None))
    if not changes:
        raise ToolRefusal("The address is already like that.")
    return state, f"Change the sending address {identity.email}", changes, identity


async def _plan_address(ctx: ToolContext, args: ChangeSendingAddressArgs) -> Plan:
    state, sentence, changes, _identity_row = await _address_plan(ctx, args)
    return Plan(kind="identity.change", changes=[PlannedChange(
        sentence=sentence, chips=[state.chip()], changes=changes,
    )])


async def _run_address(
    ctx: ToolContext, args: ChangeSendingAddressArgs, guard: Guard,
) -> ToolResult:
    try:
        state, _sentence, changes, identity = await _address_plan(ctx, args)
        with refusing():
            if args.action == "add":
                made = await create_identity(IdentityCreate(
                    account_id=state.account_id, address=(args.address or "").strip(),
                    display_name=args.name or None,
                ), ctx.scope)
                text = f"Added the sending address {_shown(made.address, made.display_name)}"
                undo: dict[str, Any] = {"remove": str(made.id)}
            elif args.action == "make_default":
                assert identity is not None
                previous = await _default_identity(ctx, state.account_id)
                await update_identity(identity.id, IdentityUpdate(is_default=True), ctx.scope)
                text = f"Made {identity.email} the default sending address"
                undo = {"make_default": str(previous)} if previous else {}
            else:
                assert identity is not None
                values: dict[str, Any] = {}
                for change in changes:
                    values["address" if change.label == "Address" else "display_name"] = (
                        change.after
                    )
                made = await update_identity(identity.id, IdentityUpdate(**values), ctx.scope)
                text = f"Changed the sending address to {_shown(made.address, made.display_name)}"
                undo = {"identity_id": str(identity.id), "values": {
                    key: identity.email if key == "address" else identity.display_name
                    for key in values
                }}
    except ToolRefusal as exc:
        return refused_change("Could not change the sending address", "account", exc)
    return ToolResult(
        content=as_json({"done": text}),
        receipts=[ReceiptDraft(text, "account", [state.chip()], undo=undo or None)],
    )


async def _default_identity(ctx: ToolContext, account_id: uuid.UUID) -> uuid.UUID | None:
    async with ctx.db.session() as session:
        return await session.scalar(
            select(Identity.id).where(
                Identity.account_id == account_id, Identity.is_default.is_(True),
            )
        )


async def _undo_address(ctx: ToolContext, data: dict[str, Any]) -> bool:
    try:
        with refusing():
            if "remove" in data:
                await delete_identity(parse_id(data["remove"]), ctx.scope)
            elif "make_default" in data:
                await update_identity(
                    parse_id(data["make_default"]), IdentityUpdate(is_default=True), ctx.scope,
                )
            else:
                await update_identity(
                    parse_id(data["identity_id"]), IdentityUpdate(**data["values"]), ctx.scope,
                )
    except ToolRefusal:
        return False
    return True


# --- Folders --------------------------------------------------------------------

FolderRole = Literal["inbox", "sent", "drafts", "archive", "junk", "trash", "none"]

# Roles whose folder keeps its mail read and out of the AI (filing/read_state.py,
# pipeline/scope.py) and may empty itself on a schedule (retention/).
_KEPT_READ_ROLES = {"trash": "trash_retention_days", "junk": "junk_retention_days"}


@dataclass(frozen=True)
class _FolderState:
    folder_id: uuid.UUID
    account_id: uuid.UUID
    name: str
    role: str | None
    server_role: str | None
    visible: bool
    display_name: str | None
    in_ai: bool
    pipeline_enabled: bool | None
    real_time: bool

    def chip(self) -> Chip:
        return folder_chip(self.folder_id, self.account_id, self.name)


async def _folder(ctx: ToolContext, folder_id: uuid.UUID) -> _FolderState:
    with refusing():
        async with ctx.db.session() as session:
            account_id = await ensure_folder_access(session, ctx.scope, folder_id)
            row = (
                await session.execute(
                    select(Folder, FolderPrefs)
                    .outerjoin(FolderPrefs, FolderPrefs.folder_id == Folder.id)
                    .where(Folder.id == folder_id, Folder.deleted_at.is_(None))
                )
            ).one_or_none()
    if account_id is None or row is None:
        raise ToolRefusal("That is no folder of this person's (the Glacier has no settings here).")
    folder, prefs = row
    role = effective_role_of(folder.special_use, prefs.special_use_override if prefs else None)
    shown = folder.display_name or (prefs.display_name if prefs else None)
    return _FolderState(
        folder.id, folder.account_id, folder_display_name(shown, role, folder.imap_name), role,
        folder.special_use, prefs.is_visible if prefs else True,
        prefs.display_name if prefs else None,
        folder_in_pipeline_scope(role, prefs.pipeline_enabled if prefs else None),
        prefs.pipeline_enabled if prefs else None, folder.idle_requested,
    )


class ChangeFolderArgs(BaseModel):
    folder_id: str
    role: FolderRole | None = Field(
        default=None,
        description="What the folder is for: the Inbox, Sent, Drafts, Archive, Junk or Trash "
        "button files into the one folder with that role, and giving it here takes it from the "
        "folder that had it. none: no role, whatever the server says",
    )
    visible: bool | None = Field(default=None, description="Shown in the folder list")
    display_name: str | None = Field(
        default=None, max_length=120, description="The name it is shown under; empty for its own",
    )
    in_ai: bool | None = Field(
        default=None, description="Whether its new mail is classified and searchable by meaning",
    )
    real_time: bool | None = Field(
        default=None,
        description="Changes arrive within seconds; costs one of the few connections a "
        "provider allows, so only for folders new mail lands in",
    )


def _folder_changes(args: ChangeFolderArgs, state: _FolderState) -> list[FieldChange]:
    changes: list[FieldChange] = []
    if args.role is not None and args.role != (state.role or NO_ROLE):
        changes.append(FieldChange(
            label="Role", before=state.role, after=None if args.role == NO_ROLE else args.role,
        ))
    if args.visible is not None and args.visible != state.visible:
        changes.append(FieldChange(
            label="Shown", before=_ON_OFF[state.visible], after=_ON_OFF[args.visible],
        ))
    if args.display_name is not None and (args.display_name.strip() or None) != state.display_name:
        changes.append(FieldChange(
            label="Name", before=state.name, after=args.display_name.strip() or None,
        ))
    if args.in_ai is not None and args.in_ai != state.in_ai:
        changes.append(FieldChange(
            label="AI", before=_ON_OFF[state.in_ai], after=_ON_OFF[args.in_ai],
        ))
    if args.real_time is not None and args.real_time != state.real_time:
        changes.append(FieldChange(
            label="Real time", before=_ON_OFF[state.real_time], after=_ON_OFF[args.real_time],
        ))
    return changes


async def role_warnings(
    ctx: ToolContext, account_id: uuid.UUID, folder_id: uuid.UUID | None, role: str,
) -> tuple[bool, list[ItemWarning]]:
    """Whether giving `role` to a folder of the account (None: one about to
    be created) waits on a card of its own, and what the person must read
    first."""
    async with ctx.db.session() as session:
        prefs = await session.get(AccountPrefs, account_id)
        holder = await role_folder(session, account_id, role) if role != NO_ROLE else None
    warnings: list[ItemWarning] = []
    if holder is not None and holder != folder_id:
        warnings.append(ItemWarning(text="Another folder has this role now and loses it."))
    if role in _KEPT_READ_ROLES:
        days = getattr(prefs, _KEPT_READ_ROLES[role], None) if prefs else None
        text = "Mail in this folder is marked read and left out of the AI"
        text += f", and deleted for good after {days} days." if days else "."
        warnings.append(ItemWarning(level="danger" if days else "caution", text=text))
        return True, warnings
    if role == "archive" and prefs is not None and prefs.glacier_auto_days:
        warnings.append(ItemWarning(text=(
            f"Mail older than {prefs.glacier_auto_days} days in this folder moves to the Glacier, "
            "off the mail server."
        )))
        return True, warnings
    return False, warnings


async def _plan_folder(ctx: ToolContext, args: ChangeFolderArgs) -> Plan:
    state = await _folder(ctx, parse_id(args.folder_id, "folder_id"))
    changes = _folder_changes(args, state)
    if not changes:
        raise ToolRefusal("The folder is already like that.")
    exclusive, warnings = (
        await role_warnings(ctx, state.account_id, state.folder_id, args.role)
        if args.role is not None and any(c.label == "Role" for c in changes) else (False, [])
    )
    return Plan(
        kind="folder.role" if exclusive else "folder.prefs",
        changes=[PlannedChange(
            sentence=f"Change the folder {state.name}", chips=[state.chip()], changes=changes,
        )],
        warnings=warnings,
    )


async def _announce_folder(account_id: uuid.UUID, folder_id: uuid.UUID) -> None:
    """folder_prefs is MailVerdict's own table: open clients hear of a role
    change only from this."""
    event_ring = get_event_ring()
    if event_ring is not None:
        await event_ring.add(account_id, "folder.changed", {"folder_id": str(folder_id)})


async def _run_folder(ctx: ToolContext, args: ChangeFolderArgs, guard: Guard) -> ToolResult:
    roles: list[RoleChange] = []
    try:
        state = await _folder(ctx, parse_id(args.folder_id, "folder_id"))
        changes = _folder_changes(args, state)
        if not changes:
            raise ToolRefusal("The folder is already like that.")
        labels = {c.label for c in changes}
        if "Role" in labels:
            try:
                async with ctx.db.session() as session:
                    roles = await set_folder_role(session, state.folder_id, args.role)
            except RoleRefused as exc:
                raise ToolRefusal(str(exc)) from None
            await _announce_folder(state.account_id, state.folder_id)
        prefs: dict[str, Any] = {}
        if "Shown" in labels:
            prefs["is_visible"] = args.visible
        if "Name" in labels:
            prefs["display_name"] = (args.display_name or "").strip() or None
        if "AI" in labels:
            prefs["pipeline_enabled"] = args.in_ai
        if "Real time" in labels:
            prefs["real_time"] = args.real_time
        if prefs:
            with refusing():
                await update_folder_prefs(state.folder_id, FolderPrefsUpdate(**prefs))
    except ToolRefusal as exc:
        if roles:
            try:
                async with ctx.db.session() as session:
                    await restore_roles(session, roles)
            except RoleRefused:
                pass
        return refused_change("Could not change the folder", "folder", exc)
    after = await _folder(ctx, state.folder_id)
    before_prefs = {
        "is_visible": state.visible, "display_name": state.display_name,
        "pipeline_enabled": state.pipeline_enabled, "real_time": state.real_time,
    }
    said = ", ".join(f"{c.label.lower()} {c.after or 'none'}" for c in changes)
    return ToolResult(
        content=as_json({"changed": said}),
        receipts=[ReceiptDraft(
            f"Changed the folder {after.name}: {said}", "folder", [after.chip()],
            undo={
                "folder_id": str(state.folder_id),
                "roles": [[str(r.folder_id), r.before] for r in roles],
                "prefs": {key: before_prefs[key] for key in prefs},
            },
        )],
    )


async def _undo_folder(ctx: ToolContext, data: dict[str, Any]) -> bool:
    try:
        state = await _folder(ctx, parse_id(data["folder_id"]))
        if data["roles"]:
            try:
                async with ctx.db.session() as session:
                    await restore_roles(session, [
                        RoleChange(uuid.UUID(folder_id), before, None)
                        for folder_id, before in data["roles"]
                    ])
            except RoleRefused:
                return False
            await _announce_folder(state.account_id, state.folder_id)
        if data["prefs"]:
            with refusing():
                await update_folder_prefs(state.folder_id, FolderPrefsUpdate(**data["prefs"]))
    except ToolRefusal:
        return False
    return True


TOOLS: list[ToolSpec] = [
    ToolSpec(
        name="change_account",
        description="Change one of the person's mail accounts: what it is called, its icon, and "
        "whether spam detection and order bundling are on.",
        input_model=ChangeAccountArgs, run=_run_account, plan=_plan_account, undo=_undo_account,
    ),
    ToolSpec(
        name="change_sending_address",
        description="Add a sending address to an account, change an address or the name "
        "recipients see beside it, or make one the account's default. Removing one is done in "
        "Settings.",
        input_model=ChangeSendingAddressArgs, run=_run_address, plan=_plan_address,
        undo=_undo_address,
    ),
    ToolSpec(
        name="change_folder",
        description="Change one folder: its role (which button files into it), whether it is "
        "shown, the name it is shown under, whether its mail goes through the AI, and real-time "
        "updates.",
        input_model=ChangeFolderArgs, run=_run_folder, plan=_plan_folder, undo=_undo_folder,
    ),
]
