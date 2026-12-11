"""The mail tools say what they would do and what they did from the mails
themselves, name the strictest kind that applies, leave a mail that moved
meanwhile alone, and refuse a mail that is not the caller's."""

from __future__ import annotations

import uuid
from collections import namedtuple
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

import mail_verdict.database  # noqa: F401 -- the auth/database import cycle resolves from this side
from mail_verdict.assistant.tools import mail
from mail_verdict.assistant.tools.common import NOT_FOUND, ToolRefusal
from mail_verdict.assistant.tools.mail_store import MailRef, StoredDraft, load_mails
from tests.helpers.assistant_tools import FakeDatabase, context

ACCOUNT = uuid.uuid4()
INBOX = uuid.uuid4()
ARCHIVE = uuid.uuid4()


def mail_ref(subject: str, folder: uuid.UUID = INBOX, **kwargs: Any) -> MailRef:
    values: dict[str, Any] = {
        "id": uuid.uuid4(), "account_id": ACCOUNT, "folder_id": folder, "subject": subject,
        "from_addr": "anna@example.org", "received_at": datetime(2026, 3, 1, tzinfo=timezone.utc),
        "is_seen": False, "is_flagged": False, "is_glacier": False,
    }
    return MailRef(**{**values, **kwargs})


@pytest.fixture()
def tools(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Loaders replaced by what the test says exists; `acted` records every
    message action the tools applied."""
    state: dict[str, Any] = {"mails": [], "acted": [], "outcome": {}}

    async def load(ctx: Any, ids: list[uuid.UUID]) -> list[MailRef]:
        return [m for m in state["mails"] if m.id in ids]

    async def act(ctx: Any, mail_id: uuid.UUID, **request: Any) -> Any:
        state["acted"].append((mail_id, request))
        return state["outcome"].get(
            mail_id, SimpleNamespace(success=True, applied=True, message_id=mail_id, message=None),
        )

    async def folder(ctx: Any, account: uuid.UUID, folder_id: uuid.UUID) -> tuple[str, bool]:
        return ("Archive", False) if folder_id == ARCHIVE else ("Glacier", True)

    async def labels(ctx: Any, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
        return {ACCOUNT: "Work"}

    monkeypatch.setattr(mail, "load_mails", load)
    monkeypatch.setattr(mail, "_act", act)
    monkeypatch.setattr(mail, "target_folder", folder)
    monkeypatch.setattr(mail, "account_labels", labels)
    return state


def ids(*mails: MailRef) -> list[str]:
    return [str(m.id) for m in mails]


@pytest.mark.asyncio
async def test_move_plan_names_the_move_and_remembers_where_each_mail_was(
    tools: dict[str, Any],
) -> None:
    a, b = mail_ref("Invoice 4411"), mail_ref("Invoice 4412")
    tools["mails"] = [a, b]
    args = mail.MoveMailArgs(mail_ids=ids(a, b), target_folder_id=str(ARCHIVE))
    plan = await mail._plan_move(context({ACCOUNT}), args)
    assert plan.kind == "mail.move"
    assert plan.changes[0].sentence == "Move 2 mails to Archive"
    assert plan.changes[0].total_count == 2
    assert plan.guard["folders"] == {str(a.id): str(INBOX), str(b.id): str(INBOX)}


@pytest.mark.asyncio
async def test_move_plan_names_the_account_only_for_a_person_with_several(
    tools: dict[str, Any],
) -> None:
    a = mail_ref("Invoice 4411")
    tools["mails"] = [a]
    args = mail.MoveMailArgs(mail_ids=ids(a), target_folder_id=str(ARCHIVE))
    one = await mail._plan_move(context({ACCOUNT}), args)
    two = await mail._plan_move(context({ACCOUNT, uuid.uuid4()}), args)
    assert one.changes[0].sentence == "Move “Invoice 4411” to Archive"
    assert two.changes[0].sentence.endswith("to Archive in Work")


@pytest.mark.asyncio
async def test_move_into_the_glacier_warns_and_cannot_be_undone(tools: dict[str, Any]) -> None:
    a = mail_ref("Old")
    tools["mails"] = [a]
    glacier = uuid.uuid4()
    args = mail.MoveMailArgs(mail_ids=ids(a), target_folder_id=str(glacier))
    plan = await mail._plan_move(context({ACCOUNT}), args)
    assert [w.code for w in plan.warnings] == ["other"]
    result = await mail._run_move(context({ACCOUNT}), args, plan.guard)
    assert result.receipts[0].status == "ok"
    assert result.receipts[0].undo is None


@pytest.mark.asyncio
async def test_move_plan_refuses_mails_of_two_accounts_and_mails_already_there(
    tools: dict[str, Any],
) -> None:
    a, b = mail_ref("A"), mail_ref("B", account_id=uuid.uuid4())
    tools["mails"] = [a, b]
    with pytest.raises(ToolRefusal, match="different accounts"):
        await mail._plan_move(
            context({ACCOUNT}),
            mail.MoveMailArgs(mail_ids=ids(a, b), target_folder_id=str(ARCHIVE)),
        )
    there = mail_ref("C", folder=ARCHIVE)
    tools["mails"] = [there]
    with pytest.raises(ToolRefusal, match="Already in Archive"):
        await mail._plan_move(
            context({ACCOUNT}),
            mail.MoveMailArgs(mail_ids=ids(there), target_folder_id=str(ARCHIVE)),
        )


@pytest.mark.asyncio
async def test_a_mail_moved_meanwhile_is_left_alone_and_the_receipt_says_so(
    tools: dict[str, Any],
) -> None:
    moved, kept = mail_ref("Moved by someone"), mail_ref("Still there")
    tools["mails"] = [moved, kept]
    args = mail.MoveMailArgs(mail_ids=ids(moved, kept), target_folder_id=str(ARCHIVE))
    plan = await mail._plan_move(context({ACCOUNT}), args)
    tools["outcome"][moved.id] = SimpleNamespace(
        success=True, applied=False, message_id=moved.id, message="Not applied",
    )

    result = await mail._run_move(context({ACCOUNT}), args, plan.guard)

    # Each mail is moved only if it is still in the folder the plan saw it in.
    assert {r["expected_folder_id"] for _, r in tools["acted"]} == {INBOX}
    by_status = {r.status: r for r in result.receipts}
    assert by_status["failed"].sentence.startswith("Did not move “Moved by someone”")
    assert by_status["failed"].error == mail.MOVED_MEANWHILE
    assert by_status["failed"].undo is None
    assert by_status["ok"].sentence == "Moved “Still there” to Archive"
    assert by_status["ok"].undo == {
        "mail_id": str(kept.id), "from": str(INBOX), "to": str(ARCHIVE),
    }
    assert result.is_error is False


@pytest.mark.asyncio
async def test_undoing_a_move_only_moves_the_mail_back_from_where_it_was_put(
    tools: dict[str, Any],
) -> None:
    a = mail_ref("Invoice", folder=ARCHIVE)
    tools["mails"] = [a]
    data = {"mail_id": str(a.id), "from": str(INBOX), "to": str(ARCHIVE)}
    assert await mail._undo_move(context({ACCOUNT}), data) is True
    (_, request), = tools["acted"]
    assert request["target_folder_id"] == INBOX
    assert request["expected_folder_id"] == ARCHIVE

    tools["outcome"][a.id] = SimpleNamespace(success=True, applied=False, message_id=a.id)
    assert await mail._undo_move(context({ACCOUNT}), data) is False

    # Filed somewhere else since: the mail is not where the move put it.
    tools["acted"].clear()
    tools["mails"] = [mail_ref("Invoice", id=a.id, folder=uuid.uuid4())]
    assert await mail._undo_move(context({ACCOUNT}), data) is False
    assert tools["acted"] == []


@pytest.mark.asyncio
async def test_flag_plan_skips_mails_already_so_and_undo_checks_the_state_first(
    tools: dict[str, Any],
) -> None:
    unread, read = mail_ref("New"), mail_ref("Old", is_seen=True)
    tools["mails"] = [unread, read]
    args = mail.FlagMailArgs(mail_ids=ids(unread, read), action="mark_read")
    plan = await mail._plan_flag(context({ACCOUNT}), args)
    assert plan.kind == "mail.flag"
    assert plan.changes[0].sentence == "Mark “New” as read"

    result = await mail._run_flag(context({ACCOUNT}), args, plan.guard)
    undo = result.receipts[0].undo
    assert undo is not None and undo["action"] == "mark_unread"

    # Someone marked it unread again since: nothing to take back.
    assert await mail._undo_flag(context({ACCOUNT}), undo) is False
    tools["mails"] = [mail_ref("New", id=unread.id, is_seen=True)]
    assert await mail._undo_flag(context({ACCOUNT}), undo) is True


@pytest.mark.asyncio
async def test_a_spam_ruling_says_where_the_mail_goes(tools: dict[str, Any]) -> None:
    a = mail_ref("Win a prize")
    tools["mails"] = [a]
    plan = await mail._plan_spam(
        context({ACCOUNT}), mail.SpamRulingArgs(mail_ids=ids(a), is_spam=True),
    )
    assert plan.kind == "mail.spam_ruling"
    assert plan.changes[0].sentence == "Rule “Win a prize” as spam and move it to Junk"


@pytest.mark.asyncio
async def test_a_mail_of_someone_else_reads_as_a_mail_that_does_not_exist() -> None:
    row = namedtuple(
        "Row", "id account_id folder_id subject from_addr received_at is_seen is_flagged",
    )
    foreign = row(
        uuid.uuid4(), uuid.uuid4(), INBOX, "Not yours", "x@example.org", None, False, False,
    )
    ctx = context({ACCOUNT}, db=FakeDatabase(foreign))
    with pytest.raises(ToolRefusal) as refused:
        await load_mails(ctx, [foreign.id])
    assert str(refused.value) == NOT_FOUND
    assert "Not yours" not in str(refused.value)

    own = foreign._replace(account_id=ACCOUNT)
    found = await load_mails(context({ACCOUNT}, db=FakeDatabase(own)), [own.id])
    assert [m.subject for m in found] == ["Not yours"]


def stored_draft(**kwargs: Any) -> StoredDraft:
    values: dict[str, Any] = {
        "outbox_id": uuid.uuid4(), "account_id": ACCOUNT, "status": "sent", "error": None,
        "from_addr": "me@example.org", "to": ["anna@example.org", "stranger@example.net"],
        "cc": [], "bcc": [], "subject": "Re: Invoice", "body_text": "Thanks, paid.",
        "body_html": None, "in_reply_to": None, "references": [],
        "attachments": [("scan.pdf", "application/pdf", b"%PDF", None)],
        "message_id": uuid.uuid4(),
    }
    return StoredDraft(**{**values, **kwargs})


@pytest.fixture()
def sending(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    me = SimpleNamespace(
        id=uuid.uuid4(), account_id=ACCOUNT, email="me@example.org", display_name="Me",
    )
    state: dict[str, Any] = {
        "draft": stored_draft(), "known": {"anna@example.org": True}, "identities": [me],
    }

    async def load(ctx: Any, draft_id: uuid.UUID) -> StoredDraft:
        return state["draft"]  # type: ignore[no-any-return]

    async def known(ctx: Any, addresses: list[str]) -> dict[str, bool]:
        return {a: state["known"].get(a, False) for a in addresses}

    async def identities(ctx: Any, account: uuid.UUID) -> list[Any]:
        return state["identities"]  # type: ignore[no-any-return]

    async def labels(ctx: Any, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
        return {ACCOUNT: "Work"}

    monkeypatch.setattr(mail, "load_draft", load)
    monkeypatch.setattr(mail, "known_recipients", known)
    monkeypatch.setattr(mail, "own_identities", identities)
    monkeypatch.setattr(mail, "account_labels", labels)
    return state


@pytest.mark.asyncio
async def test_send_preview_comes_from_the_stored_draft_and_flags_a_stranger(
    sending: dict[str, Any],
) -> None:
    draft: StoredDraft = sending["draft"]
    plan = await mail._plan_send(
        context({ACCOUNT}), mail.SendMailArgs(draft_id=str(draft.outbox_id)),
    )

    assert plan.kind == "mail.send"
    assert plan.changes[0].sentence == (
        "Send “Re: Invoice” to anna@example.org, stranger@example.net"
    )
    assert plan.card["subject"] == "Re: Invoice"
    assert plan.card["body_text"] == "Thanks, paid."
    assert plan.card["draft_message_id"] == str(draft.message_id)
    assert plan.card["attachments"][0]["filename"] == "scan.pdf"
    assert plan.card["from_identity"]["address"] == "me@example.org"
    assert {r["address"]: r["known"] for r in plan.card["to"]} == {
        "anna@example.org": True, "stranger@example.net": False,
    }
    assert [(w.code, "stranger@example.net" in w.text) for w in plan.warnings] == [
        ("unknown_recipient", True),
    ]


@pytest.mark.asyncio
async def test_an_account_without_an_identity_row_sends_as_a_null_identity(
    sending: dict[str, Any],
) -> None:
    sending["identities"] = []
    plan = await mail._plan_send(
        context({ACCOUNT}), mail.SendMailArgs(draft_id=str(sending["draft"].outbox_id)),
    )

    assert plan.card["from_identity"]["identity_id"] is None
    assert plan.card["from_identity"]["address"] == "me@example.org"
    assert plan.card["from_options"] == []


@pytest.mark.asyncio
async def test_a_draft_that_is_not_back_yet_or_has_nobody_to_send_to_is_not_offered(
    sending: dict[str, Any],
) -> None:
    ctx = context({ACCOUNT})
    sending["draft"] = stored_draft(message_id=None)
    with pytest.raises(ToolRefusal, match="still being saved"):
        await mail._plan_send(ctx, mail.SendMailArgs(draft_id=str(uuid.uuid4())))
    sending["draft"] = stored_draft(to=[], cc=[], bcc=[])
    with pytest.raises(ToolRefusal, match="no recipients"):
        await mail._plan_send(ctx, mail.SendMailArgs(draft_id=str(uuid.uuid4())))


@pytest.mark.asyncio
async def test_a_send_does_nothing_when_the_draft_is_not_the_one_that_was_shown(
    sending: dict[str, Any],
) -> None:
    result = await mail._run_send(
        context({ACCOUNT}), mail.SendMailArgs(draft_id=str(uuid.uuid4())),
        {"draft_message_id": str(uuid.uuid4())},
    )
    assert result.is_error is True
    assert result.receipts[0].status == "failed"
    assert "nothing was sent" in result.receipts[0].error  # type: ignore[operator]


@pytest.mark.asyncio
async def test_a_draft_plan_names_who_it_goes_to_and_the_mail_it_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = mail_ref("Invoice")
    composition = mail.Composition(
        account_id=ACCOUNT, from_addr=None, to=["Anna <anna@example.org>"], cc=[], bcc=[],
        subject="Re: Invoice", body_text="Paid.", body_html=None, in_reply_to=None,
        references=None, attachments=[], source=source, replaces_message_id=None,
    )

    async def compose(ctx: Any, args: Any) -> mail.Composition:
        return composition

    async def labels(ctx: Any, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
        return {ACCOUNT: "Work"}

    monkeypatch.setattr(mail, "compose", compose)
    monkeypatch.setattr(mail, "account_labels", labels)
    plan = await mail._plan_draft(
        context({ACCOUNT}),
        mail.DraftMailArgs(mode="reply", mail_id=str(source.id), body="Paid."),
    )
    assert plan.kind == "mail.draft"
    assert plan.changes[0].sentence == "Save a draft reply to Anna: “Re: Invoice”"
    assert plan.changes[0].chips[0].id == str(source.id)


@pytest.mark.asyncio
async def test_a_search_by_meaning_is_marked_as_leaving_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def nothing(*args: Any, **kwargs: Any) -> tuple[str, list[Any]]:
        return "model", []

    monkeypatch.setattr("mail_verdict.embeddings.service.search_by_meaning", nothing)
    result = await mail._search_meaning(
        context({ACCOUNT}), mail.SearchMeaningArgs(query="the invoice for the boiler"),
    )

    assert result.external
