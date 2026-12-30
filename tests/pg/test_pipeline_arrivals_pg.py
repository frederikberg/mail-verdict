"""
Which mail the pipeline runs on, from the journal to the verdict: everything
that arrived, however long its person was locked, once; and never mail that was
there before, whatever makes it appear again.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text

from mail_verdict.background.journal import JournalReader
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import (
    Account,
    AccountPrefs,
    Folder,
    FolderPrefs,
    GlacierMessage,
    Message,
    PipelineRun,
)
from mail_verdict.database.repository import AccountPrefsRepository, VerdictRepository
from mail_verdict.pipeline.background import register
from mail_verdict.pipeline.contracts import StageTransient
from mail_verdict.pipeline.enqueue import reconcile_once
from mail_verdict.pipeline.revisions import PipelineRevisionRepository
from mail_verdict.pipeline.runner import PipelineRunner
from mail_verdict.pipeline.stages.classify import ClassifyStage
from mail_verdict.queue.worker_loop import run_claimed
from mail_verdict.settings.credentials import ProviderCredentialRepository
from mail_verdict.settings.service import SettingsService
from mail_verdict.spam.feedback import SpamFeedbackHandler
from tests.helpers.auth import user_scope
from tests.helpers.mail_rows import insert_row
from tests.helpers.pipeline_pg import act_for, insert_user
from tests.helpers.sealed_pg import TEST_KEYS

pytestmark = pytest.mark.asyncio

_LONG_AGO = timedelta(days=60)
_SPAM = "Cheap viagra offer"


class _Box:
    """One person with one mailbox, watched for a year, and the server's own
    reader, embedding (finished by hand) and runner."""

    def __init__(
        self, db: DatabaseConnection, person: uuid.UUID, settings: SettingsService,
    ) -> None:
        self.db, self.person, self.settings = db, person, settings
        self.account = uuid.uuid4()
        self.folders: dict[str, uuid.UUID] = {}
        options: dict[str, Any] = {}
        register(SimpleNamespace(  # type: ignore[arg-type]
            process="writer", services=SimpleNamespace(db=db, settings=settings),
            journal=lambda name, handle, **given: options.update(given, name=name, handle=handle),
            person_timer=lambda *_args, **_given: None,
        ))
        self.reader = JournalReader(db, **options)
        self.runner = PipelineRunner(
            db, settings, ProviderCredentialRepository(db, ""), AccountPrefsRepository(db), None,
        )

    async def folder(self, name: str, role: str | None = None, *, watched: bool = True) -> None:
        """A folder; `watched`: its first sync ended a year ago."""
        self.folders[name] = uuid.uuid4()
        async with self.db.session() as session:
            await insert_row(
                session, Folder, id=self.folders[name], account_id=self.account, imap_name=name,
                special_use=role, initial_sync_done=watched,
                last_synced_at=datetime.now(timezone.utc),
            )
            if watched:
                await session.execute(
                    text(
                        "INSERT INTO pipeline_folder_state "
                        "(folder_id, account_id, user_id, backfill_completed_at) "
                        "VALUES (:f, :a, :u, now() - interval '1 year')"
                    ),
                    {"f": self.folders[name], "a": self.account, "u": self.person},
                )

    async def mail(
        self, subject: str = _SPAM, *, folder: str = "INBOX", ago: timedelta = timedelta(0),
        header: str | None = None, mirrored: timedelta = timedelta(0), silent: bool = False,
        replay: bool = False, written: timedelta | None = None,
    ) -> uuid.UUID:
        """
        PostIMAP mirrors a mail.

        Args:
            ago: When it arrived at the mail server
            header: Its Message-ID, to make it a copy of another
            mirrored: When its row was written
            silent: A first sync: no line in the journal
            replay: Mirrored again after the server renumbered the folder
            written: How long ago its sender dates it, if not when it arrived
        """
        row_id = uuid.uuid4()
        now = datetime.now(timezone.utc)
        async with self.db.session() as session:
            await session.execute(text("SET LOCAL postimap.writer = 'sync'"))
            if replay:
                await session.execute(text("SET LOCAL postimap.replay = 'on'"))
            await insert_row(
                session, Message, id=row_id, account_id=self.account,
                folder_id=self.folders[folder], thread_id=uuid.uuid4(), subject=subject,
                from_addr="ada@example.org", body_text="Buy now.",
                message_id=header or f"<{row_id}@example.org>",
                received_at=now - (ago if written is None else written), arrived_at=now - ago,
                created_at=now - mirrored,
            )
            if silent:
                await session.execute(
                    text("DELETE FROM journal WHERE row_id = :id"), {"id": str(row_id)},
                )
        return row_id

    async def read(self) -> None:
        """Read the journal to its end."""
        while await self.reader.read_once():
            pass

    async def work(self) -> int:
        """Finish every embedding, reconcile, and work the runs. Returns how
        many runs were worked."""
        async with self.db.session() as session:
            await session.execute(
                text(
                    "UPDATE message_embeddings SET status = 'done', embedding = '\\x00' "
                    "WHERE account_id = :a"
                ),
                {"a": self.account},
            )
        if TEST_KEYS.vault_of(self.person) is not None:
            await reconcile_once(
                self.db, self.settings, user_scope(self.person, [self.account]),
            )
        queue, worked = self.runner._work_queue, 0
        while claimed := await queue.claim_batch(worker_id="t", batch_size=1, lease_seconds=60):
            await run_claimed(
                queue, claimed[0], worker_id="t", lease_seconds=60,
                handle_item=self.runner._handle_item,
            )
            worked += claimed[0]["account_id"] == self.account
        return worked

    async def runs(self) -> dict[uuid.UUID, str]:
        """Message row to the status of its run."""
        async with self.db.session() as session:
            rows = await session.execute(
                text("SELECT message_id, status FROM pipeline_runs WHERE account_id = :a"),
                {"a": self.account},
            )
            return {row.message_id: row.status for row in rows}

    async def folder_of(self, mail: uuid.UUID) -> str:
        """The name of the folder a mail is in."""
        async with self.db.session() as session:
            found = await session.scalar(
                text("SELECT folder_id FROM messages WHERE id = :id"), {"id": mail},
            )
        return next(name for name, folder_id in self.folders.items() if folder_id == found)

    async def run_sql(self, sql: str, **params: Any) -> None:
        """One statement, as somebody else's change."""
        async with self.db.session() as session:
            await session.execute(text(sql), params)


@pytest_asyncio.fixture()
async def box(migrated_db: DatabaseConnection) -> AsyncIterator[_Box]:
    person = await insert_user(migrated_db)
    act_for(person)
    settings = SettingsService(migrated_db)
    await settings.load()
    await settings.update("ai", {"provider": "fake"})
    await settings.load_user(person)
    made = _Box(migrated_db, person, settings)
    async with migrated_db.session() as session:
        await insert_row(
            session, Account, id=made.account, name="Mail", imap_host="imap.example.com",
            imap_user="ada", imap_password="pw", key_holder_id=person,
        )
    await made.folder("INBOX", "inbox")
    await made.folder("Junk", "junk")
    async with migrated_db.session() as session:
        await insert_row(
            session, AccountPrefs, account_id=made.account, user_id=person, spam_enabled=True,
        )
    yield made
    TEST_KEYS.unlock(person)
    for table in ("pipeline_runs", "message_embeddings"):
        await made.run_sql(f"DELETE FROM {table} WHERE account_id = :a", a=made.account)


async def test_mail_of_a_long_lock_is_judged_once_when_the_keys_are_back(box: _Box) -> None:
    TEST_KEYS.lock(box.person)
    old = await box.mail(ago=_LONG_AGO)
    wanted = await box.mail("Dinner on Friday?", ago=_LONG_AGO)
    recent = await box.mail(ago=timedelta(minutes=5))
    await box.read()
    assert await box.work() == 0
    assert await box.runs() == {}

    TEST_KEYS.unlock(box.person)
    act_for(box.person)
    await box.read()
    assert set((await box.runs()).values()) == {"waiting"}
    assert await box.work() == 3

    assert await box.runs() == {old: "done", wanted: "done", recent: "done"}
    assert [await box.folder_of(m) for m in (old, wanted, recent)] == ["Junk", "INBOX", "Junk"]

    # The same lines once more, as after a crash.
    await box.run_sql(
        "UPDATE journal_cursors SET xid = 0, seq = 0, tag = NULL WHERE account_id = :a",
        a=box.account,
    )
    await box.read()
    assert await box.work() == 0
    async with box.db.session() as session:
        verdicts = await session.scalar(
            text("SELECT count(*) FROM verdicts WHERE account_id = :a"), {"a": box.account},
        )
    assert verdicts == 3


async def test_a_lock_after_the_run_was_made_costs_nothing(box: _Box) -> None:
    mail = await box.mail()
    await box.read()
    TEST_KEYS.lock(box.person)
    assert await box.work() == 0
    TEST_KEYS.unlock(box.person)
    act_for(box.person)
    assert await box.work() == 1
    assert await box.folder_of(mail) == "Junk"
    async with box.db.session() as session:
        attempts = await session.scalar(
            text("SELECT attempts FROM pipeline_runs WHERE message_id = :m"), {"m": mail},
        )
    assert attempts == 1


async def test_a_first_sync_sets_nothing_off(box: _Box) -> None:
    """An account added again, a new folder: the mirror fills, no line comes."""
    await box.mail(silent=True)
    await box.read()
    assert await box.work() == 0
    assert await box.runs() == {}


async def test_a_folder_switched_on_later_sets_no_old_mail_off(box: _Box) -> None:
    await box.folder("Lists")
    async with box.db.session() as session:
        await insert_row(
            session, FolderPrefs, folder_id=box.folders["Lists"], account_id=box.account,
            user_id=box.person, pipeline_enabled=False,
        )
    await box.mail(folder="Lists")
    await box.read()
    await box.run_sql(
        "UPDATE folder_prefs SET pipeline_enabled = true WHERE folder_id = :f",
        f=box.folders["Lists"],
    )
    assert await box.work() == 0

    new = await box.mail(folder="Lists")
    await box.read()
    assert await box.work() == 1
    assert set(await box.runs()) == {new}


async def test_a_renumbered_folder_sets_nothing_off_and_keeps_what_was_ruled(box: _Box) -> None:
    """The server gives every message a new row. Mail with a run keeps it, mail
    without one gets none, and a person's ruling still counts."""
    judged = await box.mail(header="<judged@example.org>")
    await box.read()
    await box.work()
    never_run = await box.mail(header="<never@example.org>", silent=True)
    verdicts = VerdictRepository(box.db)
    handler = SpamFeedbackHandler(box.db, verdicts)
    await handler.apply_human_ruling(judged, box.account, is_spam=False)
    assert await box.folder_of(judged) == "INBOX"

    await box.run_sql("DELETE FROM messages WHERE id = ANY(:ids)", ids=[judged, never_run])
    again = await box.mail(header="<judged@example.org>", replay=True)
    await box.mail(header="<never@example.org>", replay=True)
    await box.read()

    assert await box.work() == 0
    assert await box.runs() == {again: "done"}
    assert await box.folder_of(again) == "INBOX"
    current = await verdicts.get_latest_for_mail(again)
    assert current is not None and current.is_spam is False


@pytest.mark.parametrize("age", [timedelta(days=30), timedelta(minutes=10)])
async def test_old_mail_another_client_moves_is_not_new(box: _Box, age: timedelta) -> None:
    """It appears in the inbox as a new row; the row it had is gone or not."""
    await box.folder("Archive", "archive")
    known = "<filed@example.org>"
    old = await box.mail(
        folder="Archive", header=known, ago=age, mirrored=timedelta(days=20), silent=True,
    )
    await box.run_sql("UPDATE messages SET expunged_at = now() WHERE id = :m", m=old)
    await box.mail(header=known, ago=age)
    await box.read()
    assert await box.work() == 0
    assert await box.runs() == {}


async def test_mail_taken_out_of_junk_in_another_client_is_not_judged(box: _Box) -> None:
    """The provider's filter put it there a minute ago, and the person did not
    agree: a verdict now could only put it back."""
    known = "<rescued@example.org>"
    await box.mail(folder="Junk", header=known, mirrored=timedelta(minutes=1))
    await box.read()
    rescued = await box.mail(header=known)
    await box.read()
    assert await box.work() == 0
    assert await box.folder_of(rescued) == "INBOX"


async def test_mail_restored_from_the_archive_is_not_new(box: _Box) -> None:
    known = "<archived@example.org>"
    async with box.db.session() as session:
        await insert_row(
            session, GlacierMessage, id=uuid.uuid4(), account_id=box.account, user_id=box.person,
            folder_id=box.folders["INBOX"], thread_id=uuid.uuid4(), message_id=known,
            subject=_SPAM, from_addr="ada@example.org", body_text="Buy now.",
            received_at=datetime.now(timezone.utc),
        )
    await box.mail(header=known)
    await box.read()
    assert await box.work() == 0


async def test_mail_from_before_the_mailbox_was_watched_is_not_new(box: _Box) -> None:
    """Imported from another account by another client."""
    await box.mail(ago=timedelta(days=700))
    await box.read()
    assert await box.work() == 0


async def test_new_mail_with_an_old_date_is_judged(box: _Box) -> None:
    """Spam often carries a date from years ago."""
    await box.mail(written=timedelta(days=800))
    await box.read()
    assert await box.work() == 1


async def test_a_copy_under_a_second_folder_is_the_same_arrival(box: _Box) -> None:
    """Gmail files a mail under All Mail as well; after a pause the two rows come
    minutes apart. It is judged, once, in the inbox."""
    await box.folder("All Mail", "all")
    both = "<both@example.org>"
    await box.mail(folder="All Mail", header=both, ago=_LONG_AGO, mirrored=timedelta(minutes=20))
    inbox = await box.mail(header=both, ago=_LONG_AGO)
    await box.read()
    assert await box.work() == 1
    assert await box.runs() == {inbox: "done"}
    assert await box.folder_of(inbox) == "Junk"


async def test_a_mail_moved_before_its_run_is_judged_where_it_is(box: _Box) -> None:
    """A filter of another client moves mail the moment it arrives."""
    await box.folder("Lists")
    moved = "<moved@example.org>"
    first = await box.mail("News of the week", header=moved)
    await box.read()
    await box.run_sql("UPDATE messages SET expunged_at = now() WHERE id = :m", m=first)
    second = await box.mail("News of the week", header=moved, folder="Lists")
    await box.read()
    assert await box.work() == 1
    assert await box.runs() == {second: "done"}


async def test_mail_of_a_gap_in_the_journal_is_judged(box: _Box) -> None:
    """Lines are removed by age. What arrived since the reader last looked is
    found in the tables, and a folder whose first sync ended in the gap is
    watched from then on."""
    before = await box.mail("before")
    await box.read()
    await box.run_sql(
        "UPDATE journal_cursors SET updated_at = now() - interval '3 hours' WHERE account_id = :a",
        a=box.account,
    )
    await box.folder("New", watched=False)
    await box.run_sql(
        "UPDATE folders SET initial_sync_done = true WHERE id = :f", f=box.folders["New"],
    )
    missed = await box.mail("in the gap", ago=timedelta(hours=1), folder="New")
    old = await box.mail("long before", ago=timedelta(days=30), silent=True)
    await box.run_sql("SELECT journal_purge(clock_timestamp())")
    await box.read()
    await box.work()
    assert set(await box.runs()) == {before, missed}
    assert old not in await box.runs()


async def test_a_run_the_provider_did_not_answer_is_tried_again_later(box: _Box) -> None:
    """An outage uses up a run's attempts in minutes; other failures stay."""
    outage, broken = await box.mail("one"), await box.mail("two")
    await box.read()
    for mail, code in ((outage, "no_answer"), (broken, "misconfigured")):
        await box.run_sql(
            "UPDATE pipeline_runs SET status = 'failed', attempts = 5, error_class = :c, "
            "finished_at = now() - interval '2 hours' WHERE message_id = :m", c=code, m=mail,
        )
    assert await box.work() == 1
    assert await box.runs() == {outage: "done", broken: "failed"}


async def test_a_persons_ruling_beats_the_verdict_of_a_run_that_comes_later(box: _Box) -> None:
    """The person files a mail as wanted while its run still waits."""
    mail = await box.mail()
    await box.read()
    await SpamFeedbackHandler(box.db, VerdictRepository(box.db)).apply_human_ruling(
        mail, box.account, is_spam=False,
    )
    await box.work()
    assert await box.folder_of(mail) == "INBOX"


async def _state(box: _Box, mail: uuid.UUID) -> tuple[str, bool, bool]:
    """(folder, read, judged spam) of a mail that is still there."""
    async with box.db.session() as session:
        row = (await session.execute(
            text(
                "SELECT m.is_seen, coalesce(v.is_spam, false) AS is_spam FROM messages m "
                "LEFT JOIN verdicts v ON v.account_id = m.account_id AND v.msg_key = m.msg_key "
                "WHERE m.id = :m AND m.expunged_at IS NULL"
            ),
            {"m": mail},
        )).one()
    return await box.folder_of(mail), row.is_seen, row.is_spam


async def test_a_late_check_leaves_a_mail_where_the_person_has_filed_it(box: _Box) -> None:
    """The provider was away in the morning; the mail was filed at nine and is
    judged at eleven."""
    await box.folder("Projects")
    mail, left = await box.mail(), await box.mail()
    await box.read()
    await box.run_sql(
        "UPDATE pipeline_runs SET status = 'failed', attempts = 5, error_class = 'no_answer', "
        "finished_at = now() - interval '2 hours' WHERE account_id = :a", a=box.account,
    )
    await box.run_sql(
        "UPDATE messages SET folder_id = :f WHERE id = :m", f=box.folders["Projects"], m=mail,
    )

    assert await box.work() == 2

    assert await _state(box, mail) == ("Projects", False, True)
    assert await _state(box, left) == ("Junk", True, True)


async def test_a_mail_filed_in_another_client_while_nobody_read_the_journal_stays_there(
    box: _Box,
) -> None:
    """Another client's move gives the mail a new row: the journal then holds
    its arrival, and one more line that looks like an arrival."""
    await box.folder("Projects")
    header = "<filed@example.org>"
    first = await box.mail(header=header, ago=timedelta(minutes=9))
    await box.run_sql("UPDATE messages SET expunged_at = now() WHERE id = :m", m=first)
    filed = await box.mail(header=header, ago=timedelta(minutes=9), folder="Projects")

    await box.read()
    assert await box.work() == 1

    assert await _state(box, filed) == ("Projects", False, True)


async def test_a_run_begun_again_goes_on_with_a_mail_a_rule_has_moved(
    box: _Box, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rule sorts the mail, then the provider does not answer. The folder is
    the run's own doing when it is worked again, not the person's."""
    await box.folder("Lists")
    await PipelineRevisionRepository(box.db).append(box.person, {"enabled": True, "stages": [
        {"stage_id": "sort", "type": "match", "config": {
            "when": {"subject_contains": "viagra"}, "effects": [{"move": {"folder_name": "Lists"}}],
        }},
        {"stage_id": "check", "type": "classify", "config": {}},
        {"stage_id": "spam", "type": "match", "config": {
            "when": {"verdict_is": "spam"}, "effects": [{"move": {"special_use": "junk"}}],
        }},
    ]}, note="rules")
    mail = await box.mail()
    await box.read()

    async def away(*_args: Any) -> Any:
        raise StageTransient("away", code="no_answer")

    with monkeypatch.context() as patch:
        patch.setattr(ClassifyStage, "execute", away)
        await box.work()
    assert await box.folder_of(mail) == "Lists"
    await box.run_sql(
        "UPDATE pipeline_runs SET next_attempt_at = now() WHERE message_id = :m", m=mail,
    )
    assert await box.work() == 1

    assert await box.folder_of(mail) == "Junk"


async def test_a_mail_filed_while_the_model_is_asked_is_neither_moved_nor_marked(
    box: _Box, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await box.folder("Projects")
    mail = await box.mail()
    await box.read()
    judge = ClassifyStage.execute

    async def slowly(self: ClassifyStage, msg: Any, ctx: Any) -> Any:
        outcome = await judge(self, msg, ctx)
        await box.run_sql(
            "UPDATE messages SET folder_id = :f WHERE id = :m", f=box.folders["Projects"], m=mail,
        )
        return outcome

    monkeypatch.setattr(ClassifyStage, "execute", slowly)
    assert await box.work() == 1

    assert await _state(box, mail) == ("Projects", False, True)


async def test_what_a_run_leaves_behind_names_nothing(box: _Box) -> None:
    mail = await box.mail()
    await box.read()
    await box.work()
    async with box.db.session() as session:
        row = await session.scalar(
            text("SELECT r::text FROM pipeline_runs r WHERE message_id = :m"), {"m": mail},
        )
        [trace] = (await session.scalars(
            PipelineRun.__table__.select().with_only_columns(PipelineRun.trace)
            .where(PipelineRun.message_id == mail)
        )).all()
    assert [t["stage_id"] for t in trace] == ["classify", "move-spam", "orders"]
    for word in ("viagra", "move-spam", "ada@example.org"):
        assert word not in row and word.encode().hex() not in row


async def test_a_ruling_given_while_the_model_is_asked_wins(
    box: _Box, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mail = await box.mail()
    await box.read()
    judge = ClassifyStage.execute

    async def slowly(self: ClassifyStage, msg: Any, ctx: Any) -> Any:
        outcome = await judge(self, msg, ctx)
        await SpamFeedbackHandler(box.db, VerdictRepository(box.db)).apply_human_ruling(
            mail, box.account, is_spam=False,
        )
        return outcome

    monkeypatch.setattr(ClassifyStage, "execute", slowly)
    assert await box.work() == 1
    assert await box.folder_of(mail) == "INBOX"
