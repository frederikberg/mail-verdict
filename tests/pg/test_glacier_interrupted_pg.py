"""
A move into the archive that stopped half way, and one that is asked for
again: whatever happened before, every mail ends up shown exactly once, in the
archive or in its folder, and a request that is already carried out is
answered as done.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from functools import partial

import pytest
from sqlalchemy import func, select, text, update

from mail_verdict.api.mails import bulk_action, message_action
from mail_verdict.api.schemas import (
    BulkActionRequest,
    MessageActionRequest,
    MessageActionResponse,
)
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    AccountPrefs,
    Attachment,
    Folder,
    GlacierMessage,
    Message,
)
from mail_verdict.glacier.operations import (
    confirm_or_withdraw_removing,
    copy_message,
    expunge_message,
    repair_thread_ids,
    reresolve_origins,
    verify_message,
)
from mail_verdict.seal.keys import sealing_for
from tests.helpers.auth import owner_scope
from tests.helpers.mail_rows import insert_row, server_removed

pytestmark = [pytest.mark.usefixtures("owner_keys"), pytest.mark.asyncio]

_act = partial(message_action, scope=owner_scope())
_act_on_many = partial(bulk_action, scope=owner_scope())


class _Mailbox:
    """An account with an archive, an inbox and one more folder."""

    def __init__(self, db: DatabaseConnection) -> None:
        self.db = db
        self.account, self.inbox, self.projects, self.archive = (uuid.uuid4() for _ in range(4))

    async def make(self) -> _Mailbox:
        """Store it."""
        async with self.db.session() as session:
            await insert_row(
                session, Account, id=self.account, name=f"acct-{self.account}",
                imap_host="imap.example.com", imap_port=993, imap_user="user@example.com",
                imap_password="pw",
            )
            for folder, name in ((self.inbox, "INBOX"), (self.projects, "Projects")):
                await insert_row(
                    session, Folder, id=folder, account_id=self.account, imap_name=name,
                    initial_sync_done=True,
                )
            await insert_row(
                session, AccountPrefs, account_id=self.account, glacier_enabled=True,
                glacier_folder_id=self.archive,
            )
        return self

    async def mail(self, *, uid: int = 1, name: str | None = None) -> uuid.UUID:
        """A mail in the inbox; the same `name` gives the same content."""
        mail_id, name = uuid.uuid4(), name or uuid.uuid4().hex
        source = f"Message-ID: <{name}@example.com>\r\nSubject: {name}\r\n\r\nBody\r\n".encode()
        async with self.db.session() as session:
            await insert_row(
                session, Message, id=mail_id, account_id=self.account, folder_id=self.inbox,
                imap_uid=uid, thread_id=mail_id, message_id=f"<{name}@example.com>",
                subject=name, from_addr="anna@example.com", raw_source=source,
                size_bytes=len(source),
                received_at=datetime(2026, 1, 2, tzinfo=timezone.utc) + timedelta(seconds=1),
            )
            await insert_row(
                session, Attachment, id=uuid.uuid4(), message_id=mail_id, filename="a.txt",
                content_type="text/plain", data=b"attached",
            )
        return mail_id

    async def stopped_after(self, step: str, mail_id: uuid.UUID) -> uuid.UUID:
        """Start a move and stop after `step`. Returns the archive's row."""
        outcome = await copy_message(self.db, mail_id)
        assert outcome.glacier_id is not None
        if step == "verified":
            assert await verify_message(self.db, outcome.glacier_id)
        return outcome.glacier_id

    async def settle(self) -> None:
        """The server carries out what was asked for, and the archive's own
        pass records it."""
        async with self.db.session() as session:
            await server_removed(session, self.account)
        await confirm_or_withdraw_removing(self.db, self.account)
        await reresolve_origins(self.db, self.account)

    async def run(self, statement: str, **params: object) -> None:
        """Change something directly."""
        async with self.db.session() as session:
            await session.execute(text(statement), params)

    async def shown(self) -> tuple[list[uuid.UUID], list[tuple[uuid.UUID, str]]]:
        """The mails a list can show: those in a folder, those in the archive."""
        async with self.db.session() as session:
            live = list(await session.scalars(select(Message.id).where(
                Message.account_id == self.account, Message.expunged_at.is_(None),
            )))
            archived = [(row.id, row.state) for row in await session.execute(
                select(GlacierMessage.id, GlacierMessage.state).where(
                    GlacierMessage.account_id == self.account,
                    GlacierMessage.visible_at.is_not(None),
                )
            )]
        return live, archived

    async def move(
        self, mail_id: uuid.UUID, *, expected_folder_id: uuid.UUID | None = None,
    ) -> MessageActionResponse:
        """Ask for a mail to be moved into the archive, as a client does."""
        return await _act(mail_id, MessageActionRequest(
            action="move", target_folder_id=self.archive, expected_folder_id=expected_folder_id,
        ))


@pytest.mark.parametrize("step", ["copied", "verified"])
async def test_a_move_repeated_after_an_interruption_archives_the_mail_as_it_is_now(
    migrated_db: DatabaseConnection, step: str,
) -> None:
    box = await _Mailbox(migrated_db).make()
    mail = await box.mail()
    row = await box.stopped_after(step, mail)
    await box.run("UPDATE messages SET is_flagged = true WHERE id = :id", id=mail)

    answer = await box.move(mail, expected_folder_id=box.inbox)

    assert (answer.success, answer.applied, answer.message_id) == (True, True, row)
    await box.settle()
    assert await box.shown() == ([], [(row, "glaciered")])
    async with migrated_db.session() as session:
        assert await session.scalar(
            select(GlacierMessage.is_flagged).where(GlacierMessage.id == row)
        )
        assert await session.scalar(
            text("SELECT count(*) FROM glacier_attachments WHERE glacier_message_id = :id"),
            {"id": row},
        ) == 1


@pytest.mark.parametrize("step", ["copied", "verified"])
async def test_a_copy_whose_original_is_gone_from_the_server_is_shown(
    migrated_db: DatabaseConnection, step: str,
) -> None:
    """Another client deleted the mail before the interrupted move went on:
    the copy is all there is of it."""
    box = await _Mailbox(migrated_db).make()
    mail = await box.mail()
    row = await box.stopped_after(step, mail)
    await box.run("UPDATE messages SET expunged_at = now() WHERE id = :id", id=mail)

    await box.settle()

    assert await box.shown() == ([], [(row, "glaciered")])
    again = await box.move(mail, expected_folder_id=box.inbox)
    assert (again.success, again.applied, again.message_id) == (True, True, row)


@pytest.mark.parametrize("step", ["copied", "verified"])
async def test_a_renumbered_original_is_found_again_and_the_move_goes_on(
    migrated_db: DatabaseConnection, step: str,
) -> None:
    box = await _Mailbox(migrated_db).make()
    mail = await box.mail(name="renumbered")
    row = await box.stopped_after(step, mail)
    await box.run("DELETE FROM messages WHERE id = :id", id=mail)
    twin = await box.mail(uid=900, name="renumbered")

    await reresolve_origins(migrated_db, box.account)
    assert await box.shown() == ([twin], [])

    assert await expunge_message(migrated_db, row) == "expunged"
    await box.settle()
    assert await box.shown() == ([], [(row, "glaciered")])


async def test_an_archived_mail_that_was_never_shown_is_shown_once_its_duplicate_is_removed(
    migrated_db: DatabaseConnection,
) -> None:
    box = await _Mailbox(migrated_db).make()
    mail = await box.mail(name="twice")
    assert (await box.move(mail)).applied
    await box.settle()
    await box.run(
        "UPDATE glacier_messages SET visible_at = NULL WHERE account_id = :id", id=box.account,
    )
    duplicate = await box.mail(uid=2, name="twice")

    assert (await box.move(duplicate)).applied

    live, archived = await box.shown()
    assert (live, len(archived)) == ([], 1)


async def test_a_mail_filed_elsewhere_after_the_interruption_stays_where_it_was_put(
    migrated_db: DatabaseConnection,
) -> None:
    box = await _Mailbox(migrated_db).make()
    mail = await box.mail()
    row = await box.stopped_after("verified", mail)
    await box.run("UPDATE messages SET folder_id = :f WHERE id = :id", f=box.projects, id=mail)

    assert await expunge_message(migrated_db, row) == "withdrawn"
    await box.settle()

    assert await box.shown() == ([mail], [])
    # Nothing of the first try is in the way of archiving it after all.
    assert (await box.move(mail)).applied
    await box.settle()
    live, archived = await box.shown()
    assert (live, len(archived)) == ([], 1)


async def test_asking_again_for_a_finished_move_is_answered_as_done(
    migrated_db: DatabaseConnection,
) -> None:
    """Under the id the mail had before, under its own one, and for the
    duplicate that was removed because the archive holds the same mail."""
    box = await _Mailbox(migrated_db).make()
    mail = await box.mail(name="asked twice")
    row = (await box.move(mail, expected_folder_id=box.inbox)).message_id
    duplicate = await box.mail(uid=2, name="asked twice")
    assert (await box.move(duplicate, expected_folder_id=box.inbox)).applied

    for mail_id in (mail, row, duplicate):
        again = await box.move(mail_id, expected_folder_id=box.inbox)
        assert (again.success, again.applied) == (True, True), again.message
        assert (again.message_id, again.folder_id) == (row, box.archive)

    many = await _act_on_many(box.account, BulkActionRequest(
        action="move", target_folder_id=box.archive, ids=[mail, duplicate],
        expected_folder_ids={mail: box.inbox, duplicate: box.inbox},
    ))
    assert (many.success, many.affected_count, many.skipped_ids) == (True, 2, []), many.errors
    assert len((await box.shown())[1]) == 1


async def test_a_mail_on_its_way_out_of_the_archive_is_not_called_archived(
    migrated_db: DatabaseConnection,
) -> None:
    box = await _Mailbox(migrated_db).make()
    row = (await box.move(await box.mail())).message_id
    await box.run("UPDATE glacier_messages SET state = 'restoring' WHERE id = :id", id=row)

    assert (await box.move(row)).success is False


async def test_every_archived_conversation_is_looked_at_in_turn(
    migrated_db: DatabaseConnection,
) -> None:
    """Conversations that lie wholly in the archive never change, so they
    would take the same places in every look."""
    box = await _Mailbox(migrated_db).make()
    rows = sorted([(await box.move(await box.mail(uid=n))).message_id for n in range(1, 6)])
    answered = await box.mail(uid=9, name="parent")
    async with migrated_db.session() as session:
        thread = await session.scalar(select(Message.thread_id).where(Message.id == answered))
        # The last one in line belongs to a mail that is in a folder.
        with sealing_for(box.account):
            await session.execute(
                update(GlacierMessage).where(GlacierMessage.id == rows[-1])
                .values(in_reply_to="<parent@example.com>")
                .execution_options(synchronize_session=False)
            )

    cursors: dict[uuid.UUID, uuid.UUID] = {}
    repaired = [
        await repair_thread_ids(migrated_db, box.account, cursors, batch_size=2) for _ in range(3)
    ]

    assert repaired == [0, 0, 1]
    async with migrated_db.session() as session:
        assert await session.scalar(
            select(func.count()).where(
                GlacierMessage.id == rows[-1], GlacierMessage.thread_id == thread,
            )
        ) == 1
    assert cursors == {}, "the next look starts over"
