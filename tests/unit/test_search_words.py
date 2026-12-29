"""What a query asks for and in which order a search file answers, on a file in
memory."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import apsw
import pytest

from mail_verdict.search import fill, words
from mail_verdict.search.file import _SCHEMA, AccountProgress, store_progress
from mail_verdict.search.text import snippet_of

_ACCOUNT, _FOLDER = uuid.uuid4(), uuid.uuid4()
_START = datetime(2026, 1, 1, tzinfo=UTC)


class _File:
    def __init__(self) -> None:
        self.connection = apsw.Connection(":memory:")
        self.connection.execute(_SCHEMA)
        store_progress(self.connection, _ACCOUNT, AccountProgress((1, 1, 1), True))  # type: ignore[arg-type]
        self.names: dict[uuid.UUID, str] = {}

    def add(self, name: str, subject: str = "", body: str = "", *, sender: str = "",
            at: datetime | None = _START) -> None:
        message_id = uuid.uuid4()
        self.names[message_id] = name
        with self.connection:
            fill.add_mail(self.connection, [fill.MailEntry(
                id=message_id, account_id=_ACCOUNT, folder_id=_FOLDER, msg_key=message_id.bytes,
                received_at=at, is_seen=False, is_archived=False, subject=subject, sender=sender,
                recipients="", body=body, vector=None, sightings=(),
            )])

    def find(
        self, query: str, *, terms: bool = False, limit: int = 100, after: uuid.UUID | None = None,
    ) -> words.Page:
        return words.search(
            self.connection, words.Vocabulary(),
            (words.wanted_terms if terms else words.wanted_words)(query),
            words.Reach((_ACCOUNT,)), fields=words.SEARCH_FIELDS, after=after, limit=limit,
        )

    def found(self, query: str, *, terms: bool = False) -> list[str]:
        return [self.names[i] for i, _ in self.find(query, terms=terms).hits]


@pytest.mark.parametrize(("query", "expected"), [
    ("red kite", {"both", "apart"}),
    ('"red kite"', {"both"}),
    ("kite -red", {"kite"}),
    ("red OR blue", {"both", "apart", "blue"}),
    ("kite red OR blue -sky", {"both", "apart"}),
    ('-red', set()),
    ('" OR ( * ^ NEAR', set()),
])
def test_an_agents_query_may_use_phrases_exclusions_and_or(query: str, expected: set[str]) -> None:
    file = _File()
    file.add("both", "a red kite")
    file.add("apart", "red", "a kite")
    file.add("kite", "kite")
    file.add("blue", "blue sky")
    assert set(file.found(query, terms=True)) == expected


def test_the_same_signs_on_the_search_page_are_no_syntax() -> None:
    file = _File()
    file.add("both", "a red kite")
    file.add("kite", "kite")
    assert file.found("kite -red") == ["both"]


def test_a_lone_letter_is_the_word_it_is_and_two_are_a_beginning() -> None:
    file = _File()
    file.add("word", "plan b")
    file.add("beginning", "best")
    assert file.found("b") == ["word"]
    assert file.found("be") == ["beginning"]


def test_more_messages_in_one_second_than_it_has_numbers_are_all_found_in_order() -> None:
    file = _File()
    file.add("next", "swarm", at=_START + timedelta(seconds=2))
    for number in range(150):
        file.add(f"n{number}", "swarm")
    file.add("undated", "swarm", at=None)
    file.add("before", "swarm", at=_START - timedelta(days=30_000))
    pages, after = [], None
    while True:
        page = file.find("swarm", limit=40, after=after)
        pages += [file.names[i] for i, _ in page.hits]
        after = page.cursor
        if after is None:
            break
    assert len(pages) == len(set(pages)) == page.total == 153
    assert pages[-2:] == ["before", "undated"]


def test_a_message_id_is_no_cursor() -> None:
    for _ in range(50):
        with pytest.raises(ValueError, match="cursor"):
            words.read_cursor(uuid.uuid4())


def test_an_excerpt_marks_the_word_as_it_was_written() -> None:
    assert snippet_of("Die Prüfung ist da", ["prufung"]) == "Die **Prüfung** ist da"
    assert snippet_of("nothing like it", ["xyz"]) == "nothing like it"
