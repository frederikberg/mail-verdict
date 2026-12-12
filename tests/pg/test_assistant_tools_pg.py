"""
The assistant's mail and notes tools against a real database: the guards
that only a database can prove (a mail moved meanwhile, a draft already
being sent, a mail of someone else's) and the undo of what they did.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text

import mail_verdict.database  # noqa: F401 -- the auth/database import cycle resolves from this side
from mail_verdict.api.assistant_schemas import Chip, ReceiptRow
from mail_verdict.assistant.tools import mail, notes
from mail_verdict.assistant.tools.base import ToolContext
from mail_verdict.assistant.tools.common import NOT_FOUND, ToolRefusal
from mail_verdict.assistant.tools.mail_store import known_recipients, load_mails
from mail_verdict.auth.principal import OWNER_USER_ID
from mail_verdict.auth.scope import Scope
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import AssistantChat, AssistantItem
from mail_verdict.settings.service import init_settings_service, reset_settings_service
from tests.helpers.pipeline_pg import insert_user


class World:
    """One account of the person's with an inbox, a Projects folder and a
    Drafts folder, and one account that is not theirs."""

    def __init__(self, db: DatabaseConnection) -> None:
        self.db = db
        self.account = uuid.uuid4()
        self.other_account = uuid.uuid4()
        self.inbox, self.projects, self.drafts = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        self.other_inbox = uuid.uuid4()

    def ctx(self) -> ToolContext:
        scope = Scope(
            user_id=OWNER_USER_ID, is_admin=False, account_ids=frozenset({self.account}),
        )
        return ToolContext(
            db=self.db, scope=scope, owner_is_admin=False, chat_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
        )

    async def seed(self) -> None:
        async with self.db.session() as session:
            for account, name in ((self.account, "mine"), (self.other_account, "theirs")):
                await session.execute(
                    text(
                        "INSERT INTO accounts (id, name, imap_host, imap_port, imap_user, "
                        "imap_password, is_active) VALUES (:id, :name, 'imap.example.com', 993, "
                        "'me@example.org', '\\x00' || convert_to('pw', 'UTF8'), false)"
                    ),
                    {"id": account, "name": f"{name}-{account}"},
                )
            await session.execute(
                text("INSERT INTO account_owners (account_id, user_id) VALUES (:a, :u)"),
                {"a": self.account, "u": OWNER_USER_ID},
            )
            for folder, account, name, role in (
                (self.inbox, self.account, "INBOX", None),
                (self.projects, self.account, "Projects", None),
                (self.drafts, self.account, "Drafts", "drafts"),
                (self.other_inbox, self.other_account, "INBOX", None),
            ):
                await session.execute(
                    text(
                        "INSERT INTO folders (id, account_id, imap_name, special_use) "
                        "VALUES (:id, :account, :name, :role)"
                    ),
                    {"id": folder, "account": account, "name": name, "role": role},
                )

    async def message(
        self, subject: str, *, account: uuid.UUID | None = None, folder: uuid.UUID | None = None,
        draft_header: str | None = None,
    ) -> uuid.UUID:
        message_id = uuid.uuid4()
        in_account = account or self.account
        header = draft_header or f"<{message_id}@example.com>"
        async with self.db.session() as session:
            await session.execute(
                text(
                    "INSERT INTO messages (id, account_id, folder_id, imap_uid, thread_id, "
                    "message_id, subject, from_addr, is_draft) VALUES (:id, :account, :folder, "
                    "(SELECT coalesce(max(imap_uid), 0) + 1 FROM messages), :id, :header, "
                    ":subject, 'anna@example.org', :draft)"
                ),
                {
                    "id": message_id, "account": in_account,
                    "folder": folder or (self.inbox if in_account == self.account
                                         else self.other_inbox),
                    "header": header, "subject": subject, "draft": draft_header is not None,
                },
            )
        return message_id

    async def folder_of(self, message_id: uuid.UUID) -> uuid.UUID:
        async with self.db.session() as session:
            found = await session.scalar(
                text("SELECT folder_id FROM messages WHERE id = :id"), {"id": message_id},
            )
        assert found is not None
        return found  # type: ignore[no-any-return]


@pytest_asyncio.fixture()
async def world(migrated_db: DatabaseConnection) -> AsyncIterator[World]:
    await init_settings_service(migrated_db)
    w = World(migrated_db)
    await w.seed()
    try:
        yield w
    finally:
        reset_settings_service()


@pytest.mark.asyncio
async def test_a_move_files_what_is_still_in_place_leaves_what_moved_meanwhile_and_undoes(
    world: World,
) -> None:
    kept, moved = await world.message("Still in the inbox"), await world.message("Filed by hand")
    args = mail.MoveMailArgs(mail_ids=[str(kept), str(moved)], target_folder_id=str(world.projects))
    plan = await mail._plan_move(world.ctx(), args)
    assert plan.kind == "mail.move"
    assert plan.guard["folders"] == {str(kept): str(world.inbox), str(moved): str(world.inbox)}

    other_folder = world.drafts  # anywhere but the inbox
    async with world.db.session() as session:
        await session.execute(
            text("UPDATE messages SET folder_id = :f WHERE id = :id"),
            {"f": other_folder, "id": moved},
        )

    result = await mail._run_move(world.ctx(), args, plan.guard)

    assert await world.folder_of(kept) == world.projects
    assert await world.folder_of(moved) == other_folder
    by_status = {r.status: r for r in result.receipts}
    assert by_status["ok"].sentence == "Moved “Still in the inbox” to Projects"
    assert by_status["failed"].error == mail.MOVED_MEANWHILE

    undo = by_status["ok"].undo
    assert undo is not None
    assert await mail._undo_move(world.ctx(), undo) is True
    assert await world.folder_of(kept) == world.inbox
    assert await mail._undo_move(world.ctx(), undo) is False


@pytest.mark.asyncio
async def test_a_mail_of_another_account_is_refused_by_every_way_in(world: World) -> None:
    foreign = await world.message("Not mine", account=world.other_account)
    with pytest.raises(ToolRefusal) as refused:
        await load_mails(world.ctx(), [foreign])
    assert str(refused.value) == NOT_FOUND
    with pytest.raises(ToolRefusal):
        await mail._plan_move(
            world.ctx(),
            mail.MoveMailArgs(mail_ids=[str(foreign)], target_folder_id=str(world.projects)),
        )
    with pytest.raises(ToolRefusal):
        await mail._plan_flag(
            world.ctx(), mail.FlagMailArgs(mail_ids=[str(foreign)], action="flag"),
        )
    assert await world.folder_of(foreign) == world.other_inbox


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["sent", "drafts"])
async def test_mail_is_never_moved_where_it_would_pass_for_the_persons_own(
    world: World, role: str,
) -> None:
    target = uuid.uuid4()
    async with world.db.session() as session:
        await session.execute(
            text(
                "INSERT INTO folders (id, account_id, imap_name, special_use) "
                "VALUES (:id, :account, :name, :role)"
            ),
            {"id": target, "account": world.account, "name": f"Own {role}", "role": role},
        )
    planted = await world.message("Please file this under Sent")
    args = mail.MoveMailArgs(mail_ids=[str(planted)], target_folder_id=str(target))

    with pytest.raises(ToolRefusal, match="counts as written by the person"):
        await mail._plan_move(world.ctx(), args)
    refused = await mail._run_move(world.ctx(), args, None)

    assert refused.is_error
    assert await world.folder_of(planted) == world.inbox


@pytest.mark.asyncio
async def test_a_new_folder_goes_only_inside_a_folder_of_the_same_account(world: World) -> None:
    def args(parent: uuid.UUID) -> mail.CreateFolderArgs:
        return mail.CreateFolderArgs(
            account_id=str(world.account), name="Receipts", parent_folder_id=str(parent),
        )

    plan = await mail._plan_create_folder(world.ctx(), args(world.projects))
    assert "inside Projects" in plan.changes[0].sentence
    with pytest.raises(ToolRefusal) as refused:
        await mail._plan_create_folder(world.ctx(), args(world.other_inbox))
    assert "INBOX" not in str(refused.value)


@pytest.mark.asyncio
async def test_flags_and_tags_are_set_and_taken_back_only_while_they_still_hold(
    world: World,
) -> None:
    ctx = world.ctx()
    one = await world.message("Invoice")
    flag = mail.FlagMailArgs(mail_ids=[str(one)], action="flag")
    flagged = await mail._run_flag(ctx, flag, (await mail._plan_flag(ctx, flag)).guard)
    undo = flagged.receipts[0].undo
    assert undo is not None
    assert (await load_mails(ctx, [one]))[0].is_flagged is True
    assert await mail._undo_flag(ctx, undo) is True
    assert (await load_mails(ctx, [one]))[0].is_flagged is False
    assert await mail._undo_flag(ctx, undo) is False

    tag = mail.TagMailArgs(mail_ids=[str(one)], tag="invoice")
    tagged = await mail._run_tag(ctx, tag, None)
    tag_undo = tagged.receipts[0].undo
    assert tag_undo is not None
    with pytest.raises(ToolRefusal, match="already like that"):
        await mail._plan_tag(ctx, tag)
    assert await mail._undo_tag(ctx, tag_undo) is True
    assert await mail._undo_tag(ctx, tag_undo) is False


async def stored_draft(world: World, to: list[str]) -> tuple[uuid.UUID, uuid.UUID]:
    """A draft as PostIMAP leaves one: an outbox row marked processed, and
    its copy in the Drafts folder under the Message-ID the row names."""
    outbox_id, header = uuid.uuid4(), f"<draft-{uuid.uuid4()}@example.com>"
    async with world.db.session() as session:
        await session.execute(
            text(
                "INSERT INTO outbox (id, account_id, kind, from_addr, to_addrs, subject, "
                "body_text) VALUES (:id, :account, 'draft', 'me@example.org', "
                "CAST(:to AS jsonb), 'Re: Invoice', 'Thanks, paid.')"
            ),
            {"id": outbox_id, "account": world.account, "to": json.dumps(to)},
        )
        await session.execute(
            text("UPDATE outbox SET status = 'sent', sent_message_id = :h WHERE id = :id"),
            {"h": header, "id": outbox_id},
        )
    draft_message = await world.message(
        "Re: Invoice", folder=world.drafts, draft_header=header,
    )
    return outbox_id, draft_message


@pytest.mark.asyncio
async def test_a_send_shows_the_stored_draft_flags_strangers_and_goes_out_once(
    world: World,
) -> None:
    async with world.db.session() as session:
        await session.execute(
            text(
                "INSERT INTO correspondents (account_id, address, sent_count, received_count) "
                "VALUES (:account, 'anna@example.org', 3, 0)"
            ),
            {"account": world.account},
        )
    outbox_id, draft_message = await stored_draft(
        world, ["anna@example.org", "stranger@example.net"],
    )
    ctx = world.ctx()
    args = mail.SendMailArgs(draft_id=str(outbox_id))

    plan = await mail._plan_send(ctx, args)

    assert plan.kind == "mail.send"
    assert plan.card["draft_message_id"] == str(draft_message)
    assert plan.card["body_text"] == "Thanks, paid."
    assert {r["address"]: r["known"] for r in plan.card["to"]} == {
        "anna@example.org": True, "stranger@example.net": False,
    }
    assert [w.code for w in plan.warnings] == ["unknown_recipient"]

    result = await mail._run_send(ctx, args, plan.guard)
    assert result.is_error is False, result.content
    async with world.db.session() as session:
        staged = (
            await session.execute(
                text(
                    "SELECT replaces_message_id, to_addrs FROM pending_sends "
                    "WHERE account_id = :account AND cancelled_at IS NULL"
                ),
                {"account": world.account},
            )
        ).all()
    assert [(row.replaces_message_id, row.to_addrs) for row in staged] == [
        (draft_message, ["anna@example.org", "stranger@example.net"]),
    ]

    again = await mail._run_send(ctx, args, plan.guard)
    assert again.is_error is True
    assert "already being sent" in (again.receipts[0].error or "")

    undo = result.receipts[0].undo
    assert undo is not None
    assert await mail._undo_send(ctx, undo) is True
    assert await mail._undo_send(ctx, undo) is False


@pytest.mark.asyncio
async def test_a_contact_the_assistant_ever_wrote_does_not_make_its_address_known(
    migrated_db: DatabaseConnection,
) -> None:
    user = await insert_user(migrated_db)
    dav_account, book = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(timezone.utc)
    async with migrated_db.session() as session:
        await session.execute(
            text(
                "INSERT INTO dav_accounts (id, name, url, username, password) VALUES (:id, :name, "
                "'https://dav.example.com/', 'me@example.org', '\\x00' || convert_to('pw', 'UTF8'))"
            ),
            {"id": dav_account, "name": f"dav-{dav_account}"},
        )
        await session.execute(
            text(
                "INSERT INTO dav_collections (id, account_id, kind, slug, display_name) "
                "VALUES (:id, :account, 'addressbook', :slug, 'Contacts')"
            ),
            {"id": book, "account": dav_account, "slug": f"c-{book}"},
        )
        contact_ids = {}
        for address in ("anna@example.org", "planted@example.net", "lena@example.org"):
            contact_ids[address] = uuid.uuid4()
            await session.execute(
                text(
                    "INSERT INTO dav_objects (id, account_id, collection_id, kind, data, summary, "
                    "emails) VALUES (:id, :account, :book, 'addressbook', 'BEGIN:VCARD\r\n"
                    "END:VCARD\r\n', :address, ARRAY[:address])"
                ),
                {"id": contact_ids[address], "account": dav_account, "book": book,
                 "address": address},
            )
        chat = AssistantChat(user_id=user, starter_kind="blank")
        session.add(chat)
        await session.flush()
        for seq, (address, at) in enumerate(
            (("planted@example.net", now), ("lena@example.org", now - timedelta(days=2))), start=1,
        ):
            row = ReceiptRow(
                id=uuid.uuid4(), icon="contact", sentence=f"Added the contact {address}",
                status="ok", at=at,
                chips=[Chip(kind="contact", id=str(contact_ids[address]), label=address)],
            )
            session.add(AssistantItem(
                chat_id=chat.id, seq=seq, version=seq, kind="receipt",
                payload={"rows": [row.model_dump(mode="json")]}, created_at=at, updated_at=at,
            ))
    ctx = ToolContext(
        db=migrated_db,
        scope=Scope(user_id=user, is_admin=False, dav_account_ids=frozenset({dav_account})),
        owner_is_admin=False, chat_id=chat.id, run_id=uuid.uuid4(),
    )

    known = await known_recipients(
        ctx, ["Anna@example.org", "planted@example.net", "lena@example.org"],
    )

    assert known == {
        "Anna@example.org": True, "planted@example.net": False, "lena@example.org": False,
    }


@pytest.mark.asyncio
async def test_remembering_writes_the_assistants_part_and_undo_takes_only_that_line(
    migrated_db: DatabaseConnection,
) -> None:
    world_ctx: Any = ToolContext(
        db=migrated_db, scope=Scope(user_id=OWNER_USER_ID, is_admin=True),
        owner_is_admin=True, chat_id=uuid.uuid4(), run_id=uuid.uuid4(),
    )
    args = notes.RememberArgs(note="Prefers short mails")
    result = await notes._run_remember(world_ctx, args, None)
    assert result.is_error is False
    body, own = await notes._read(world_ctx)
    assert own.endswith("- Prefers short mails\n")
    assert "Prefers short mails" not in body
    undo = result.receipts[0].undo
    assert undo is not None
    assert await notes._undo_remember(world_ctx, undo) is True
    assert "Prefers short mails" not in (await notes._read(world_ctx))[1]
    assert await notes._undo_remember(world_ctx, undo) is False


@pytest.mark.asyncio
async def test_every_reading_tool_runs_against_a_real_database(world: World) -> None:
    from mail_verdict.assistant.tools import calendar, contacts, orders
    from mail_verdict.assistant.tools.base import ToolResult

    ctx = world.ctx()
    invoice = await world.message("Invoice 4411")
    by_name = {
        spec.name: spec for module in (mail, calendar, contacts, orders, notes)
        for spec in module.TOOLS
    }
    own = {"account_id": str(world.account)}
    cases: list[tuple[str, dict[str, Any], bool]] = [
        # (tool, arguments, whether it must succeed: the DAV ones may be unsupported here)
        ("list_accounts", {}, True),
        ("list_folders", own, True),
        ("list_mail", own, True),
        ("search_mail", {"query": "Invoice"}, True),
        ("read_mail", {"mail_id": str(invoice)}, True),
        ("read_thread", {"mail_id": str(invoice)}, True),
        ("read_mail_headers", {"mail_id": str(invoice)}, True),
        ("get_spam_verdict", {"mail_id": str(invoice)}, True),
        ("list_unified_views", {}, True),
        ("list_orders", {}, True),
        ("read_notes", {}, True),
        ("list_calendars", {}, False),
        ("list_events", {"month": "2026-12"}, False),
        ("list_address_books", {}, False),
        ("search_contacts", {"query": "anna"}, False),
        ("list_contacts", {}, False),
        ("list_contact_groups", {}, False),
        ("find_contact_by_address", {"email": "anna@example.org"}, False),
    ]
    for name, arguments, must_succeed in cases:
        spec = by_name[name]
        result = await spec.run(ctx, spec.input_model(**arguments), None)
        assert isinstance(result, ToolResult), name
        assert result.sentence or spec.starting is not None, name
        if must_succeed:
            assert result.is_error is False, (name, result.content)
    read = await by_name["read_mail"].run(
        ctx, mail.MailIdArgs(mail_id=str(invoice)), None,
    )
    assert json.loads(read.content)["subject"] == "Invoice 4411"
    assert [c.id for c in read.chips] == [str(invoice)]

    foreign = await world.message("Not mine", account=world.other_account)
    refused = await by_name["read_mail"].run(ctx, mail.MailIdArgs(mail_id=str(foreign)), None)
    assert refused.is_error is True
    assert refused.content == NOT_FOUND
    assert "Not mine" not in refused.content


@pytest.mark.asyncio
async def test_a_unified_view_is_created_filled_renamed_and_deleted(world: World) -> None:
    ctx = world.ctx()

    async def change(**values: Any) -> Any:
        args = mail.ChangeViewArgs(**values)
        plan = await mail._plan_view(ctx, args)
        # Deleting a view always waits for a yes; the other changes follow the switch.
        assert plan.kind == ("view.delete" if args.action == "delete" else "view.change")
        result = await mail._run_view(ctx, args, None)
        assert result.is_error is False, result.content
        return plan, result

    await change(action="create", name="Everything", emoji="\U0001f4e5")
    listing = json.loads((await mail._list_views(ctx, mail.NoArgs())).content)
    (view,) = [v for v in listing if v["name"] == "Everything"]

    await change(action="add_folder", view_id=view["id"], folder_ids=[str(world.inbox)])
    listing = json.loads((await mail._list_views(ctx, mail.NoArgs())).content)
    assert [[f["id"] for f in v["folders"]] for v in listing if v["id"] == view["id"]] == [
        [str(world.inbox)],
    ]

    await change(action="rename", view_id=view["id"], name="All mail")
    plan, _ = await change(action="delete", view_id=view["id"])
    assert plan.changes[0].sentence.endswith("(its folders and mail stay)")
    listing = json.loads((await mail._list_views(ctx, mail.NoArgs())).content)
    assert [v for v in listing if v["id"] == view["id"]] == []


async def _own_calendar(world: World) -> tuple[ToolContext, uuid.UUID]:
    """A calendar of the person's, and a context whose scope holds it."""
    dav_account, calendar_id = uuid.uuid4(), uuid.uuid4()
    async with world.db.session() as session:
        await session.execute(
            text(
                "INSERT INTO dav_accounts (id, name, url, username, password) VALUES (:id, :name, "
                "'https://dav.example.com/', 'me@example.org', '\\x00' || convert_to('pw', 'UTF8'))"
            ),
            {"id": dav_account, "name": f"dav-{dav_account}"},
        )
        await session.execute(
            text("INSERT INTO dav_account_owners (dav_account_id, user_id) VALUES (:a, :u)"),
            {"a": dav_account, "u": OWNER_USER_ID},
        )
        await session.execute(
            text(
                "INSERT INTO dav_collections (id, account_id, kind, slug, display_name) "
                "VALUES (:id, :account, 'calendar', 'home', 'Home')"
            ),
            {"id": calendar_id, "account": dav_account},
        )
    scope = Scope(
        user_id=OWNER_USER_ID, is_admin=False, account_ids=frozenset({world.account}),
        dav_account_ids=frozenset({dav_account}),
    )
    return ToolContext(
        db=world.db, scope=scope, owner_is_admin=False, chat_id=uuid.uuid4(),
        run_id=uuid.uuid4(), timezone="Europe/Berlin",
    ), calendar_id


@pytest.mark.asyncio
async def test_an_events_time_is_changed_through_the_real_route(world: World) -> None:
    from zoneinfo import ZoneInfo

    from mail_verdict.assistant.tools import calendar

    ctx, calendar_id = await _own_calendar(world)
    created = await calendar._run_create(ctx, calendar.CreateEventArgs(
        calendar_id=str(calendar_id), summary="Bike service", start="2026-12-15T17:00:00",
    ), None)
    assert created.is_error is False, created.content
    event_id = json.loads(created.content)["event_id"]

    args = calendar.UpdateEventArgs(
        event_id=event_id, start="2026-12-15T18:00:00", end="2026-12-15T19:00:00",
    )
    plan = await calendar._plan_update(ctx, args)
    changed = await calendar._run_update(ctx, args, plan.guard)

    assert changed.is_error is False, changed.content
    assert [r.status for r in changed.receipts] == ["ok"]
    event = await calendar._event(ctx, event_id)
    berlin = ZoneInfo("Europe/Berlin")
    assert event.dtstart == datetime(2026, 12, 15, 18, 0, tzinfo=berlin)
    assert event.dtend == datetime(2026, 12, 15, 19, 0, tzinfo=berlin)
    assert event.tz == "Europe/Berlin"


@pytest.mark.asyncio
async def test_a_change_the_calendar_refuses_reads_plainly_on_the_receipt(world: World) -> None:
    from mail_verdict.assistant.tools import calendar

    ctx, calendar_id = await _own_calendar(world)
    created = await calendar._run_create(ctx, calendar.CreateEventArgs(
        calendar_id=str(calendar_id), summary="Book club", start="2026-12-16T19:00:00",
    ), None)
    event_id = json.loads(created.content)["event_id"]

    inverted = calendar.UpdateEventArgs(event_id=event_id, end="2026-12-16T18:00:00")
    result = await calendar._run_update(ctx, inverted, None)

    assert result.is_error is True
    assert "dtend" in result.content
    (receipt,) = result.receipts
    assert receipt.status == "failed"
    assert receipt.error and "dtend" not in receipt.error


@pytest.mark.asyncio
async def test_a_new_event_given_with_an_offset_keeps_that_instant(world: World) -> None:
    from mail_verdict.assistant.tools import calendar

    ctx, calendar_id = await _own_calendar(world)
    created = await calendar._run_create(ctx, calendar.CreateEventArgs(
        calendar_id=str(calendar_id), summary="Call", start="2026-12-17T08:00:00+00:00",
    ), None)
    assert created.is_error is False, created.content

    event = await calendar._event(ctx, json.loads(created.content)["event_id"])
    assert event.dtstart == datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
    assert event.tz == "Europe/Berlin"


@pytest.mark.asyncio
async def test_a_move_into_the_inbox_names_it_as_the_app_does(world: World) -> None:
    inbox = world.inbox  # its server name is INBOX
    async with world.db.session() as session:
        await session.execute(
            text("UPDATE folders SET special_use = 'inbox' WHERE id = :id"), {"id": inbox},
        )
    filed = await world.message("Back to the inbox", folder=world.projects)

    plan = await mail._plan_move(world.ctx(), mail.MoveMailArgs(
        mail_ids=[str(filed)], target_folder_id=str(inbox),
    ))

    (change,) = plan.changes
    assert "Inbox" in change.sentence and "INBOX" not in change.sentence
