"""
Accounts: look at one in error, test a sign-in, create or repair one.

The model names secrets, never values: every password argument is the name
of a secret of the chat, which assistant/setup/apply.py writes into the
account. A sign-in test puts a connection test card into the chat and
keeps it up to date; what the model is told is the same result in words,
with the server's own error text where there is one.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import or_, select

from mail_verdict.api.assistant_schemas import ChatSecret
from mail_verdict.assistant import secrets
from mail_verdict.assistant.setup import apply, card, chat, repair, requests, trial
from mail_verdict.assistant.setup.providers import HELP_LINKS, HelpTopic
from mail_verdict.assistant.tools.base import (
    Plan,
    PlannedChange,
    ReceiptDraft,
    ToolContext,
    ToolResult,
    ToolSpec,
)
from mail_verdict.auth.ownership import account_display_name, owned_account_name
from mail_verdict.auth.scope import ScopeDenied
from mail_verdict.database.models import (
    Account,
    AccountOwner,
    AccountPrefs,
    DavAccount,
    DavAccountOwner,
)

_SECRET_NAME = r"^[a-z0-9][a-z0-9_-]{0,63}$"


def _host_of(url: str) -> str:
    rest = url.split("://", 1)[-1]
    return rest.split("/", 1)[0] or url


async def _missing(ctx: ToolContext, names: list[str]) -> list[str]:
    """Which of these secrets the chat holds no usable value for."""
    usable = {s.name for s in await secrets.list_for_chat(ctx.db, ctx.chat_id) if s.state == "set"}
    return [name for name in dict.fromkeys(names) if name not in usable]


def _missing_result(missing: list[str]) -> ToolResult:
    names = ", ".join(f"“{name}”" for name in missing)
    return ToolResult(
        content=(
            f"No value is set for {names}. Ask the person for it with request_secret, "
            "then try again once they have saved it."
        ),
        is_error=True,
    )


async def _mark_used(ctx: ToolContext, names: list[str], used_for: str) -> None:
    for name in dict.fromkeys(names):
        await secrets.mark_used(ctx.db, chat_id=ctx.chat_id, name=name, used_for=used_for)


def _failure_words(failure: card.Failure) -> str:
    said = f" The server said: {failure.server_said!r}." if failure.server_said else ""
    return f"{failure.text} (reason: {failure.reason}).{said}"


# --- Secrets -----------------------------------------------------------------


class _NoArgs(BaseModel):
    pass


def _secret_line(secret: ChatSecret) -> str:
    used = f", used for {secret.used_for}" if secret.used_for else ""
    return f"- {secret.name}: {secret.state}{used}"


async def _list_secrets(
    ctx: ToolContext, args: _NoArgs, guard: dict[str, Any] | None,
) -> ToolResult:
    found = await secrets.list_for_chat(ctx.db, ctx.chat_id)
    lines = [_secret_line(s) for s in found] or ["No secrets yet."]
    return ToolResult(content="\n".join(lines), sentence="Looked at the keys of this chat")


class RequestSecretArgs(BaseModel):
    """Ask the person for a password or another secret."""

    name: str = Field(
        pattern=_SECRET_NAME,
        description="The name to store it under, e.g. password or smtp_password",
    )
    prompt: str = Field(
        max_length=300, description="One sentence telling the person what to enter",
    )
    field_label: str = Field(max_length=60, description="The key field's label, e.g. App password")
    help: HelpTopic | None = Field(
        default=None, description="A provider help page to link beside the field",
    )


async def _request_secret(
    ctx: ToolContext, args: RequestSecretArgs, guard: dict[str, Any] | None,
) -> ToolResult:
    await requests.ask(
        chat_id=ctx.chat_id, run_id=ctx.run_id, name=args.name, prompt=args.prompt,
        field_label=args.field_label, help_link=HELP_LINKS[args.help] if args.help else None,
    )
    return ToolResult(
        content=(
            f"A key field for “{args.name}” is in the chat. End your turn now: once the "
            "person saves it you are told, and can test again."
        ),
        sentence=f"Asked for {args.field_label.lower()}",
    )


# --- New accounts --------------------------------------------------------------


class MailAccountArgs(BaseModel):
    """A mail account to add and sign in to."""

    email: str = Field(max_length=320, description="The mail address")
    display_name: str = Field(
        min_length=1, max_length=100, description="What to call the account, e.g. Gmail",
    )
    imap_host: str = Field(max_length=255)
    imap_port: int = Field(default=993, ge=1, le=65535)
    imap_user: str | None = Field(
        default=None, max_length=320, description="Sign-in name; the address when omitted",
    )
    password_secret: str = Field(
        default="password", pattern=_SECRET_NAME,
        description="Name of the secret holding the password",
    )
    smtp_host: str | None = Field(default=None, max_length=255)
    smtp_port: int | None = Field(default=587, ge=1, le=65535)
    smtp_user: str | None = Field(
        default=None, max_length=320,
        description="Sign-in name for sending; the address when omitted",
    )
    smtp_password_secret: str | None = Field(
        default=None, pattern=_SECRET_NAME,
        description="Name of the secret for sending, when it differs from password_secret",
    )
    spam_detection: bool = True
    order_bundling: bool = True


def _mail_secrets(args: MailAccountArgs) -> list[str]:
    names = [args.password_secret]
    if args.smtp_host:
        names.append(args.smtp_password_secret or args.password_secret)
    return names


async def _plan_mail(ctx: ToolContext, args: MailAccountArgs) -> Plan:
    return Plan(kind="account.create", changes=[
        PlannedChange(sentence=f"Add the mail account {args.email} as {args.display_name}"),
    ])


async def _mail_clash(ctx: ToolContext, owner: uuid.UUID, args: MailAccountArgs) -> str | None:
    """Why this account cannot be added: the name is taken, or it exists."""
    imap_user = args.imap_user or args.email
    async with ctx.db.session() as session:
        clash = (
            await session.execute(
                select(Account.name, Account.imap_host, Account.imap_user)
                .join(AccountOwner, AccountOwner.account_id == Account.id)
                .where(
                    AccountOwner.user_id == owner,
                    or_(
                        Account.name == owned_account_name(owner, args.display_name),
                        (Account.imap_host == args.imap_host) & (Account.imap_user == imap_user),
                    ),
                )
            )
        ).first()
    if clash is None:
        return None
    existing = account_display_name(clash.name)
    if clash.imap_host == args.imap_host and clash.imap_user == imap_user:
        return f"This mailbox is already set up as the account “{existing}”."
    return f"An account called “{existing}” already exists; pick another display_name."


async def _test_mail_account(
    ctx: ToolContext, args: MailAccountArgs, guard: dict[str, Any] | None,
) -> ToolResult:
    owner = ctx.scope.require_user()
    if clash := await _mail_clash(ctx, owner, args):
        return ToolResult(content=clash, is_error=True)
    used = _mail_secrets(args)
    if missing := await _missing(ctx, used):
        return _missing_result(missing)

    title = f"Connecting {args.email}"
    writer = chat.writer()
    item_id = await writer.add_item(
        ctx.chat_id, ctx.run_id, card.mail_running(title, args.imap_host, args.smtp_host),
    )
    try:
        account_id = await apply.insert_trial_mail_account(
            ctx.db, owner=owner, chat_id=ctx.chat_id, display_name=args.display_name,
            imap_host=args.imap_host, imap_port=args.imap_port,
            imap_user=args.imap_user or args.email, imap_secret=args.password_secret,
            smtp_host=args.smtp_host, smtp_port=args.smtp_port if args.smtp_host else None,
            smtp_user=(args.smtp_user or args.email) if args.smtp_host else None,
            smtp_secret=used[1] if args.smtp_host else None,
        )
    except apply.ApplyFailed as exc:
        failure = card.Failure(reason="other", text="The account could not be created.",
                               server_said=None)
        await writer.update_item(
            ctx.chat_id, item_id,
            card.mail_failed(title, args.imap_host, args.smtp_host, failure),
        )
        if exc.code == "secret_missing" and exc.secret_name:
            return _missing_result([exc.secret_name])
        return ToolResult(content="The account could not be created.", is_error=True)

    sign_in = await trial.watch_mail(ctx.db, account_id)
    adopted = sign_in.signed_in and await trial.adopt_mail(
        ctx.db, account_id, owner, spam_detection=args.spam_detection,
        order_bundling=args.order_bundling,
    )
    if not adopted:
        await trial.discard(ctx.db, account_id)
        failure = card.classify(sign_in.error, args.imap_host, timed_out=not sign_in.error)
        await writer.update_item(
            ctx.chat_id, item_id,
            card.mail_failed(title, args.imap_host, args.smtp_host, failure),
        )
        return ToolResult(
            content=f"The sign-in to {args.imap_host} failed, nothing was added. "
            + _failure_words(failure),
        )

    await _mark_used(ctx, used, args.display_name)
    found, synced, total = await trial.folders_found(ctx.db, account_id)
    chip = card.account_chip(account_id, args.display_name, dav=False, address=args.email)
    await writer.update_item(ctx.chat_id, item_id, card.mail_passed(
        title, args.imap_host, args.smtp_host, chip, found, (synced, total),
    ))
    async with ctx.db.session() as session:
        prefs = await session.get(AccountPrefs, account_id)
        spam, orders = (prefs.spam_enabled, prefs.orders_enabled) if prefs else (False, False)
    return ToolResult(
        content=(
            f"Signed in. The account “{args.display_name}” now exists (id {account_id}) and "
            f"its first sync has begun: {found} folders found. Spam detection is "
            f"{'on' if spam else 'off'}, order bundling {'on' if orders else 'off'}. Outgoing "
            "mail was not tried: it is checked when the first mail is sent."
        ),
        receipts=[ReceiptDraft(
            sentence=f"Added the mail account {args.display_name}", icon="account", chips=[chip],
        )],
    )


class DavAccountArgs(BaseModel):
    """A calendar and contacts server (CalDAV/CardDAV) to add and sign in to."""

    url: str = Field(
        max_length=2000,
        description="The server's address, e.g. https://cloud.example.org/remote.php/dav/",
    )
    username: str = Field(max_length=320)
    display_name: str = Field(min_length=1, max_length=100)
    password_secret: str = Field(default="password", pattern=_SECRET_NAME)


async def _plan_dav(ctx: ToolContext, args: DavAccountArgs) -> Plan:
    return Plan(kind="account.create", changes=[PlannedChange(
        sentence=f"Add the calendars and contacts at {_host_of(args.url)} as {args.display_name}",
    )])


async def _test_dav_account(
    ctx: ToolContext, args: DavAccountArgs, guard: dict[str, Any] | None,
) -> ToolResult:
    from mail_verdict.api.dav_accounts import require_dav_support

    owner = ctx.scope.require_user()
    try:
        await require_dav_support()
    except HTTPException:
        return ToolResult(
            content="This server cannot sync calendars and contacts (its PostIMAP is too old).",
            is_error=True,
        )
    async with ctx.db.session() as session:
        taken = await session.scalar(
            select(DavAccount.id)
            .join(DavAccountOwner, DavAccountOwner.dav_account_id == DavAccount.id)
            .where(
                DavAccountOwner.user_id == owner,
                DavAccount.name == owned_account_name(owner, args.display_name),
            )
        )
    if taken is not None:
        return ToolResult(
            content=f"A calendar account called “{args.display_name}” already exists; "
            "pick another display_name.",
            is_error=True,
        )
    if missing := await _missing(ctx, [args.password_secret]):
        return _missing_result(missing)

    host = _host_of(args.url)
    title = f"Connecting {host}"
    writer = chat.writer()
    item_id = await writer.add_item(ctx.chat_id, ctx.run_id, card.dav_running(title, host))
    try:
        account_id = await apply.insert_trial_dav_account(
            ctx.db, owner=owner, chat_id=ctx.chat_id, display_name=args.display_name,
            url=args.url, username=args.username, password_secret=args.password_secret,
        )
    except apply.ApplyFailed as exc:
        failure = card.Failure(reason="other", text="The account could not be created.",
                               server_said=None)
        await writer.update_item(ctx.chat_id, item_id, card.dav_failed(title, host, failure))
        if exc.code == "secret_missing" and exc.secret_name:
            return _missing_result([exc.secret_name])
        return ToolResult(content="The account could not be created.", is_error=True)

    sign_in = await trial.watch_dav(ctx.db, account_id)
    adopted = sign_in.signed_in and await trial.adopt_dav(ctx.db, account_id, owner)
    if not adopted:
        await trial.discard(ctx.db, account_id)
        failure = card.classify(sign_in.error, host, timed_out=not sign_in.error)
        await writer.update_item(ctx.chat_id, item_id, card.dav_failed(title, host, failure))
        return ToolResult(
            content=f"The sign-in to {host} failed, nothing was added. " + _failure_words(failure),
        )

    await _mark_used(ctx, [args.password_secret], args.display_name)
    calendars, addressbooks = await trial.collections_found(ctx.db, account_id)
    chip = card.account_chip(account_id, args.display_name, dav=True, address=None)
    await writer.update_item(
        ctx.chat_id, item_id, card.dav_passed(title, host, chip, calendars, addressbooks),
    )
    return ToolResult(
        content=(
            f"Signed in. The account “{args.display_name}” now exists (id {account_id}): "
            f"{calendars} calendars and {addressbooks} address books found so far."
        ),
        receipts=[ReceiptDraft(
            sentence=f"Added the calendars and contacts of {args.display_name}", icon="account",
            chips=[chip],
        )],
    )


# --- Existing accounts ------------------------------------------------------------


class AccountRef(BaseModel):
    """One of the person's accounts: a mail account or a calendar and
    contacts account."""

    account_id: uuid.UUID | None = None
    dav_account_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> AccountRef:
        if (self.account_id is None) == (self.dav_account_id is None):
            raise ValueError("give exactly one of account_id and dav_account_id")
        return self


async def _health(ctx: ToolContext, ref: AccountRef) -> repair.AccountHealth | None:
    """The account's health, or None when it is not the person's."""
    try:
        if ref.account_id is not None:
            ctx.scope.require_account(ref.account_id)
            return await repair.mail_health(ctx.db, ref.account_id)
        ctx.scope.require_dav_account(ref.dav_account_id)
        assert ref.dav_account_id is not None
        return await repair.dav_health(ctx.db, ref.dav_account_id)
    except ScopeDenied:
        return None


async def _check_account(
    ctx: ToolContext, args: AccountRef, guard: dict[str, Any] | None,
) -> ToolResult:
    health = await _health(ctx, args)
    if health is None:
        return ToolResult(content="That is not one of the person's accounts.", is_error=True)
    what = "mail" if health.kind == "mail" else "calendars and contacts"
    lines = [
        f"Account “{health.name}” ({what})",
        f"Server: {health.host}, signs in as {health.user}",
        f"State: {health.state}",
        f"Has worked before: {'yes' if health.ever_connected else 'no'}",
    ]
    if health.smtp_host:
        lines.append(f"Outgoing server: {health.smtp_host}")
    if health.error:
        failure = card.classify(health.error, health.host)
        lines.append(f"Problem: {_failure_words(failure)}")
    return ToolResult(content="\n".join(lines), sentence=f"Looked at the account {health.name}")


class ReplacePasswordArgs(AccountRef):
    """Give an existing account a new password and test it."""

    password_secret: str = Field(default="password", pattern=_SECRET_NAME)
    smtp_password_secret: str | None = Field(
        default=None, pattern=_SECRET_NAME,
        description="For a mail account whose sending password differs",
    )


async def _plan_replace(ctx: ToolContext, args: ReplacePasswordArgs) -> Plan:
    health = await _health(ctx, args)
    name = health.name if health else "the account"
    return Plan(kind="account.credentials", changes=[
        PlannedChange(sentence=f"Give {name} a new password"),
    ])


async def _replace_password(
    ctx: ToolContext, args: ReplacePasswordArgs, guard: dict[str, Any] | None,
) -> ToolResult:
    health = await _health(ctx, args)
    if health is None:
        return ToolResult(content="That is not one of the person's accounts.", is_error=True)
    is_mail = args.account_id is not None
    used = [args.password_secret]
    if is_mail and health.smtp_host:
        used.append(args.smtp_password_secret or args.password_secret)
    if missing := await _missing(ctx, used):
        return _missing_result(missing)

    title = f"Testing the new password for {health.name}"
    host = health.host if is_mail else _host_of(health.host)
    running = (
        card.mail_running(title, host, health.smtp_host) if is_mail
        else card.dav_running(title, host)
    )
    writer = chat.writer()
    item_id = await writer.add_item(ctx.chat_id, ctx.run_id, running)
    since = await repair.database_now(ctx.db)
    try:
        if args.account_id is not None:
            await apply.replace_mail_passwords(
                ctx.db, chat_id=ctx.chat_id, account_id=args.account_id,
                imap_secret=args.password_secret,
                smtp_secret=used[1] if len(used) > 1 else None,
            )
            restarted = await repair.database_now(ctx.db)
            sign_in = await repair.watch_mail_restart(
                ctx.db, args.account_id, since, restarted,
            )
        else:
            assert args.dav_account_id is not None
            await apply.replace_dav_password(
                ctx.db, chat_id=ctx.chat_id, dav_account_id=args.dav_account_id,
                password_secret=args.password_secret,
            )
            restarted = await repair.database_now(ctx.db)
            sign_in = await repair.watch_dav_restart(
                ctx.db, args.dav_account_id, since, restarted,
            )
    except apply.ApplyFailed as exc:
        failure = card.Failure(reason="other", text="The password could not be written.",
                               server_said=None)
        await writer.update_item(ctx.chat_id, item_id, (
            card.mail_failed(title, host, health.smtp_host, failure) if is_mail
            else card.dav_failed(title, host, failure)
        ))
        if exc.code == "secret_missing" and exc.secret_name:
            return _missing_result([exc.secret_name])
        return ToolResult(content="The password could not be written.", is_error=True)

    account_id = args.account_id or args.dav_account_id
    assert account_id is not None
    chip = card.account_chip(account_id, health.name, dav=not is_mail, address=None)
    if not sign_in.signed_in:
        failure = card.classify(sign_in.error, host, timed_out=not sign_in.error)
        await writer.update_item(ctx.chat_id, item_id, (
            card.mail_failed(title, host, health.smtp_host, failure) if is_mail
            else card.dav_failed(title, host, failure)
        ))
        return ToolResult(
            content="The account now has the new password, but the sign-in failed. "
            + _failure_words(failure),
            receipts=[ReceiptDraft(
                sentence=f"Gave {health.name} the new password", icon="account", chips=[chip],
            )],
        )

    await _mark_used(ctx, used, health.name)
    if is_mail:
        found, synced, total = await trial.folders_found(ctx.db, account_id)
        passed = card.mail_passed(title, host, health.smtp_host, chip, found, (synced, total))
    else:
        calendars, addressbooks = await trial.collections_found(ctx.db, account_id)
        passed = card.dav_passed(title, host, chip, calendars, addressbooks)
    await writer.update_item(ctx.chat_id, item_id, passed)
    return ToolResult(
        content=f"Signed in with the new password; “{health.name}” works again.",
        receipts=[ReceiptDraft(
            sentence=f"Gave {health.name} the new password", icon="account", chips=[chip],
        )],
    )


TOOLS: list[ToolSpec] = [
    ToolSpec(
        name="list_secrets",
        description=(
            "The secrets the person entered in this chat, by name, and whether each is still "
            "set, used for an account, expired or removed. Values are never shown."
        ),
        input_model=_NoArgs,
        run=_list_secrets,
        starting=lambda args: "Looking at the keys of this chat",
    ),
    ToolSpec(
        name="request_secret",
        description=(
            "Put a key field into the chat for a password or other secret the person has to "
            "enter. Never ask for a password in a message. End your turn after calling it."
        ),
        input_model=RequestSecretArgs,
        run=_request_secret,
        starting=lambda args: f"Asking for {args.field_label.lower()}",
    ),
    ToolSpec(
        name="test_mail_account",
        description=(
            "Sign in to a mail account with a secret of this chat and, if it works, add it to "
            "the person's accounts. A failed sign-in adds nothing. Shows the result as a card."
        ),
        input_model=MailAccountArgs,
        plan=_plan_mail,
        run=_test_mail_account,
    ),
    ToolSpec(
        name="test_calendar_account",
        description=(
            "Sign in to a CalDAV/CardDAV server (calendars and contacts) with a secret of this "
            "chat and, if it works, add it to the person's accounts. A failed sign-in adds "
            "nothing."
        ),
        input_model=DavAccountArgs,
        plan=_plan_dav,
        run=_test_dav_account,
    ),
    ToolSpec(
        name="check_account",
        description=(
            "How one of the person's accounts is doing: its server, sign-in name, state, "
            "whether it ever worked, and its error."
        ),
        input_model=AccountRef,
        run=_check_account,
        starting=lambda args: "Looking at the account",
    ),
    ToolSpec(
        name="replace_account_password",
        description=(
            "Give one of the person's accounts a new password from a secret of this chat and "
            "test the sign-in. The server address and sign-in name cannot be changed."
        ),
        input_model=ReplacePasswordArgs,
        plan=_plan_replace,
        run=_replace_password,
    ),
]
