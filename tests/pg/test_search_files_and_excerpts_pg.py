"""What a search result shows of a mail, and that the name of an attached file
finds it."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Attachment
from mail_verdict.search.file import open_file
from tests.helpers.mail_rows import insert_row
from tests.helpers.sealed_pg import TEST_KEYS
from tests.helpers.search_files import SearchFiles
from tests.pg.test_search_writer_pg import _finds, _Person, _until

pytestmark = pytest.mark.asyncio


async def _attach(person: _Person, message_id: uuid.UUID, filename: str) -> None:
    async with person.db.session() as session:
        await insert_row(
            session, Attachment, id=uuid.uuid4(), message_id=message_id, filename=filename,
            content_type="application/pdf", data=b"%PDF",
        )


@pytest.mark.parametrize(
    "asked",
    ["Arbeitsbescheinigung_Keller.pdf", "arbeitsbescheinigung", "bescheinigung"],
)
async def test_a_mail_is_found_by_the_name_of_a_file_attached_to_it(
    migrated_db: DatabaseConnection, search_files: SearchFiles, asked: str,
) -> None:
    person = await _Person(migrated_db).make()
    message = await person.mail("Unterlagen", body_text="Anbei wie besprochen.")
    await _attach(person, message, "Arbeitsbescheinigung_Keller.pdf")

    (hit,) = (await person.search(asked)).hits

    assert hit.message.id == message
    assert hit.snippet and "**" in hit.snippet and ".pdf" in hit.snippet


async def test_a_file_of_another_version_is_made_again_without_any_news(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    """People have files from before: no mail changes, and the writer that
    starts makes them anew."""
    person = await _Person(migrated_db).make()
    message = await person.mail("Unterlagen")
    await search_files.writer.settle([person.account_id])
    await search_files.writer.stop()
    await _attach(person, message, "Mietvertrag.pdf")
    path: Path = person.file(search_files.directory)
    old = open_file(path, TEST_KEYS.ring_of_everything(person.user_id), write=True)
    old.execute("DELETE FROM words")
    old.execute("PRAGMA user_version = 3")
    old.close()
    search_files.follows = False
    search_files.writer = search_files.new_writer()

    await search_files.writer.start()
    try:
        await _until(lambda: _finds(person, "mietvertrag", {message}))
    finally:
        await search_files.writer.stop()


@pytest.mark.parametrize(
    ("asked", "body", "shown"),
    [
        # Found by the subject: the excerpt is what was written, not the subject.
        ("quittung", "Danke für Ihren Einkauf.", "Danke für Ihren Einkauf."),
        # The header block of a forwarded mail is nothing somebody wrote.
        (
            "quittung",
            "Von: Laden <shop@example.org>\nAn: me@example.org\nBetreff: Quittung 7\n\n"
            "Die Ware ist unterwegs.",
            "Die Ware ist unterwegs.",
        ),
        # A text that opens with its own subject as a heading.
        ("quittung", "Quittung 7\nZwei Stühle.", "Zwei Stühle."),
        # Found in the text: around the word, without the header lines.
        (
            "stühle",
            "Von: Laden <shop@example.org>\n\n" + "Vorab. " * 30 + "Zwei Stühle.",
            "**Stühle**",
        ),
    ],
)
async def test_an_excerpt_is_what_was_written(
    migrated_db: DatabaseConnection, search_files: SearchFiles, asked: str, body: str, shown: str,
) -> None:
    person = await _Person(migrated_db).make()
    await person.mail(
        "Quittung 7", body_text=body, from_addr="Laden <shop@example.org>",
        to_addrs=["me@example.org"],
    )

    (hit,) = (await person.search(asked)).hits

    assert hit.snippet and shown in hit.snippet
    assert "@" not in hit.snippet and "Quittung 7" not in hit.snippet


async def test_a_mail_is_found_by_the_name_a_recipient_was_written_with(
    migrated_db: DatabaseConnection, search_files: SearchFiles,
) -> None:
    person = await _Person(migrated_db).make()
    message = await person.mail(
        "Hallo", to_addrs=["am@example.org"], names={"am@example.org": "Anna Müller"},
    )

    assert await person.found("mueller") == {message}
