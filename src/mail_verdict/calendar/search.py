"""
Searching events: which stored events match, where, and which of their
occurrences a result list shows.

Two stages, so a search costs a scan of short texts rather than a parse
of every event:

- `search_text()` reads a body's searchable text straight off its lines --
  folded lines joined, values unescaped, the title, place, notes, guests
  and organizer of every VEVENT and nothing else (no alarm, no time zone,
  no parameter but a person's name) -- folded, with the addresses
  taking part. It is cached per object and write (`cached_texts` /
  `remember`), so after the first search of an account only events
  written since are read again. `text_matches()` is the stage-one test.
- `find_hit()` reads one candidate's components with the full iCalendar
  parser and decides: which component matched, in which field, and which
  occurrence the result shows.

An event is one hit, whatever it repeats:

- matched on its master, a single event is itself; a series is its next
  occurrence not yet over, or its last one when none is left, skipping
  cancelled occurrences and those a stored exception changed so that
  they no longer match;
- matched only on a stored exception (an occurrence renamed, a guest
  added to one meeting), the hit is that occurrence.

`window_start` / `window_end` bound which occurrences count; "upcoming"
means not yet over at `now`.
"""

from __future__ import annotations

import re
import threading
import unicodedata
import uuid
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from mail_verdict.calendar import ical
from mail_verdict.calendar.expansion_cache import LruCache
from mail_verdict.seal.keys import when_locked
from mail_verdict.search.text import fold, place_of

MatchField = Literal["title", "place", "notes", "guest", "organizer"]

# How far a series is read ahead for its next occurrence before it counts
# as having none: skipped occurrences (cancelled, or changed so they no
# longer match) are read through up to this many.
_MAX_READ_AHEAD = 500

# The characters of notes shown on either side of a match.
_SNIPPET_RADIUS = 40

# A past occurrence is first looked for in the year before the window's
# end; only a series with none there is read from its start, at most this
# many occurrences far (a daily series of nearly thirty years).
_RECENT_PAST = timedelta(days=366)
_MAX_READ_BACK = 10000

# Searchable texts kept in this process. One is a few hundred bytes for an
# ordinary event (a few kilobytes with long notes), so this holds several
# large accounts' calendars in some tens of megabytes.
_MAX_TEXT_ENTRIES = 32768

_UNFOLD = re.compile(r"\r?\n[ \t]")
_ESCAPED = re.compile(r"\\([\\,;nN])")
_TEXT_PROPERTIES = frozenset({"SUMMARY", "LOCATION", "DESCRIPTION"})
_PEOPLE_PROPERTIES = frozenset({"ATTENDEE", "ORGANIZER"})


@dataclass(frozen=True)
class Match:
    """Where a search matched: the field, and the text a result shows for
    it -- the title or place itself, the notes around the match, a guest or
    the organizer as "Name <address>"."""

    field: MatchField
    text: str


@dataclass(frozen=True)
class Hit:
    """One event as a result: the occurrence shown, whether it is still to
    come, and where the search matched."""

    occurrence: ical.ParsedEvent
    upcoming: bool
    match: Match


@dataclass(frozen=True)
class SearchText:
    """What stage one compares: every searchable value of an event, one per
    line, folded; and the addresses of its guests and organizer."""

    text: str
    addresses: frozenset[str]


def _normal(text: str) -> str:
    """Text as it is compared: runs of whitespace as one space."""
    return " ".join(unicodedata.normalize("NFC", text).split())


def needle_of(query: str) -> str:
    """A query as both stages look for it, in any spelling."""
    return _normal(query)


def _place(needle: str, text: str) -> tuple[int, int] | None:
    """Where `needle` stands in a `_normal` text."""
    return place_of(needle, fold(text))


def _unescape(value: str) -> str:
    return _ESCAPED.sub(lambda m: "\n" if m[1] in "nN" else m[1], value)


def _split_line(line: str) -> tuple[str, str, str] | None:
    """(NAME, parameters, value) of a content line, split at the first colon
    outside a quoted parameter value; None for a line without one."""
    if '"' not in line:
        colon = line.find(":")
    else:
        quoted, colon = False, -1
        for i, char in enumerate(line):
            if char == '"':
                quoted = not quoted
            elif char == ":" and not quoted:
                colon = i
                break
    if colon < 0:
        return None
    head = line[:colon]
    name, _, params = head.partition(";")
    return name.upper(), params, line[colon + 1:]


def _cn(params: str) -> str | None:
    """The CN parameter's value, unquoted."""
    for param in re.findall(r'(?:[^;"]|"[^"]*")+', params):
        key, _, value = param.partition("=")
        if key.strip().upper() == "CN":
            return value.strip().strip('"') or None
    return None


def _address(value: str) -> str:
    text = value.strip()
    return text[7:].strip() if text.lower().startswith("mailto:") else text


def search_text(data: str) -> SearchText:
    """
    The searchable text of a stored body (module docstring): the values of
    SUMMARY, LOCATION and DESCRIPTION and each ATTENDEE and ORGANIZER as
    "Name <address>", of every VEVENT, never of a component inside one.
    """
    values: list[str] = []
    addresses: set[str] = set()
    components: list[str] = []
    for line in _UNFOLD.sub("", data).splitlines():
        split = _split_line(line)
        if split is None:
            continue
        name, params, value = split
        if name == "BEGIN":
            components.append(value.strip().upper())
        elif name == "END":
            if components:
                components.pop()
        elif components and components[-1] == "VEVENT":
            if name in _TEXT_PROPERTIES:
                values.append(fold(_normal(_unescape(value))))
            elif name in _PEOPLE_PROPERTIES:
                address = _address(value)
                values.append(fold(_normal(_person(address, _cn(params)))))
                addresses.add(address.lower())
    return SearchText(text="\n".join(v for v in values if v), addresses=frozenset(addresses))


def text_matches(text: SearchText, needle: str | None, addresses: Collection[str]) -> bool:
    """Stage one: `needle` (needle_of) in one of the values, and one of
    `addresses` (lowercased) taking part -- each only when given."""
    if needle and place_of(needle, text.text) is None:
        return False
    return not addresses or not text.addresses.isdisjoint(addresses)


_texts: LruCache[tuple[uuid.UUID, datetime], SearchText] = LruCache(_MAX_TEXT_ENTRIES)
_texts_lock = threading.Lock()


def cached_texts(
    written: Iterable[tuple[uuid.UUID, datetime]],
) -> dict[uuid.UUID, SearchText]:
    """The texts already read for these (object id, written at) pairs -- a
    row written again since has a new stamp and is not among them."""
    found: dict[uuid.UUID, SearchText] = {}
    with _texts_lock:
        for key in written:
            text = _texts.get_hit(key)
            if text is not None:
                found[key[0]] = text
    return found


def remember(object_id: uuid.UUID, written_at: datetime, text: SearchText) -> None:
    """Keep one object's text for the write it was read from."""
    with _texts_lock:
        _texts.put((object_id, written_at), text)


# A series' shown occurrence, per write and question: reading a series
# walks it from its start, and typing a query asks the same series again
# at every keystroke. An upcoming answer holds until that occurrence is
# over; a past one for as long as the write stands, since a series with
# nothing left to come gains nothing without being written again.
_SeriesKey = tuple[
    uuid.UUID, datetime, frozenset[str | None], datetime | None, datetime | None,
]
# Each answer is wrapped in a 1-tuple, so a series with no occurrence to
# show is kept too.
_series: LruCache[_SeriesKey, tuple[tuple[ical.ParsedEvent, bool] | None]] = LruCache(
    _MAX_TEXT_ENTRIES,
)


def _forget(_user_id: uuid.UUID) -> None:
    with _texts_lock:
        _texts.forget()
        _series.forget()


# What was read is opened content: nobody's outlives their keys.
when_locked(_forget)


def _person(email: str, cn: str | None) -> str:
    return f"{cn} <{email}>" if cn else email


def _snippet(text: str, place: tuple[int, int]) -> str:
    """The words around `place` in `text`, cut at word boundaries with an
    ellipsis where text goes on."""
    at, match_end = place
    start = max(0, at - _SNIPPET_RADIUS)
    end = min(len(text), match_end + _SNIPPET_RADIUS)
    if start > 0:
        space = text.find(" ", start, at)
        start = space + 1 if space != -1 else start
    if end < len(text):
        space = text.rfind(" ", match_end, end)
        end = space if space != -1 else end
    return ("…" if start > 0 else "") + text[start:end] + ("…" if end < len(text) else "")


def _text_match(event: ical.ParsedEvent, needle: str) -> Match | None:
    """The first field of `event` holding `needle`, in the order a result
    names them."""
    fields: list[tuple[MatchField, str | None]] = [
        ("title", event.summary), ("place", event.location), ("notes", event.description),
    ]
    for name, value in fields:
        if value and (place := _place(needle, text := _normal(value))) is not None:
            return Match(name, _snippet(text, place) if name == "notes" else text)
    for attendee in event.attendees:
        person = _person(attendee.email, attendee.cn)
        if _place(needle, _normal(person)) is not None:
            return Match("guest", person)
    if event.organizer is not None:
        person = _person(event.organizer.email, event.organizer.cn)
        if _place(needle, _normal(person)) is not None:
            return Match("organizer", person)
    return None


def _person_match(event: ical.ParsedEvent, addresses: Collection[str]) -> Match | None:
    """One of `addresses` (lowercased) as a guest or the organizer of `event`."""
    for attendee in event.attendees:
        if attendee.email.lower() in addresses:
            return Match("guest", _person(attendee.email, attendee.cn))
    if event.organizer is not None and event.organizer.email.lower() in addresses:
        return Match("organizer", _person(event.organizer.email, event.organizer.cn))
    return None


def component_match(
    event: ical.ParsedEvent, query: str | None, addresses: Collection[str],
) -> Match | None:
    """
    Whether one component matches: `query` in its title, place, notes, a
    guest or the organizer, and one of `addresses` among its guests or as
    its organizer -- each only when given.

    Args:
        event: A master or a stored exception
        query: The text searched for, or None
        addresses: Lowercased addresses one of which must take part, or empty

    Returns:
        Where it matched (the text match when both are given), or None
    """
    person = _person_match(event, addresses) if addresses else None
    if addresses and person is None:
        return None
    if query:
        return _text_match(event, needle_of(query))
    return person


def _within(
    occurrence: ical.ParsedEvent, window_start: datetime | None, window_end: datetime | None,
) -> bool:
    return (window_start is None or occurrence.dtend > window_start) and (
        window_end is None or occurrence.dtstart < window_end
    )


def _series_occurrence(
    eq: ical.ExpansionQuery, earliest: datetime, *,
    now: datetime, window_start: datetime | None, window_end: datetime | None,
    skipped: Collection[str | None],
) -> tuple[ical.ParsedEvent, bool] | None:
    """A series' next occurrence in the window, else its last one there,
    leaving out cancelled ones and those named in `skipped`.

    A series without an end has a next occurrence, so it is read from now
    on. One that ends is read once from a year back (or the window's start),
    which finds its next occurrence or its last one in the same pass; only
    one that ended longer ago is read again from its start."""

    def shown(occurrence: ical.Occurrence) -> bool:
        return occurrence.status != "cancelled" and occurrence.recurrence_id not in skipped

    ahead_from = max(now, window_start) if window_start is not None else now
    until = min(now, window_end) if window_end is not None else now
    since = window_start if window_start is not None else earliest

    def scan(begin: datetime, limit: int) -> tuple[ical.Occurrence | None, bool]:
        """The first shown occurrence not over at now from `begin` on, else
        the last shown one over by then."""
        last: ical.Occurrence | None = None
        for read, occurrence in enumerate(ical.occurrences_after(eq, begin)):
            if read >= limit or (window_end is not None and occurrence.start >= window_end):
                break
            if not shown(occurrence):
                continue
            if occurrence.end > now and occurrence.end > ahead_from:
                return occurrence, True
            if occurrence.start < until:
                last = occurrence
        return last, False

    if not ical.series_ends(eq) and (window_end is None or ahead_from < window_end):
        found, upcoming = scan(ahead_from, _MAX_READ_AHEAD)
        if found is not None:
            return found.read(), upcoming
    recent = max(since, until - _RECENT_PAST)
    for begin in (recent, since) if recent > since else (since,):
        found, upcoming = scan(min(begin, ahead_from), _MAX_READ_BACK)
        if found is not None:
            return found.read(), upcoming
    return None


def _nearest(
    occurrences: list[ical.ParsedEvent], now: datetime,
) -> tuple[ical.ParsedEvent, bool] | None:
    """The first occurrence not yet over, else the latest one."""
    ahead = sorted((o for o in occurrences if o.dtend > now), key=lambda o: o.dtstart)
    if ahead:
        return ahead[0], True
    past = sorted(occurrences, key=lambda o: o.dtstart)
    return (past[-1], False) if past else None


def find_hit(
    eq: ical.ExpansionQuery, query: str | None, addresses: Collection[str], *,
    now: datetime, window_start: datetime | None = None, window_end: datetime | None = None,
    written: tuple[uuid.UUID, datetime] | None = None,
) -> Hit | None:
    """
    One stored event as a search result (module docstring), or None when
    it does not match or has no occurrence in the window.

    Args:
        eq: The event's parsed body (build_expansion_query)
        query: The text searched for, or None
        addresses: Lowercased addresses one of which must take part, or empty
        now: Where upcoming ends and past begins
        window_start: The earliest end an occurrence may have, or None
        window_end: The latest start an occurrence may have, or None
        written: The object's id and when it was last written, under
            which a series' shown occurrence is kept for the next search

    Raises:
        ValueError: the body holds no event
    """
    master, exceptions = ical.stored_components(eq)
    matches = {e.recurrence_id: component_match(e, query, addresses) for e in exceptions}
    master_match = component_match(master, query, addresses)

    found: tuple[ical.ParsedEvent, bool] | None
    if master_match is not None and master.is_recurring:
        skipped = frozenset(rid for rid, match in matches.items() if match is None)
        key = (*written, skipped, window_start, window_end) if written is not None else None
        with _texts_lock:
            cached = _series.get_hit(key) if key is not None else None
        still = cached is not None and (
            cached[0] is None or not cached[0][1] or now < cached[0][0].dtend
        )
        if cached is not None and still:
            found = cached[0]
        else:
            earliest = min([master.dtstart, *(e.dtstart for e in exceptions)])
            found = _series_occurrence(
                eq, earliest - timedelta(days=1), now=now, window_start=window_start,
                window_end=window_end, skipped=skipped,
            )
            if key is not None:
                with _texts_lock:
                    _series.put(key, (found,))
        match = master_match
        if found is not None:
            match = matches.get(found[0].recurrence_id) or master_match
    elif master_match is not None:
        found = (master, master.dtend > now) if _within(master, window_start, window_end) else None
        match = master_match
    else:
        matched = [
            e for e in exceptions
            if matches[e.recurrence_id] is not None and e.status != "cancelled"
            and _within(e, window_start, window_end)
        ]
        found = _nearest(matched, now)
        match = matches[found[0].recurrence_id] if found is not None else None  # type: ignore[assignment]
    if found is None or match is None:
        return None
    occurrence, upcoming = found
    return Hit(occurrence=occurrence, upcoming=upcoming, match=match)
