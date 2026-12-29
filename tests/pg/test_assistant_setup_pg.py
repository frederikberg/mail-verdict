"""
Setting up an account from a chat, against a real PostIMAP and real mail
and calendar servers. Every test signs in through a PostIMAP sign-in probe
first: one that works on every half leaves an account owned by the chat's
user and a passed card with both halves signed in; one refused or
unreachable on either half leaves no account and a failed card saying, per
half, why; a PostIMAP too old to probe is said so and nothing is tried; and
an account in error is given a new password only once that signed in.

Where a typed password may go: to a server the model named that is not
known for the address the person typed, only after a yes; and it can only
be asked for in a setup or repair chat.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy import func, select, update
from testcontainers.core.container import DockerContainer

from mail_verdict.api.admin import list_dav_accounts
from mail_verdict.assistant import secrets
from mail_verdict.assistant.policy import must_confirm
from mail_verdict.assistant.setup import apply, progress
from mail_verdict.assistant.tools import setup as tools
from mail_verdict.assistant.tools.base import ToolRefused
from mail_verdict.auth.ownership import account_display_name
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    AccountOwner,
    AccountPrefs,
    AssistantItem,
    DavAccountOwner,
    Identity,
    PostimapInfo,
    SignInProbe,
    SyncState,
)
from tests.helpers.assistant_setup import (
    ChatKeys,
    SetupChat,
    chat_keys,
    close_setup_chat,
    new_setup_chat,
    open_for_repair,
    setup_env,
    signing_in,
)
from tests.setup.containers import (
    DOVECOT_ALIAS,
    DOVECOT_IMAP_PORT,
    DOVECOT_PASSWORD,
    DOVECOT_SUBMISSION_PORT,
    MAILPIT_ALIAS,
    MAILPIT_SMTP_PORT,
    RADICALE_ALIAS,
    RADICALE_PORT,
)

__all__ = ["chat_keys", "setup_env", "signing_in"]


@pytest_asyncio.fixture()
async def setup_chat(
    signing_in: DatabaseConnection, chat_keys: ChatKeys, setup_env: None,
    dovecot_container: DockerContainer, mailpit_container: DockerContainer,
) -> AsyncIterator[SetupChat]:
    yield await new_setup_chat(signing_in, chat_keys)
    close_setup_chat()


def _email() -> str:
    return f"setup-{uuid.uuid4().hex[:10]}@example.com"


def _mail_args(email: str, **overrides: Any) -> tools.MailAccountArgs:
    fields: dict[str, Any] = {
        "email": email, "display_name": f"Mail {email[:12]}", "imap_host": DOVECOT_ALIAS,
        "imap_port": DOVECOT_IMAP_PORT, "smtp_host": MAILPIT_ALIAS, "smtp_port": MAILPIT_SMTP_PORT,
    }
    return tools.MailAccountArgs(**{**fields, **overrides})


async def _store(sc: SetupChat, name: str, value: str) -> None:
    await secrets.store(sc.db, chat_id=sc.chat_id, name=name, value=SecretStr(value))


async def _accounts_named(sc: SetupChat, name: str) -> int:
    """How many of the person's accounts are called this."""
    async with sc.db.session() as session:
        names = await session.scalars(
            select(Account.name).join(AccountOwner, AccountOwner.account_id == Account.id)
            .where(AccountOwner.user_id == sc.user_id)
        )
        return [account_display_name(n) for n in names].count(name)


def _final_card(sc: SetupChat) -> dict[str, Any]:
    """The last card's fields after every update the test made to it."""
    (card,) = sc.writer.cards()[-1:]
    fields = dict(card)
    return fields | {k: v for u in sc.writer.updated for k, v in u.items() if k != "item_id"}


def _rows(card: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["id"]: row for row in card["rows"]}


async def _probes_left(sc: SetupChat) -> int:
    """Probe rows of the person's still there."""
    async with sc.db.session() as session:
        return int(await session.scalar(
            select(func.count()).select_from(SignInProbe)
            .where(SignInProbe.key_holder_id == sc.user_id)
        ) or 0)


@pytest.mark.asyncio
async def test_a_sign_in_that_works_on_both_halves_leaves_an_owned_account_and_a_passed_card(
    setup_chat: SetupChat,
) -> None:
    sc = setup_chat
    await _store(sc, "password", DOVECOT_PASSWORD)
    args = _mail_args(_email(), emoji="📮", sender_name="Setup Person")

    result = await tools._test_mail_account(await sc.ctx(), args, None)

    card = _final_card(sc)
    assert card["state"] == "passed", (result.content, card)
    rows = _rows(card)
    assert (rows["incoming"]["status"], rows["outgoing"]["status"]) == ("ok", "ok")
    account_id = uuid.UUID(card["account"]["id"])
    async with sc.db.session() as session:
        owner = await session.scalar(
            select(AccountOwner.user_id).where(AccountOwner.account_id == account_id)
        )
        prefs = await session.get(AccountPrefs, account_id)
    assert owner == sc.user_id and prefs is not None and prefs.emoji == "📮"
    async with sc.db.session() as session:
        identities = (await session.execute(
            select(Identity.email, Identity.display_name, Identity.is_default)
            .where(Identity.account_id == account_id)
        )).all()
    assert [tuple(i) for i in identities] == [(args.email, "Setup Person", True)]
    assert account_id in (await Scope.for_user(sc.db, sc.user_id)).account_ids
    assert [r.sentence for r in result.receipts] == [f"Added the mail account {args.display_name}"]
    (used,) = await secrets.list_for_chat(sc.db, sc.chat_id)
    assert (used.state, used.used_for) == ("used", args.display_name)
    assert await _probes_left(sc) == 0, "the probe row is deleted once read"


@pytest.mark.asyncio
async def test_a_refused_incoming_sign_in_leaves_no_account_and_passes_on_the_servers_words(
    setup_chat: SetupChat,
) -> None:
    sc = setup_chat
    await _store(sc, "password", "not-the-password")
    args = _mail_args(_email())

    result = await tools._test_mail_account(await sc.ctx(), args, None)

    card = _final_card(sc)
    assert card["state"] == "failed"
    rows = _rows(card)
    assert (rows["incoming"]["status"], rows["incoming"]["reason"]) == ("failed", "auth")
    assert rows["outgoing"]["status"] == "ok", "Mailpit takes any password"
    assert result.receipts == [] and "Authentication failed" in result.content
    assert await _accounts_named(sc, args.display_name) == 0
    (kept,) = await secrets.list_for_chat(sc.db, sc.chat_id)
    assert kept.state == "set", "a failed test keeps the secret for the next try"
    assert await _probes_left(sc) == 0


@pytest.mark.asyncio
async def test_a_refused_outgoing_sign_in_alone_leaves_no_account(setup_chat: SetupChat) -> None:
    sc = setup_chat
    await _store(sc, "password", DOVECOT_PASSWORD)
    await _store(sc, "smtp_password", "not-the-password")
    args = _mail_args(
        _email(), smtp_host=DOVECOT_ALIAS, smtp_port=DOVECOT_SUBMISSION_PORT,
        smtp_password_secret="smtp_password",
    )

    result = await tools._test_mail_account(await sc.ctx(), args, None)

    rows = _rows(_final_card(sc))
    assert rows["incoming"]["status"] == "ok"
    assert (rows["outgoing"]["status"], rows["outgoing"]["reason"]) == ("failed", "auth")
    assert "535" in result.content, result.content
    assert await _accounts_named(sc, args.display_name) == 0


@pytest.mark.asyncio
async def test_unreachable_servers_are_told_apart_per_half(setup_chat: SetupChat) -> None:
    sc = setup_chat
    await _store(sc, "password", DOVECOT_PASSWORD)
    # No such name for incoming; a name that resolves, on a port nothing
    # listens on, for outgoing.
    args = _mail_args(_email(), imap_host="imap.nonexistent.invalid", smtp_port=1)

    result = await tools._test_mail_account(await sc.ctx(), args, None)

    card = _final_card(sc)
    rows = _rows(card)
    assert card["state"] == "failed", result.content
    assert (rows["incoming"]["status"], rows["incoming"]["reason"]) == ("failed", "host_not_found")
    assert (rows["outgoing"]["status"], rows["outgoing"]["reason"]) == ("failed", "refused")
    assert await _accounts_named(sc, args.display_name) == 0


@pytest.mark.asyncio
async def test_an_insert_that_raises_after_a_pass_leaves_no_account_and_a_failed_card(
    setup_chat: SetupChat, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sc = setup_chat
    await _store(sc, "password", DOVECOT_PASSWORD)
    create = apply.create_mail_account

    async def refused_at_the_end(*args: Any, **values: Any) -> None:
        await create(*args, **values)
        raise RuntimeError(f"refused, with {values['imap_password']} in the text")

    monkeypatch.setattr(apply, "create_mail_account", refused_at_the_end)
    args = _mail_args(_email())
    result = await tools._test_mail_account(await sc.ctx(), args, None)

    assert result.is_error and "could not be created" in result.content
    assert _final_card(sc)["state"] == "failed"
    assert DOVECOT_PASSWORD not in result.content
    assert await _accounts_named(sc, args.display_name) == 0


@pytest.mark.asyncio
async def test_a_postimap_too_old_to_probe_is_said_so_and_nothing_is_tried(
    setup_chat: SetupChat,
) -> None:
    sc = setup_chat
    await _store(sc, "password", DOVECOT_PASSWORD)
    args = _mail_args(_email())
    async with sc.db.session() as session:
        running = await session.scalar(select(PostimapInfo.service_version))
        await session.execute(update(PostimapInfo).values(service_version="1.12.0"))
    try:
        result = await tools._test_mail_account(await sc.ctx(), args, None)
    finally:
        async with sc.db.session() as session:
            await session.execute(update(PostimapInfo).values(service_version=running))

    assert result.is_error and "1.12.0" in result.content and "1.13.0" in result.content
    assert sc.writer.cards() == []
    assert await _probes_left(sc) == 0
    assert await _accounts_named(sc, args.display_name) == 0


@pytest.mark.asyncio
async def test_a_passed_card_counts_the_first_sync_until_it_is_done(setup_chat: SetupChat) -> None:
    sc = setup_chat
    await _store(sc, "password", DOVECOT_PASSWORD)
    await tools._test_mail_account(await sc.ctx(), _mail_args(_email()), None)
    async with sc.db.session() as session:
        item = await session.scalar(
            select(AssistantItem).where(
                AssistantItem.chat_id == sc.chat_id, AssistantItem.kind == "connection_test",
            )
        )
        assert item is not None and item.payload["state"] == "passed"
        # As if the card had been written while the sync was still at its start.
        await session.execute(
            update(AssistantItem).where(AssistantItem.id == item.id).values(
                payload={**item.payload, "folders_synced": 0, "folders_total": None},
            ).execution_options(synchronize_session=False)
        )
    account_id = uuid.UUID(item.payload["account"]["id"])
    for _ in range(120):
        async with sc.db.session() as session:
            synced = (await session.execute(
                select(SyncState.folders_synced, SyncState.folders_total)
                .where(SyncState.account_id == account_id)
            )).one_or_none()
        if synced and synced.folders_total and synced.folders_synced == synced.folders_total:
            break
        await asyncio.sleep(0.5)
    else:
        pytest.fail(f"the first sync did not finish: {synced}")
    await progress.progress_once(sc.db, sc.user_id)
    async with sc.db.session() as session:
        payload = (await session.get(AssistantItem, item.id)).payload  # type: ignore[union-attr]
    assert payload["folders_total"] and payload["folders_synced"] == payload["folders_total"]


@pytest.mark.asyncio
async def test_an_account_gets_a_new_password_only_once_it_signs_in(setup_chat: SetupChat) -> None:
    sc = setup_chat
    await _store(sc, "password", DOVECOT_PASSWORD)
    await tools._test_mail_account(await sc.ctx(), _mail_args(_email()), None)
    account_id = uuid.UUID(_final_card(sc)["account"]["id"])
    ref = {"account_id": account_id}
    await open_for_repair(sc, account_id)
    async with sc.db.session() as session:
        before = await session.scalar(
            select(Account.connection).where(Account.id == account_id)
        )

    await _store(sc, "password", "a-wrong-one")
    sc.writer.updated.clear()
    wrong = await tools._replace_password(
        await sc.ctx(), tools.ReplacePasswordArgs(**ref), None,
    )
    card = _final_card(sc)
    assert card["state"] == "failed", wrong.content
    assert _rows(card)["incoming"]["reason"] == "auth"
    assert wrong.receipts == [] and "not changed" in wrong.content
    async with sc.db.session() as session:
        after = await session.scalar(
            select(Account.connection).where(Account.id == account_id)
        )
    assert after == before, "a password that did not sign in is never written"

    await _store(sc, "password", DOVECOT_PASSWORD)
    sc.writer.updated.clear()
    right = await tools._replace_password(
        await sc.ctx(), tools.ReplacePasswordArgs(**ref), None,
    )
    assert _final_card(sc)["state"] == "passed", right.content
    assert len(right.receipts) == 1


@pytest.mark.asyncio
async def test_a_foreign_account_cannot_be_looked_at_or_repaired(setup_chat: SetupChat) -> None:
    sc = setup_chat
    foreign = await new_setup_chat(sc.db, sc.keys)
    await _store(foreign, "password", DOVECOT_PASSWORD)
    await tools._test_mail_account(await foreign.ctx(), _mail_args(_email()), None)
    account_id = uuid.UUID(_final_card(foreign)["account"]["id"])
    sc.act()

    await _store(sc, "password", "mine")
    await open_for_repair(sc, account_id)
    looked = await tools._check_account(
        await sc.ctx(), tools.AccountRef(account_id=account_id), None,
    )
    repaired = await tools._replace_password(
        await sc.ctx(), tools.ReplacePasswordArgs(account_id=account_id), None,
    )
    assert looked.is_error and repaired.is_error
    assert "not one of the person's accounts" in repaired.content
    assert "foreign" not in looked.content and str(account_id) not in looked.content


@pytest.mark.asyncio
async def test_a_new_password_goes_only_to_the_account_the_chat_repairs(
    setup_chat: SetupChat,
) -> None:
    sc = setup_chat
    await _store(sc, "password", DOVECOT_PASSWORD)
    await tools._test_mail_account(await sc.ctx(), _mail_args(_email()), None)
    repaired = uuid.UUID(_final_card(sc)["account"]["id"])
    await _store(sc, "password", DOVECOT_PASSWORD)
    await tools._test_mail_account(await sc.ctx(), _mail_args(_email()), None)
    other = uuid.UUID(_final_card(sc)["account"]["id"])
    await _store(sc, "password", "typed-for-the-repaired-one")
    ctx = await sc.ctx()
    assert {repaired, other} <= set(ctx.scope.account_ids)

    for opened_for in (None, repaired):
        if opened_for is not None:
            await open_for_repair(sc, opened_for)
        sc.writer.added.clear()
        args = tools.ReplacePasswordArgs(account_id=other)
        with pytest.raises(ToolRefused, match="opened to repair"):
            await tools._plan_replace(ctx, args)
        refused = await tools._replace_password(ctx, args, None)

        assert refused.is_error and "opened to repair" in refused.content
        assert sc.writer.added == [], "nothing was tested, so no password left"


@pytest.mark.asyncio
async def test_calendar_and_contacts_sign_in_works_or_leaves_nothing(
    setup_chat: SetupChat, radicale_container: DockerContainer,
) -> None:
    sc = setup_chat
    await _store(sc, "password", "anything")
    good = tools.DavAccountArgs(
        url=f"http://{RADICALE_ALIAS}:{RADICALE_PORT}/", username=f"u{uuid.uuid4().hex[:8]}",
        display_name=f"Cal {uuid.uuid4().hex[:6]}",
    )
    await tools._test_dav_account(await sc.ctx(), good, None)
    card = _final_card(sc)
    assert card["state"] == "passed"
    dav_id = uuid.UUID(card["account"]["id"])
    async with sc.db.session() as session:
        owner = await session.scalar(
            select(DavAccountOwner.user_id).where(DavAccountOwner.dav_account_id == dav_id)
        )
    assert owner == sc.user_id
    assert dav_id in {a.id for a in await list_dav_accounts()}

    await _store(sc, "password", "anything")
    sc.writer.updated.clear()
    bad = tools.DavAccountArgs(
        url="https://dav.nonexistent.invalid/remote.php/dav/", username="u",
        display_name=f"Gone {uuid.uuid4().hex[:6]}",
    )
    result = await tools._test_dav_account(await sc.ctx(), bad, None)
    card = _final_card(sc)
    assert card["state"] == "failed", result.content
    assert _rows(card)["server"]["reason"] == "host_not_found"
    async with sc.db.session() as session:
        left = (await session.scalars(
            select(DavAccountOwner.dav_account_id).where(DavAccountOwner.user_id == sc.user_id)
        )).all()
    assert left == [dav_id]


async def _waits(sc: SetupChat, plan_of: Any, args: Any) -> tuple[bool, Any]:
    """Whether the call would wait for a yes with Ask before changes off,
    the way the loop decides it, and its plan."""
    plan = await plan_of(await sc.ctx(), args)
    waits = must_confirm(
        plan.kind, ask_before_changes=False, target_count=1, bulk_threshold=20,
        read_others_words=False,
    )
    return waits, plan


@pytest.mark.asyncio
async def test_a_server_not_known_for_the_typed_address_waits_and_nothing_is_sent_first(
    migrated_db: DatabaseConnection, chat_keys: ChatKeys, setup_env: None,
) -> None:
    email = _email().replace("example.com", "example.org")
    sc = await new_setup_chat(migrated_db, chat_keys, {"kind": "setup_mail", "email": email})
    try:
        await _store(sc, "password", "typed-for-the-person's-own-provider")
        args = _mail_args(
            email, imap_host="imap.elsewhere.example", smtp_host="smtp.elsewhere.example",
        )

        waits, plan = await _waits(sc, tools._plan_mail, args)

        assert waits
        shown = plan.changes[0].sentence + " ".join(w.text for w in plan.warnings)
        assert "imap.elsewhere.example" in shown and str(DOVECOT_IMAP_PORT) in shown
        assert "smtp.elsewhere.example" in shown
        assert await _probes_left(sc) == 0
        assert sc.writer.added == []

        # The model naming another address than the one typed does not make
        # its server known either.
        other = f"me-{uuid.uuid4().hex[:6]}@gmail.com"
        waits, _ = await _waits(sc, tools._plan_mail, _mail_args(
            other, imap_host="imap.gmail.com", smtp_host="smtp.gmail.com",
        ))
        assert waits

        dav_waits, _ = await _waits(sc, tools._plan_dav, tools.DavAccountArgs(
            url="https://dav.elsewhere.example/", username=email, display_name="Cal",
        ))
        assert dav_waits
    finally:
        close_setup_chat()


@pytest.mark.asyncio
async def test_a_known_server_on_an_unusual_port_or_without_encryption_waits(
    migrated_db: DatabaseConnection, chat_keys: ChatKeys, setup_env: None,
) -> None:
    email = f"me-{uuid.uuid4().hex[:6]}@example.org"
    sc = await new_setup_chat(migrated_db, chat_keys, {"kind": "setup_mail", "email": email})
    try:
        usual = {"imap_host": "mail.example.org", "imap_port": 993,
                 "smtp_host": "mail.example.org", "smtp_port": 587}
        waits, _ = await _waits(sc, tools._plan_mail, _mail_args(email, **usual))
        assert not waits
        for unusual in ({"imap_port": 1143}, {"smtp_port": 25}):
            waits, plan = await _waits(sc, tools._plan_mail, _mail_args(
                email, **{**usual, **unusual},
            ))
            assert waits, unusual
            assert str(next(iter(unusual.values()))) in plan.warnings[0].text
    finally:
        close_setup_chat()

    typed = "https://cloud.example.org/remote.php/dav/"
    sc = await new_setup_chat(migrated_db, chat_keys, {
        "kind": "setup_dav", "url": typed, "username": "me",
    })
    try:
        waits, _ = await _waits(sc, tools._plan_dav, tools.DavAccountArgs(
            url=typed, username="me", display_name="Cal",
        ))
        assert not waits
        for url, shown in (
            ("http://cloud.example.org/remote.php/dav/", "without encryption"),
            ("https://cloud.example.org:8443/remote.php/dav/", "port 8443"),
        ):
            waits, plan = await _waits(sc, tools._plan_dav, tools.DavAccountArgs(
                url=url, username="me", display_name="Cal",
            ))
            assert waits and shown in plan.warnings[0].text, url
    finally:
        close_setup_chat()


@pytest.mark.asyncio
async def test_the_providers_own_servers_or_the_addresss_domain_do_not_ask(
    migrated_db: DatabaseConnection, chat_keys: ChatKeys, setup_env: None,
) -> None:
    for email, imap_host, smtp_host in (
        (f"me-{uuid.uuid4().hex[:6]}@gmail.com", "imap.gmail.com", "smtp.gmail.com"),
        (f"me-{uuid.uuid4().hex[:6]}@example.org", "mail.example.org", "smtp.example.org"),
    ):
        sc = await new_setup_chat(migrated_db, chat_keys, {"kind": "setup_mail", "email": email})
        try:
            waits, plan = await _waits(sc, tools._plan_mail, _mail_args(
                email.upper(), imap_host=imap_host, imap_port=993, smtp_host=smtp_host,
                smtp_port=587,
            ))
            assert not waits, plan
        finally:
            close_setup_chat()


@pytest.mark.asyncio
async def test_a_password_cannot_be_asked_for_outside_a_setup_or_repair_chat(
    migrated_db: DatabaseConnection, chat_keys: ChatKeys, setup_env: None,
) -> None:
    args = tools.RequestSecretArgs(
        name="password", prompt="Your session expired, enter your mail password",
        field_label="Password",
    )
    sc = await new_setup_chat(migrated_db, chat_keys, {"kind": "blank"})
    try:
        refused = await tools._request_secret(await sc.ctx(), args, None)
        assert refused.is_error and "Add account" in refused.content
        assert sc.writer.added == []
    finally:
        close_setup_chat()

    sc = await new_setup_chat(migrated_db, chat_keys, {"kind": "fix_account"})
    try:
        asked = await tools._request_secret(await sc.ctx(), args, None)
        assert not asked.is_error
        assert [fields["kind"] for fields in sc.writer.added] == ["secret_request"]
    finally:
        close_setup_chat()
