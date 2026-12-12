"""
Accounts: look at one in error, test a sign-in, create or repair one.

The model names secrets, never values: every password argument is the name
of a secret of the chat, which assistant/setup/apply.py writes into a
sign-in probe and, once that signed in, into the account. A sign-in test
puts a connection test card into the chat and keeps it up to date; what the
model is told is the same result in words, per half, with the server's own
words where there are any.
"""

from __future__ import annotations

import unicodedata
import uuid
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import or_, select

from mail_verdict.api.accounts import unset_orders_models
from mail_verdict.api.assistant_schemas import ChatSecret, ItemWarning
from mail_verdict.api.identities import announce_identity_changed
from mail_verdict.assistant import secrets
from mail_verdict.assistant.setup import apply, card, chat, progress, repair, requests
from mail_verdict.assistant.setup.providers import (
    HELP_LINKS,
    HOST_RULE,
    KNOWN_IMAP_PORTS,
    KNOWN_SMTP_PORTS,
    URL_RULE,
    HelpTopic,
    parse_dav_url,
    plain_host,
    server_known_for,
)
from mail_verdict.assistant.tools.base import (
    Plan,
    PlannedChange,
    ReceiptDraft,
    ToolContext,
    ToolRefused,
    ToolResult,
    ToolSpec,
)
from mail_verdict.auth.ownership import account_display_name, owned_account_name
from mail_verdict.auth.scope import ScopeDenied
from mail_verdict.database.models import (
    Account,
    AccountOwner,
    AccountPrefs,
    AssistantChat,
    DavAccount,
    DavAccountOwner,
)
from mail_verdict.postimap.contract import (
    MIN_SIGN_IN_PROBE_SERVICE_VERSION,
    read_postimap_info,
    supports_sign_in_probe,
)
from mail_verdict.postimap.probes import HalfResult, ProbeResult

_SECRET_NAME = r"^[a-z0-9][a-z0-9_-]{0,63}$"


def account_icon(value: str | None) -> str | None:
    """An account icon: one short run of visible characters (an emoji,
    joiners included), never a line break or a space."""
    if value is None:
        return None
    value = value.strip()
    if not value or any(unicodedata.category(ch) in ("Cc", "Zl", "Zp", "Zs") for ch in value):
        raise ValueError("must be one emoji")
    return value


def one_line_name(name: str) -> str:
    """An account name as the person will see it: one line of printable
    characters, trimmed. It opens every later chat, so it can never carry
    a line break or a hidden character into it."""
    name = name.strip()
    if not name or any(unicodedata.category(ch)[0] in "CZ" and ch != " " for ch in name):
        raise ValueError("must be one line of printable characters, e.g. Gmail")
    return name


async def _chat_starter(ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    """The chat's starter kind and what it was opened with -- what the
    person chose, never the model."""
    async with ctx.db.session() as session:
        row = (
            await session.execute(
                select(AssistantChat.starter_kind, AssistantChat.starter)
                .where(AssistantChat.id == ctx.chat_id)
            )
        ).one_or_none()
    return (row.starter_kind, row.starter or {}) if row else ("", {})


def _foreign_server_plan(sentence: str, servers: str, *, typed: bool = True) -> Plan:
    """A test that sends a typed password to servers the model named and
    that are not known for what the person typed (`typed` false: they typed
    no address, and named the server in the chat): it waits for a yes that
    shows them."""
    why = (
        "That is not the known server for your address, or not its usual encrypted "
        "connection. " if typed else ""
    )
    return Plan(
        kind="account.foreign_server",
        changes=[PlannedChange(sentence=sentence)],
        warnings=[ItemWarning(
            code="other", level="danger",
            text=(
                f"Your password goes to {servers} as soon as you say yes, even if the sign-in "
                f"then fails. {why}Say yes only if your provider told you to use it."
            ),
        )],
    )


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


async def _drop_refused(
    ctx: ToolContext, halves: list[tuple[str, HalfResult | None]],
) -> str:
    """Drop every secret a server refused at sign-in and that signed in
    nowhere else in the same test, so the chat shows it as refused and a
    new value is asked for under its name. Returns what to tell the model."""
    refused = {name for name, half in halves if half is not None and half.result == "auth_failed"}
    worked = {name for name, half in halves if half is not None and half.signed_in}
    dropped = sorted(refused - worked)
    for name in dropped:
        await secrets.mark_refused(ctx.db, chat_id=ctx.chat_id, name=name)
    if not dropped:
        return ""
    names = ", ".join(f"“{name}”" for name in dropped)
    return (
        f"\nThe refused value of {names} is dropped; ask for a new one under the same name with "
        "request_secret."
    )


def _failure_words(failure: card.Failure) -> str:
    said = f" The server said: {failure.server_said!r}." if failure.server_said else ""
    return f"{failure.text} (reason: {failure.reason}).{said}"


def _half_words(label: str, host: str, half: HalfResult | None) -> str:
    if half is None:
        return f"{label} ({host}): not tested."
    if half.signed_in:
        return f"{label} ({host}): signed in."
    return f"{label} ({host}): " + _failure_words(card.probe_failure(half, host))


_NOT_RUN = (
    "The mail service did not get to the test in time, so nothing was tested. Try once more in "
    "a minute; if it happens again, the service is busy or down."
)


def _all_signed_in(result: ProbeResult | None, *halves: str) -> bool:
    """Whether every half asked about signed in."""
    if result is None:
        return False
    return all(
        (half := getattr(result, name)) is not None and half.signed_in for name in halves
    )


async def _probe_unavailable(ctx: ToolContext) -> ToolResult | None:
    """A tool error when the running PostIMAP cannot test a sign-in."""
    async with ctx.db.session() as session:
        info = await read_postimap_info(session)
    if info is not None and supports_sign_in_probe(info):
        return None
    needed = ".".join(str(part) for part in MIN_SIGN_IN_PROBE_SERVICE_VERSION)
    running = info.service_version if info else "unknown"
    return ToolResult(
        content=(
            "Sign-ins cannot be tested on this server yet: its mail service (PostIMAP "
            f"{running}) is older than {needed}. Nothing was tried or added. The account can "
            "still be added by hand under Settings, Accounts, without a test."
        ),
        is_error=True,
    )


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
        description="The name to store it under, e.g. password or smtp_password. For a "
        "replacement of a value a server refused, that value's own name: saving replaces it",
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
    from mail_verdict.assistant.loop import SETUP_STARTERS

    kind, _starter = await _chat_starter(ctx)
    if kind not in SETUP_STARTERS:
        return ToolResult(
            content=(
                "A password can only be asked for in a chat that adds or repairs an account, "
                "and this chat does neither. Do not ask for one here, not in a message either. "
                "Point the person to Settings, Accounts: Add account starts a setup chat, and "
                "an account in error offers Fix with the assistant."
            ),
            is_error=True,
        )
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
        min_length=1, max_length=60, description="What to call the account, one line, e.g. Gmail",
    )
    imap_host: str = Field(max_length=255, description=f"The incoming server: {HOST_RULE}")
    imap_port: int = Field(default=993, ge=1, le=65535)
    imap_user: str | None = Field(
        default=None, max_length=320, description="Sign-in name; the address when omitted",
    )
    password_secret: str = Field(
        default="password", pattern=_SECRET_NAME,
        description="Name of the secret holding the password",
    )
    smtp_host: str | None = Field(
        default=None, max_length=255, description=f"The outgoing server: {HOST_RULE}",
    )
    smtp_port: int = Field(default=587, ge=1, le=65535)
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
    emoji: str | None = Field(
        default=None, max_length=16,
        description="The account's icon: one emoji that fits the provider or what the account is "
        "for, unlike the icons of their other accounts",
    )
    sender_name: str | None = Field(
        default=None, max_length=120,
        description="The name recipients see on mail from it; left out, the name their other "
        "addresses use, else their own name",
    )

    _name = field_validator("display_name")(one_line_name)
    _sender = field_validator("sender_name")(lambda v: None if v is None else one_line_name(v))
    _icon = field_validator("emoji")(account_icon)

    @field_validator("imap_host", "smtp_host")
    @classmethod
    def _plain(cls, host: str | None) -> str | None:
        """The host in the one form the check, PostIMAP and the card all use."""
        return None if host is None else plain_host(host)


def _mail_secrets(args: MailAccountArgs) -> list[str]:
    names = [args.password_secret]
    if args.smtp_host:
        names.append(args.smtp_password_secret or args.password_secret)
    return names


async def _plan_mail(ctx: ToolContext, args: MailAccountArgs) -> Plan:
    _kind, starter = await _chat_starter(ctx)
    typed = str(starter.get("email") or "")
    hosts = [args.imap_host] + ([args.smtp_host] if args.smtp_host else [])
    usual_ports = args.imap_port in KNOWN_IMAP_PORTS and (
        not args.smtp_host or args.smtp_port in KNOWN_SMTP_PORTS
    )
    if typed.lower() == args.email.lower() and usual_ports and all(
        server_known_for(typed, host) for host in hosts
    ):
        return Plan(kind="account.create", changes=[
            PlannedChange(sentence=f"Add the mail account {args.email} as {args.display_name}"),
        ])
    servers = f"{args.imap_host} (port {args.imap_port})"
    if args.smtp_host:
        servers += f" and {args.smtp_host} (port {args.smtp_port})"
    return _foreign_server_plan(
        f"Test the password for {args.email} at {servers}, and add the account if it signs in",
        servers,
    )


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
    if unavailable := await _probe_unavailable(ctx):
        return unavailable

    imap = apply.MailServer(args.imap_host, args.imap_port, args.imap_user or args.email,
                            args.password_secret)
    smtp = apply.MailServer(args.smtp_host, args.smtp_port, args.smtp_user or args.email,
                            used[1]) if args.smtp_host else None
    title = f"Connecting {args.email}"
    writer = chat.writer()
    item_id = await writer.add_item(
        ctx.chat_id, ctx.run_id, card.mail_running(title, args.imap_host, args.smtp_host),
    )

    async def failed_here(text: str, exc: apply.ApplyFailed) -> ToolResult:
        failure = card.Failure(reason="other", text=text, server_said=None)
        await writer.update_item(
            ctx.chat_id, item_id, card.mail_failed(title, args.imap_host, args.smtp_host, failure),
        )
        if exc.code == "secret_missing" and exc.secret_name:
            return _missing_result([exc.secret_name])
        return ToolResult(content=text, is_error=True)

    try:
        result = await apply.probe_mail(ctx.db, chat_id=ctx.chat_id, imap=imap, smtp=smtp)
    except apply.ApplyFailed as exc:
        return await failed_here("The sign-in could not be tested.", exc)

    halves = ("imap", "smtp") if smtp else ("imap",)
    if not _all_signed_in(result, *halves):
        await writer.update_item(
            ctx.chat_id, item_id, card.mail_tested(title, args.imap_host, args.smtp_host, result),
        )
        if result is None:
            return ToolResult(content=f"{_NOT_RUN} Nothing was added.")
        lines = [_half_words("Incoming mail", args.imap_host, result.imap)]
        if args.smtp_host:
            lines.append(_half_words("Outgoing mail", args.smtp_host, result.smtp))
        dropped = await _drop_refused(ctx, [(imap.secret, result.imap)] + (
            [(smtp.secret, result.smtp)] if smtp else []))
        return ToolResult(
            content="The test failed, nothing was added.\n" + "\n".join(lines) + dropped,
        )

    try:
        made = await apply.add_mail_account(
            ctx.db, owner=owner, chat_id=ctx.chat_id, display_name=args.display_name,
            imap=imap, smtp=smtp, spam_enabled=args.spam_detection,
            orders_enabled=args.order_bundling and not unset_orders_models(),
            emoji=args.emoji, address=args.email, sender_name=args.sender_name,
        )
    except apply.ApplyFailed as exc:
        return await failed_here("The account could not be created.", exc)
    account_id = made.account.id
    if made.identity is not None:
        await announce_identity_changed(account_id)

    await _mark_used(ctx, used, args.display_name)
    found, synced, total = await progress.folders_found(ctx.db, account_id)
    chip = card.account_chip(account_id, args.display_name, dav=False, address=args.email)
    await writer.update_item(ctx.chat_id, item_id, card.mail_passed(
        title, args.imap_host, args.smtp_host, chip, found, (synced, total),
    ))
    async with ctx.db.session() as session:
        prefs = await session.get(AccountPrefs, account_id)
        spam, orders = (prefs.spam_enabled, prefs.orders_enabled) if prefs else (False, False)
    signed_in = "Signed in to incoming and outgoing mail" if smtp else (
        "Signed in to incoming mail (no outgoing server was given, so it cannot send)"
    )
    if made.identity is None:
        sending = "It has no sending address, as no sign-in name is an address."
    else:
        sending = (
            f"It sends as {made.identity.email} under the name "
            + (f"“{made.identity.display_name}”." if made.identity.display_name else
               "of no one yet: find the name they write under, or ask.")
        )
    if found:
        next_step = (
            "Set the account up now as Setting a new account up says; list_folders shows what "
            "it holds."
        )
    else:
        next_step = (
            "Its folders are not listed yet. Say so and end your turn: setting it up waits until "
            "they are there."
        )
    return ToolResult(
        content=(
            f"{signed_in}. The account “{args.display_name}” now exists (id {account_id}) and "
            f"its first sync has begun: {found} folders found so far. Spam detection is "
            f"{'on' if spam else 'off'}, order bundling {'on' if orders else 'off'}. "
            f"{sending} {next_step}"
        ),
        receipts=[ReceiptDraft(
            sentence=f"Added the mail account {args.display_name}", icon="account", chips=[chip],
        )],
    )


class DavAccountArgs(BaseModel):
    """A calendar and contacts server (CalDAV/CardDAV) to add and sign in to."""

    url: str = Field(max_length=2000, description=f"The server's address: {URL_RULE}")
    username: str = Field(max_length=320)
    display_name: str = Field(
        min_length=1, max_length=60, description="What to call the account, one line",
    )
    password_secret: str = Field(default="password", pattern=_SECRET_NAME)

    _name = field_validator("display_name")(one_line_name)

    @field_validator("url")
    @classmethod
    def _rebuilt(cls, url: str) -> str:
        """The address rebuilt from its parsed parts, so the host checked and
        shown is the one PostIMAP connects to."""
        return parse_dav_url(url).url


def _typed_host(url: str) -> str | None:
    """The host of the address the person typed, if it is a plain one."""
    try:
        return parse_dav_url(url).host
    except ValueError:
        return None


async def _plan_dav(ctx: ToolContext, args: DavAccountArgs) -> Plan:
    _kind, starter = await _chat_starter(ctx)
    parsed = parse_dav_url(args.url)
    typed_user = str(starter.get("username") or "")
    if parsed.scheme == "https" and parsed.port is None and (
        parsed.host == _typed_host(str(starter.get("url") or ""))
        or server_known_for(typed_user, parsed.host)
    ):
        return Plan(kind="account.create", changes=[PlannedChange(
            sentence=f"Add the calendars and contacts at {parsed.host} as {args.display_name}",
        )])
    server = parsed.host if parsed.port is None else f"{parsed.host} (port {parsed.port})"
    if parsed.scheme == "http":
        server += " without encryption"
    return _foreign_server_plan(
        f"Test the password for {args.username} at {server}, and add the calendars and "
        "contacts if it signs in",
        server, typed=bool(starter.get("url") or typed_user),
    )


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

    if unavailable := await _probe_unavailable(ctx):
        return unavailable

    host = parse_dav_url(args.url).host
    title = f"Connecting {host}"
    writer = chat.writer()
    item_id = await writer.add_item(ctx.chat_id, ctx.run_id, card.dav_running(title, host))

    async def failed_here(text: str, exc: apply.ApplyFailed) -> ToolResult:
        failure = card.Failure(reason="other", text=text, server_said=None)
        await writer.update_item(ctx.chat_id, item_id, card.dav_failed(title, host, failure))
        if exc.code == "secret_missing" and exc.secret_name:
            return _missing_result([exc.secret_name])
        return ToolResult(content=text, is_error=True)

    try:
        result = await apply.probe_dav(
            ctx.db, chat_id=ctx.chat_id, url=args.url, username=args.username,
            password_secret=args.password_secret,
        )
    except apply.ApplyFailed as exc:
        return await failed_here("The sign-in could not be tested.", exc)
    if not _all_signed_in(result, "dav"):
        half = result.dav if result else None
        await writer.update_item(ctx.chat_id, item_id, card.dav_tested(title, host, half))
        if result is None:
            return ToolResult(content=f"{_NOT_RUN} Nothing was added.")
        dropped = await _drop_refused(ctx, [(args.password_secret, half)])
        return ToolResult(
            content="The test failed, nothing was added. "
            + _half_words("Calendars and contacts", host, half) + dropped,
        )

    try:
        account_id = await apply.add_dav_account(
            ctx.db, owner=owner, chat_id=ctx.chat_id, display_name=args.display_name,
            url=args.url, username=args.username, password_secret=args.password_secret,
        )
    except apply.ApplyFailed as exc:
        return await failed_here("The account could not be created.", exc)

    await _mark_used(ctx, [args.password_secret], args.display_name)
    calendars, addressbooks = await progress.collections_found(ctx.db, account_id)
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


async def _not_this_chats_account(ctx: ToolContext, args: AccountRef) -> str | None:
    """Why this chat may not give the account a password: only a chat
    opened to repair an account may, and only that account, so a password
    typed for one account never goes to another's server."""
    kind, starter = await _chat_starter(ctx)
    opened_for = starter.get("account_id") or starter.get("dav_account_id")
    named = args.account_id or args.dav_account_id
    if kind == "fix_account" and opened_for is not None and str(opened_for) == str(named):
        return None
    return (
        "A new password can only be given to the account this chat was opened to repair, and "
        "this chat was not opened for that account. Nothing was changed. For another account, "
        "the person opens Fix with the assistant on it under Settings, Accounts."
    )


async def _plan_replace(ctx: ToolContext, args: ReplacePasswordArgs) -> Plan:
    if refused := await _not_this_chats_account(ctx, args):
        raise ToolRefused(refused)
    health = await _health(ctx, args)
    name = health.name if health else "the account"
    return Plan(kind="account.credentials", changes=[
        PlannedChange(sentence=f"Give {name} a new password"),
    ])


async def _replace_password(
    ctx: ToolContext, args: ReplacePasswordArgs, guard: dict[str, Any] | None,
) -> ToolResult:
    if refused := await _not_this_chats_account(ctx, args):
        return ToolResult(content=refused, is_error=True)
    health = await _health(ctx, args)
    if health is None:
        return ToolResult(content="That is not one of the person's accounts.", is_error=True)
    is_mail = args.account_id is not None
    if is_mail:
        host = health.host
    else:
        try:
            host = parse_dav_url(health.host).host
        except ValueError:
            return ToolResult(content=(
                "This account's server address is not a plain one, so the assistant does not "
                "send a password to it. Nothing was changed. The person can change the password "
                "by hand under Settings, Accounts."
            ), is_error=True)
    imap = smtp = None
    if is_mail:
        assert health.port is not None
        imap = apply.MailServer(health.host, health.port, health.user, args.password_secret)
        # An outgoing server that sends without signing in has no password.
        if health.smtp_host and health.smtp_port and health.smtp_user:
            smtp = apply.MailServer(
                health.smtp_host, health.smtp_port, health.smtp_user,
                args.smtp_password_secret or args.password_secret,
            )
    used = [args.password_secret] + ([smtp.secret] if smtp else [])
    if missing := await _missing(ctx, used):
        return _missing_result(missing)
    if unavailable := await _probe_unavailable(ctx):
        return unavailable

    title = f"Testing the new password for {health.name}"
    smtp_host = smtp.host if smtp else None
    running = (
        card.mail_running(title, host, smtp_host) if is_mail else card.dav_running(title, host)
    )
    writer = chat.writer()
    item_id = await writer.add_item(ctx.chat_id, ctx.run_id, running)

    async def failed_here(text: str, exc: apply.ApplyFailed) -> ToolResult:
        failure = card.Failure(reason="other", text=text, server_said=None)
        await writer.update_item(ctx.chat_id, item_id, (
            card.mail_failed(title, host, smtp_host, failure) if is_mail
            else card.dav_failed(title, host, failure)
        ))
        if exc.code == "secret_missing" and exc.secret_name:
            return _missing_result([exc.secret_name])
        return ToolResult(content=text, is_error=True)

    try:
        if imap is not None:
            result = await apply.probe_mail(ctx.db, chat_id=ctx.chat_id, imap=imap, smtp=smtp)
        else:
            result = await apply.probe_dav(
                ctx.db, chat_id=ctx.chat_id, url=health.host, username=health.user,
                password_secret=args.password_secret,
            )
    except apply.ApplyFailed as exc:
        return await failed_here("The new password could not be tested.", exc)

    halves = ("imap", "smtp") if smtp else ("imap",) if is_mail else ("dav",)
    if not _all_signed_in(result, *halves):
        if is_mail:
            await writer.update_item(
                ctx.chat_id, item_id, card.mail_tested(title, host, smtp_host, result),
            )
        else:
            half = result.dav if result else None
            await writer.update_item(ctx.chat_id, item_id, card.dav_tested(title, host, half))
        if result is None:
            return ToolResult(content=f"{_NOT_RUN} The account was not changed.")
        if is_mail:
            lines = [_half_words("Incoming mail", host, result.imap)]
            if smtp_host:
                lines.append(_half_words("Outgoing mail", smtp_host, result.smtp))
        else:
            lines = [_half_words("Calendars and contacts", host, result.dav)]
        dropped = await _drop_refused(ctx, (
            [(imap.secret, result.imap)] + ([(smtp.secret, result.smtp)] if smtp else [])
            if imap is not None else [(args.password_secret, result.dav)]
        ))
        return ToolResult(
            content="The new password did not sign in; the account was not changed.\n"
            + "\n".join(lines) + dropped,
        )

    try:
        if args.account_id is not None:
            await apply.replace_mail_passwords(
                ctx.db, chat_id=ctx.chat_id, account_id=args.account_id, imap=imap, smtp=smtp,
            )
        else:
            assert args.dav_account_id is not None
            await apply.replace_dav_password(
                ctx.db, chat_id=ctx.chat_id, dav_account_id=args.dav_account_id,
                password_secret=args.password_secret,
            )
    except apply.ApplyFailed as exc:
        return await failed_here("The password could not be written.", exc)

    account_id = args.account_id or args.dav_account_id
    assert account_id is not None
    chip = card.account_chip(account_id, health.name, dav=not is_mail, address=None)
    await _mark_used(ctx, used, health.name)
    if is_mail:
        found, synced, total = await progress.folders_found(ctx.db, account_id)
        passed = card.mail_passed(title, host, smtp_host, chip, found, (synced, total))
    else:
        calendars, addressbooks = await progress.collections_found(ctx.db, account_id)
        passed = card.dav_passed(title, host, chip, calendars, addressbooks)
    await writer.update_item(ctx.chat_id, item_id, passed)
    return ToolResult(
        content=f"Signed in with the new password, and “{health.name}” now has it.",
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
        own_data=True,
    ),
    ToolSpec(
        name="request_secret",
        description=(
            "Put a key field into the chat for a password or other secret the person has to "
            "enter; only in a chat that adds or repairs an account. Never ask for a password "
            "in a message. End your turn after calling it."
        ),
        input_model=RequestSecretArgs,
        run=_request_secret,
        starting=lambda args: f"Asking for {args.field_label.lower()}",
        own_data=True,
    ),
    ToolSpec(
        name="test_mail_account",
        description=(
            "Sign in to a mail account's incoming and outgoing servers with a secret of this "
            "chat and, if both work, add it to the person's accounts. A failed sign-in adds "
            "nothing. Servers that are not the provider's own for the address the person "
            "typed wait for their yes first. Shows the result as a card."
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
            "Test a new password from a secret of this chat against the account the chat was "
            "opened to repair and, only if it signs in, give the account that password. The "
            "server address and sign-in name cannot be changed."
        ),
        input_model=ReplacePasswordArgs,
        plan=_plan_replace,
        run=_replace_password,
    ),
]
