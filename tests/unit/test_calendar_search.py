"""Searching events: calendar/search.py's two stages -- the searchable text
read off a stored body's lines, and the hit one event gives."""

from __future__ import annotations

from datetime import UTC, datetime

from mail_verdict.calendar import ical, search

_NOW = datetime(2027, 3, 10, 12, 0, tzinfo=UTC)

_VTIMEZONE = (
    "BEGIN:VTIMEZONE\r\nTZID:Europe/Berlin\r\nBEGIN:STANDARD\r\nTZOFFSETFROM:+0100\r\n"
    "TZOFFSETTO:+0100\r\nTZNAME:CET\r\nDTSTART:19700101T000000\r\nEND:STANDARD\r\n"
    "END:VTIMEZONE\r\n"
)


def _body(*events: str, timezone: bool = False) -> str:
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n"
        + (_VTIMEZONE if timezone else "")
        + "".join(events) + "END:VCALENDAR\r\n"
    )


def _event(*lines: str, uid: str = "e1@example.com") -> str:
    return "BEGIN:VEVENT\r\n" + f"UID:{uid}\r\nDTSTAMP:20270101T000000Z\r\n" + "".join(
        f"{line}\r\n" for line in lines
    ) + "END:VEVENT\r\n"


def _hit(data: str, query: str | None, addresses: tuple[str, ...] = (), **window: datetime) -> (
    search.Hit | None
):
    return search.find_hit(
        ical.build_expansion_query(data), query, frozenset(addresses), now=_NOW, **window,
    )


def _found(data: str, query: str) -> bool:
    return search.text_matches(search.search_text(data), search.needle_of(query), ())


class TestSearchableText:
    """Stage one has to find what the parser reads, and nothing it does not
    show: otherwise a match is missed, or every event becomes a candidate."""

    _NOTES = (
        # Folded inside "Theaterstraße" (between the two bytes' worth of
        # the line limit), with escaped commas, a semicolon and a newline.
        "DESCRIPTION:Bring the signed contract\\, the slides\\; and the budget sheet. Th\r\n"
        " eaterstraße 12\\nsecond floor"
    )

    def test_folded_and_escaped_notes_match_as_the_parser_reads_them(self) -> None:
        data = _body(_event(
            "DTSTART:20270312T090000Z", "DTEND:20270312T100000Z", "SUMMARY:Review",
            self._NOTES,
        ))
        queries = ("contract, the slides; and", "theaterstraße 12 second floor", " BUDGET  sheet ")
        for query in queries:
            assert _found(data, query), query
            hit = _hit(data, query)
            assert hit is not None and hit.match.field == "notes", query

    def test_umlauts_and_their_two_letters_find_each_other(self) -> None:
        data = _body(_event(
            "DTSTART:20270312T090000Z", "DTEND:20270312T100000Z", "SUMMARY:Übergabe",
            "LOCATION:Mueller GmbH", self._NOTES,
        ))
        for query, field in (
            ("uebergabe", "title"), ("müller", "place"), ("theaterstrasse 12", "notes"),
        ):
            assert _found(data, query), query
            hit = _hit(data, query)
            assert hit is not None and hit.match.field == field, query

    def test_what_a_result_never_shows_is_not_searched(self) -> None:
        """A zone named after a city, an alarm's text, a person's answer or a
        private property are in every event of some calendars."""
        data = _body(_event(
            "DTSTART;TZID=Europe/Berlin:20270312T090000",
            "DTEND;TZID=Europe/Berlin:20270312T100000",
            "SUMMARY:Review",
            "X-PRIVATE-NOTE:confidential",
            "ATTENDEE;CN=Lena Fischer;PARTSTAT=ACCEPTED:mailto:lena@example.com",
            "BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:Reminder", "TRIGGER:-PT15M",
            "END:VALARM",
        ), timezone=True)
        for query in ("berlin", "reminder", "accepted", "confidential", "mailto"):
            assert not _found(data, query), query
        assert _found(data, "lena fischer")

    def test_a_guest_with_a_quoted_name_is_found_by_name_and_address(self) -> None:
        data = _body(_event(
            "DTSTART:20270312T090000Z", "SUMMARY:Planning",
            'ATTENDEE;ROLE=REQ-PARTICIPANT;CN="Fischer, Lena":mailto:Lena@Example.com',
        ))
        text = search.search_text(data)
        assert text.addresses == {"lena@example.com"}
        assert search.text_matches(text, search.needle_of("fischer, lena"), ())
        hit = _hit(data, "fischer")
        assert hit is not None
        assert hit.match == search.Match("guest", "Fischer, Lena <Lena@Example.com>")


class TestOneHitPerEvent:
    def test_a_series_is_its_next_occurrence_skipping_a_cancelled_one(self) -> None:
        data = _body(
            _event(
                "DTSTART:20270301T090000Z", "DTEND:20270301T100000Z", "SUMMARY:Standup",
                "RRULE:FREQ=WEEKLY",
            ),
            _event(
                "RECURRENCE-ID:20270315T090000Z", "DTSTART:20270315T090000Z",
                "DTEND:20270315T100000Z", "SUMMARY:Standup", "STATUS:CANCELLED",
            ),
        )
        hit = _hit(data, "standup")
        assert hit is not None and hit.upcoming
        assert hit.occurrence.dtstart == datetime(2027, 3, 22, 9, 0, tzinfo=UTC)
        assert hit.occurrence.rrule == "FREQ=WEEKLY"

    def test_a_series_that_has_ended_is_its_last_occurrence(self) -> None:
        data = _body(_event(
            "DTSTART:20260105T090000Z", "DTEND:20260105T100000Z", "SUMMARY:Course",
            "RRULE:FREQ=DAILY;COUNT=40",
        ))
        hit = _hit(data, "course")
        assert hit is not None and not hit.upcoming
        assert hit.occurrence.dtstart == datetime(2026, 2, 13, 9, 0, tzinfo=UTC)

    def test_an_occurrence_renamed_on_its_own_is_the_hit_for_its_own_name(self) -> None:
        """The series does not match the new name; the one occurrence does,
        and the series' own next occurrence skips it for the old name."""
        data = _body(
            _event(
                "DTSTART:20270301T090000Z", "DTEND:20270301T100000Z", "SUMMARY:Team sync",
                "RRULE:FREQ=WEEKLY",
            ),
            _event(
                "RECURRENCE-ID:20270315T090000Z", "DTSTART:20270315T110000Z",
                "DTEND:20270315T120000Z", "SUMMARY:Farewell lunch",
            ),
        )
        farewell = _hit(data, "farewell")
        assert farewell is not None and farewell.match.field == "title"
        assert farewell.occurrence.recurrence_id == "20270315T090000Z"
        assert farewell.occurrence.dtstart == datetime(2027, 3, 15, 11, 0, tzinfo=UTC)
        sync = _hit(data, "team sync")
        assert sync is not None
        assert sync.occurrence.dtstart == datetime(2027, 3, 22, 9, 0, tzinfo=UTC)

    def test_a_guest_of_one_occurrence_finds_that_occurrence(self) -> None:
        data = _body(
            _event(
                "DTSTART:20270301T090000Z", "DTEND:20270301T100000Z", "SUMMARY:Office hours",
                "RRULE:FREQ=WEEKLY",
            ),
            _event(
                "RECURRENCE-ID:20270308T090000Z", "DTSTART:20270308T090000Z",
                "DTEND:20270308T100000Z", "SUMMARY:Office hours",
                "ATTENDEE;CN=Lena:mailto:lena@example.com",
            ),
        )
        hit = _hit(data, None, ("lena@example.com",))
        assert hit is not None and not hit.upcoming
        assert hit.occurrence.recurrence_id == "20270308T090000Z"
        assert hit.match == search.Match("guest", "Lena <lena@example.com>")
        assert _hit(data, None, ("ben@example.com",)) is None

    def test_text_and_person_must_both_hold(self) -> None:
        data = _body(_event(
            "DTSTART:20270312T090000Z", "SUMMARY:Dentist",
            "ORGANIZER;CN=Dr Wolf:mailto:wolf@example.com",
        ))
        hit = _hit(data, "dentist", ("wolf@example.com",))
        assert hit is not None and hit.match.field == "title"
        assert _hit(data, "dentist", ("lena@example.com",)) is None
        organizer = _hit(data, None, ("WOLF@example.com".lower(),))
        assert organizer is not None and organizer.match.field == "organizer"

    def test_the_window_bounds_which_occurrence_counts(self) -> None:
        data = _body(_event(
            "DTSTART:20270301T090000Z", "DTEND:20270301T100000Z", "SUMMARY:Standup",
            "RRULE:FREQ=WEEKLY",
        ))
        april = _hit(
            data, "standup", window_start=datetime(2027, 4, 1, tzinfo=UTC),
            window_end=datetime(2027, 5, 1, tzinfo=UTC),
        )
        assert april is not None and april.upcoming
        assert april.occurrence.dtstart == datetime(2027, 4, 5, 9, 0, tzinfo=UTC)
        february = _hit(
            data, "standup", window_start=datetime(2027, 2, 1, tzinfo=UTC),
            window_end=datetime(2027, 3, 1, tzinfo=UTC),
        )
        assert february is None
        early_march = _hit(
            data, "standup", window_start=datetime(2027, 3, 1, tzinfo=UTC),
            window_end=datetime(2027, 3, 9, tzinfo=UTC),
        )
        assert early_march is not None and not early_march.upcoming
        assert early_march.occurrence.dtstart == datetime(2027, 3, 8, 9, 0, tzinfo=UTC)

    def test_long_notes_show_the_words_around_the_match(self) -> None:
        words = " ".join(f"word{i}" for i in range(40))
        data = _body(_event(
            "DTSTART:20270312T090000Z", "SUMMARY:Review",
            f"DESCRIPTION:{words} needle {words}",
        ))
        hit = _hit(data, "needle")
        assert hit is not None
        assert hit.match.text.startswith("…") and hit.match.text.endswith("…")
        assert "needle" in hit.match.text and len(hit.match.text) < 120
