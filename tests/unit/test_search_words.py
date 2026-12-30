"""What a query asks for and in which order a search file answers, on a file in
memory."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import apsw
import pytest

from mail_verdict.correspondents.harvest import Sighting
from mail_verdict.search import fill, people, words
from mail_verdict.search.file import _SCHEMA, AccountProgress, store_progress
from mail_verdict.search.text import snippet_of

_ACCOUNT, _FOLDER = uuid.uuid4(), uuid.uuid4()
_START = datetime(2026, 1, 1, tzinfo=UTC)


class _File:
    def __init__(self, path: str = ":memory:") -> None:
        self.connection = apsw.Connection(path)
        self.connection.execute(_SCHEMA)
        store_progress(self.connection, _ACCOUNT, AccountProgress((1, 1, 1), True))  # type: ignore[arg-type]
        self.names: dict[uuid.UUID, str] = {}
        # A search process keeps these for as long as the file is open.
        self.reader: apsw.Connection | None = None
        self.vocabulary: words.Vocabulary | None = None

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
            self.reader or self.connection, self.vocabulary or words.Vocabulary(),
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


def test_a_word_inside_a_longer_one_is_found_after_whole_words_and_beginnings() -> None:
    file = _File()
    file.add("text", "Hallo", "Ihre Jahresstromrechnungen liegen bei", at=_START + timedelta(1))
    file.add("subject", "Stromrechnung", at=_START)
    file.add("beginning", "Hallo", "Der Rechnungsbetrag")
    file.add("whole", "Hallo", "Die Rechnung")
    file.add("neither", "Rechnen Sie mit uns")
    assert file.found("rechnung") == ["whole", "beginning", "subject", "text"]


def test_a_mail_that_just_came_is_found_by_a_piece_of_a_word_not_seen_before(
    tmp_path: Path,
) -> None:
    file = _File(str(tmp_path / "file.db"))
    file.reader, file.vocabulary = apsw.Connection(str(tmp_path / "file.db")), words.Vocabulary()
    file.add("old", "Vorbestellung")
    assert file.found("bestellung") == ["old"]
    file.add("new", "Nachbestellung", at=_START + timedelta(1))
    assert file.found("bestellung") == ["new", "old"]


def test_words_may_be_inside_others_each_on_its_own() -> None:
    file = _File()
    file.add("both", "Stromrechnung", "vom Hauptbahnhof")
    file.add("one", "Stromrechnung")
    assert file.found("rechnung bahnhof") == ["both"]
    assert file.found('rechnung -vom', terms=True) == ["one"]
    assert file.found("bahnhof OR gibtsnicht", terms=True) == ["both"]


def test_the_end_of_a_name_and_what_follows_it_find_an_address() -> None:
    file = _File()
    file.add("hers", sender="Anna <annabecker@post.example>")
    file.add("apart", "annabecker", "post.example")
    file.add("other", sender="Anna <annabecker@mail.example>")
    assert file.found("becker@post.ex") == ["hers"]
    assert file.found("ker@mail") == ["other"]
    file.add("short", sender="paul.petersen43@post.example")
    assert file.found("aul.petersen43@p") == ["short"]


def test_a_slip_in_one_part_of_a_name_does_not_find_the_other_part_alone() -> None:
    file = _File()
    file.add("meant", sender="simon.petersen@post.example")
    file.add("simon", sender="simon.keller@post.example")
    assert file.found("simon.petrsen") == ["meant"]


def test_pages_go_on_from_beginnings_to_longer_words() -> None:
    file = _File()
    for number in range(9):
        at = _START + timedelta(number)
        file.add(f"n{number}", ["Rechnung", "Rechnungen", "Stromrechnung"][number % 3], at=at)
    pages, after = [], None
    while True:
        page = file.find("rechnung", limit=2, after=after)
        assert page.total == 9
        pages += [file.names[i] for i, _ in page.hits]
        after = page.cursor
        if after is None:
            break
    assert pages == ["n6", "n3", "n0", "n7", "n4", "n1", "n8", "n5", "n2"]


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


@pytest.mark.parametrize(("typed", "written"), [
    ("arbeitsunfaehigkeit", "Arbeitsunfähigkeit"), ("groesse", "SCHUHGRÖSSE"),
    ("muell", "Müllabfuhr"), ("menue", "Menü"), ("strasse", "Hauptstraße 5"), ("Straße", "strasse"),
    ("gruesse", "Grüße"), ("Grüße", "Gruesse"), ("Jörg", "Joerg Müller"),
    ("mueller@post", "müller@post.example"), ("unfähigkiet", "Unfaehigkeit"),
])
def test_umlauts_and_their_two_letters_find_each_other(typed: str, written: str) -> None:
    file = _File()
    file.add("in subject", written)
    file.add("in text", "Hallo", f"Es geht um {written}.")
    file.add("neither", "Unfug", "Fax aus Menden, strack gemahlen")
    found = file.found(typed)
    assert found[0] == "in subject" and "neither" not in found
    # A slip is looked for in subjects and senders alone.
    assert typed == "unfähigkiet" or found[-1] == "in text"


def test_letters_that_only_look_like_an_umlaut_find_no_more_than_they_say() -> None:
    file = _File()
    file.add("new", "neuer Termin")
    file.add("nine", "neun Termine")
    file.add("fax", "Hallo", "Fabrik")
    assert file.found("neue") == ["new"]
    assert file.found("fae") == []
    assert file.found("Termine -neuen", terms=True) == ["nine"]


def test_people_are_suggested_by_a_piece_of_a_name_or_address_with_or_without_accents() -> None:
    file = _File()
    for address, name in (("jörg@büro.example", None), ("x1@post.example", "Zoë Großmann")):
        fill.see(file.connection, _ACCOUNT, address.encode(), [
            Sighting(address=address, name=name, at=_START, direction="sent"),
        ])

    def suggested(typed: str) -> list[str]:
        return [
            row[0] for row in people.correspondents(file.connection, [_ACCOUNT], typed, [], 9)
        ]

    assert suggested("örg@bü") == suggested("org@bu") == ["jörg@büro.example"]
    assert suggested("joerg") == ["jörg@büro.example"]
    assert suggested("grossmann") == ["x1@post.example"]
    assert suggested("mann") == suggested("zoe") == ["x1@post.example"]


def test_a_message_id_is_no_cursor() -> None:
    for _ in range(50):
        with pytest.raises(ValueError, match="cursor"):
            words.read_cursor(uuid.uuid4())


def test_an_excerpt_marks_the_word_as_it_was_written() -> None:
    assert snippet_of("Die Prüfung ist da", ["prufung"]) == "Die **Prüfung** ist da"
    assert snippet_of("Die Prüfung ist da", ["pruefung"]) == "Die **Prüfung** ist da"
    assert snippet_of("nothing like it", ["xyz"]) == "nothing like it"
