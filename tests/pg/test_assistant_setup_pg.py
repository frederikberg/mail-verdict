"""
Setting up an account from a chat, against a real PostIMAP and real mail
and calendar servers: a sign-in that works leaves an account owned by the
chat's user and a passed card; one that is refused, or whose insert
raises, leaves no account at all and a failed card; an account under test
is in nobody's list, stream or alerts; a test that never finished is
cleaned up by the timer; and an account in error can be given a new
password and re-tested.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy import func, select, update
from testcontainers.core.container import DockerContainer

from mail_verdict.alerts.ownerless import _ownerless
from mail_verdict.api.admin import list_accounts, list_dav_accounts
from mail_verdict.assistant import secrets
from mail_verdict.assistant.setup import apply, trial
from mail_verdict.assistant.tools import setup as tools
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    AccountOwner,
    AccountPrefs,
    AssistantItem,
    AssistantTrialAccount,
    DavAccount,
    DavAccountOwner,
)
from tests.helpers.assistant_setup import SetupChat, close_setup_chat, new_setup_chat, setup_env
from tests.setup.containers import (
    DOVECOT_ALIAS,
    DOVECOT_IMAP_PORT,
    DOVECOT_PASSWORD,
    RADICALE_ALIAS,
    RADICALE_PORT,
)

__all__ = ["setup_env"]


@pytest_asyncio.fixture()
async def setup_chat(
    migrated_db: DatabaseConnection, setup_env: None, dovecot_container: DockerContainer,
) -> AsyncIterator[SetupChat]:
    yield await new_setup_chat(migrated_db)
    close_setup_chat()


def _email() -> str:
    return f"setup-{uuid.uuid4().hex[:10]}@example.com"


def _mail_args(email: str, **overrides: Any) -> tools.MailAccountArgs:
    fields: dict[str, Any] = {
        "email": email, "display_name": f"Mail {email[:12]}", "imap_host": DOVECOT_ALIAS,
        "imap_port": DOVECOT_IMAP_PORT, "smtp_host": "mailpit", "smtp_port": 1025,
    }
    return tools.MailAccountArgs(**{**fields, **overrides})


async def _store(sc: SetupChat, name: str, value: str) -> None:
    await secrets.store(sc.db, chat_id=sc.chat_id, name=name, value=SecretStr(value))


async def _accounts_named(db: DatabaseConnection, stored_name: str) -> int:
    async with db.session() as session:
        return int(await session.scalar(
            select(func.count()).select_from(Account).where(Account.name == stored_name)
        ) or 0)


def _final_card(sc: SetupChat) -> dict[str, Any]:
    """The last card's fields after every update the test made to it."""
    (card,) = sc.writer.cards()[-1:]
    fields = dict(card)
    return fields | {k: v for u in sc.writer.updated for k, v in u.items() if k != "item_id"}


@pytest.mark.asyncio
async def test_a_sign_in_that_works_leaves_an_owned_account_and_a_passed_card(
    setup_chat: SetupChat,
) -> None:
    sc = setup_chat
    await _store(sc, "password", DOVECOT_PASSWORD)
    args = _mail_args(_email())

    result = await tools._test_mail_account(await sc.ctx(), args, None)

    card = _final_card(sc)
    assert card["state"] == "passed", (result.content, card)
    rows = {row["id"]: row for row in card["rows"]}
    assert rows["incoming"]["status"] == "ok"
    assert rows["outgoing"]["status"] == "unchecked"
    account_id = uuid.UUID(card["account"]["id"])
    async with sc.db.session() as session:
        owner = await session.scalar(
            select(AccountOwner.user_id).where(AccountOwner.account_id == account_id)
        )
        trial_left = await session.get(AssistantTrialAccount, account_id)
        prefs = await session.get(AccountPrefs, account_id)
    assert owner == sc.user_id and trial_left is None and prefs is not None
    assert account_id in (await Scope.for_user(sc.db, sc.user_id)).account_ids
    assert [r.sentence for r in result.receipts] == [f"Added the mail account {args.display_name}"]
    (used,) = await secrets.list_for_chat(sc.db, sc.chat_id)
    assert (used.state, used.used_for) == ("used", args.display_name)
    assert (str(account_id), "account.changed") in [(k, e) for k, e, _ in sc.ring.events]


@pytest.mark.asyncio
async def test_a_refused_sign_in_leaves_no_account_and_says_the_server_refused(
    setup_chat: SetupChat,
) -> None:
    sc = setup_chat
    await _store(sc, "password", "not-the-password")
    args = _mail_args(_email())

    result = await tools._test_mail_account(await sc.ctx(), args, None)

    card = _final_card(sc)
    assert card["state"] == "failed"
    incoming = next(row for row in card["rows"] if row["id"] == "incoming")
    assert (incoming["status"], incoming["reason"]) == ("failed", "auth")
    assert result.receipts == [] and "Command failed" in result.content
    assert await _accounts_named(sc.db, f"{sc.user_id}/{args.display_name}") == 0
    (kept,) = await secrets.list_for_chat(sc.db, sc.chat_id)
    assert kept.state == "set", "a failed test keeps the secret for the next try"


@pytest.mark.asyncio
async def test_an_insert_that_raises_leaves_no_account_and_a_failed_card(
    setup_chat: SetupChat, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sc = setup_chat
    await _store(sc, "password", DOVECOT_PASSWORD)
    first = _mail_args(_email())
    await tools._test_mail_account(await sc.ctx(), first, None)

    # The same display name again, past the friendly check: the database
    # refuses the second name.
    async def no_clash(*_args: object) -> None:
        return None

    monkeypatch.setattr(tools, "_mail_clash", no_clash)
    await _store(sc, "password", DOVECOT_PASSWORD)
    second = _mail_args(_email(), display_name=first.display_name)
    result = await tools._test_mail_account(await sc.ctx(), second, None)

    assert result.is_error
    assert _final_card(sc)["state"] == "failed"
    assert await _accounts_named(sc.db, f"{sc.user_id}/{first.display_name}") == 1
    async with sc.db.session() as session:
        trials = await session.scalar(
            select(func.count()).select_from(AssistantTrialAccount)
            .where(AssistantTrialAccount.user_id == sc.user_id)
        )
    assert trials == 0


@pytest.mark.asyncio
async def test_an_account_under_test_is_in_no_list_stream_or_alert_and_the_timer_removes_it(
    setup_chat: SetupChat,
) -> None:
    sc = setup_chat
    await _store(sc, "password", "x")
    # An unreachable server: the test would wait, so the trial stays.
    account_id = await apply.insert_trial_mail_account(
        sc.db, owner=sc.user_id, chat_id=sc.chat_id, display_name="Under test",
        imap_host="imap.nonexistent.invalid", imap_port=993, imap_user="u", imap_secret="password",
        smtp_host=None, smtp_port=None, smtp_user=None, smtp_secret=None,
    )
    async with sc.db.session() as session:
        assert await session.get(Account, account_id) is not None

    scope = await Scope.for_user(sc.db, sc.user_id)
    assert account_id not in scope.account_ids
    assert str(account_id) not in scope.ring_keys()
    assert account_id not in {a.id for a in await list_accounts()}
    assert not any(str(account_id) in key for key in await _ownerless(sc.db))

    await trial.clean_up_once(sc.db)
    async with sc.db.session() as session:
        assert await session.get(Account, account_id) is not None, "a fresh trial is left alone"
        await session.execute(
            update(AssistantTrialAccount)
            .where(AssistantTrialAccount.account_id == account_id)
            .values(created_at=datetime.now(timezone.utc) - timedelta(hours=1))
        )
    await trial.clean_up_once(sc.db)
    async with sc.db.session() as session:
        assert await session.get(Account, account_id) is None
        assert await session.get(AssistantTrialAccount, account_id) is None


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
            )
        )
    await trial.progress_once(sc.db)
    async with sc.db.session() as session:
        payload = (await session.get(AssistantItem, item.id)).payload  # type: ignore[union-attr]
    assert payload["folders_total"] and payload["folders_synced"] == payload["folders_total"]


@pytest.mark.asyncio
async def test_an_account_in_error_is_repaired_with_a_new_password(setup_chat: SetupChat) -> None:
    sc = setup_chat
    await _store(sc, "password", DOVECOT_PASSWORD)
    await tools._test_mail_account(await sc.ctx(), _mail_args(_email()), None)
    account_id = uuid.UUID(_final_card(sc)["account"]["id"])
    ref = {"account_id": account_id}

    await _store(sc, "password", "a-wrong-one")
    sc.writer.updated.clear()
    wrong = await tools._replace_password(
        await sc.ctx(), tools.ReplacePasswordArgs(**ref), None,
    )
    assert _final_card(sc)["state"] == "failed", wrong.content
    checked = await tools._check_account(await sc.ctx(), tools.AccountRef(**ref), None)
    assert "Command failed" in checked.content

    await _store(sc, "password", DOVECOT_PASSWORD)
    sc.writer.updated.clear()
    right = await tools._replace_password(
        await sc.ctx(), tools.ReplacePasswordArgs(**ref), None,
    )
    assert _final_card(sc)["state"] == "passed", right.content


@pytest.mark.asyncio
async def test_a_foreign_account_cannot_be_looked_at_or_repaired(setup_chat: SetupChat) -> None:
    sc = setup_chat
    foreign = await new_setup_chat(sc.db)
    await _store(foreign, "password", DOVECOT_PASSWORD)
    await tools._test_mail_account(await foreign.ctx(), _mail_args(_email()), None)
    account_id = uuid.UUID(_final_card(foreign)["account"]["id"])

    await _store(sc, "password", "mine")
    looked = await tools._check_account(
        await sc.ctx(), tools.AccountRef(account_id=account_id), None,
    )
    repaired = await tools._replace_password(
        await sc.ctx(), tools.ReplacePasswordArgs(account_id=account_id), None,
    )
    assert looked.is_error and repaired.is_error
    assert "foreign" not in looked.content and str(account_id) not in looked.content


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
    assert _final_card(sc)["state"] == "failed", result.content
    async with sc.db.session() as session:
        left = await session.scalar(
            select(func.count()).select_from(DavAccount)
            .where(DavAccount.name == f"{sc.user_id}/{bad.display_name}")
        )
    assert left == 0


@pytest.mark.asyncio
async def test_removing_a_user_takes_their_unfinished_sign_in_test_with_them(
    setup_chat: SetupChat,
) -> None:
    from mail_verdict.api.admin import remove_user
    from mail_verdict.auth.principal import OWNER_USER_ID, Principal

    sc = setup_chat
    await _store(sc, "password", "x")
    account_id = await apply.insert_trial_mail_account(
        sc.db, owner=sc.user_id, chat_id=sc.chat_id, display_name="Unfinished",
        imap_host="imap.nonexistent.invalid", imap_port=993, imap_user="u", imap_secret="password",
        smtp_host=None, smtp_port=None, smtp_user=None, smtp_secret=None,
    )

    await remove_user(
        sc.user_id, principal=Principal(user_id=OWNER_USER_ID, subject="admin", is_admin=True),
    )

    async with sc.db.session() as session:
        assert await session.get(Account, account_id) is None
    assert not any(str(account_id) in key for key in await _ownerless(sc.db))
