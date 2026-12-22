"""
Reading and building iCalendar (VEVENT) bodies.

The unit of sync is the whole resource -- dav_objects.data holds one
VCALENDAR per UID, the master VEVENT plus its RECURRENCE-ID exceptions
exactly as the server stores them (consumer-contract.md's "Calendars and
contacts"). Recurrence is never expanded in storage; expand_instances()
is the read-time consumer concern the contract documents.

Every function here is pure: given a body (or a body and some fields),
return a new body or a parsed view. Nothing here touches the database --
calendar/repository.py and the API routers are what call these and hand
the result to postimap/actions.py.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Iterator
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import recurring_ical_events
from icalendar import Alarm, Calendar, Component, Event, Timezone, vCalAddress, vDDDTypes, vText

# A window this wide could contain more occurrences than a caller ever
# means to render, and expand_instances() refuses rather than letting
# recurring-ical-events actually generate them all in one call -- see
# TooManyOccurrencesError and _bounded_between().
MAX_EXPANDED_OCCURRENCES = 3000


class TooManyOccurrencesError(ValueError):
    """A series that could produce more than MAX_EXPANDED_OCCURRENCES
    occurrences inside the requested window -- raised once
    _bounded_between() has actually measured that many real occurrences,
    never predicted from the RRULE's own text."""


def _bounded_between(
    query: Any, window_start: datetime, window_end: datetime,
) -> list[Any]:
    """Every occurrence in [window_start, window_end), refusing once more
    than MAX_EXPANDED_OCCURRENCES real ones have been produced.

    A pre-check on the RRULE's own text was tried and abandoned: getting
    every RFC 5545 expansion rule right -- COUNT, UNTIL, RDATE, EXDATE,
    repeated properties, and BYHOUR/BYMINUTE/BYSECOND (which *widen* a
    series when FREQ is coarser than they are, not narrow it) -- is a lot
    of surface for something whose failure mode is either a bypass (the
    original attack, respelled) or a false positive (a legitimate event
    silently absent). This instead measures what the library actually
    produces and caps the result afterward.

    One call to query.between(), not a widening sequence of them. A
    probing form of this function -- several progressively larger calls
    starting from window_start, each meant to be cheaper than asking for
    the whole window at once -- was tried and measured. It made every
    ordinary long-running series (a daily reminder from a decade back is
    all it takes) several times slower rather than cheaper: the
    underlying rrule library has no way to skip forward to a lower bound,
    so every between() call walks the series from its own start
    regardless of how narrow a slice is asked for, and repeating that
    walk on each probe multiplies its cost by the number of probes
    instead of paying it once. It also does not protect against the
    thing it was written for -- a high-frequency series with a distant
    DTSTART hangs identically on the first, narrowest probe, since that
    walk-from-the-start cost has nothing to do with the probe's width.
    A single call pays the walk once, and the caller runs expansion off
    the event loop with a time budget, which is what actually bounds a
    series that never converges.

    Occurrences are still collected by identity rather than trusted as
    already-distinct: query.between() returns every occurrence
    *overlapping* the span it is given, and de-duplicating costs nothing
    when the underlying library already returns each once.
    """
    query_end = window_end - timedelta(microseconds=1)
    if query_end < window_start:
        return []
    collected: dict[tuple[Any, ...], Any] = {}
    for occurrence in query.between(window_start, query_end):
        collected.setdefault(_occurrence_identity(occurrence), occurrence)
    if len(collected) > MAX_EXPANDED_OCCURRENCES:
        raise TooManyOccurrencesError(
            f"more than {MAX_EXPANDED_OCCURRENCES} occurrences "
            f"between {window_start.isoformat()} and {window_end.isoformat()}",
        )
    return list(collected.values())


def _occurrence_identity(occurrence: Any) -> tuple[Any, ...]:
    """What makes one generated occurrence the same occurrence as
    another: its series, the instant it starts at, and the occurrence it
    overrides. Instants rather than the properties' own text -- the two
    occurrences either side of a DST fall-back read the same wall clock
    in the same zone and are two occurrences."""

    def instant(name: str) -> Any:
        prop = occurrence.get(name)
        if prop is None:
            return None
        value = prop.dt
        return value.astimezone(timezone.utc) if isinstance(value, datetime) else value

    return (str(occurrence.get("UID", "")), instant("DTSTART"), instant("RECURRENCE-ID"))


# Combined with a FREQ coarser than the part itself, BYSECOND or
# BYMINUTE *widens* a series rather than narrowing it (RFC 5545
# §3.3.10) -- FREQ=DAILY;BYMINUTE=0,15,30,45 recurs every fifteen
# minutes, exactly the density FREQ=MINUTELY already refuses, so the two
# need the identical refusal. BYHOUR is left alone: it multiplies a
# series by at most 24, which is ordinary ("medication reminder, twice
# a day") rather than pathological, and expand_instances()'s own
# MAX_EXPANDED_OCCURRENCES guard still catches that scale within a
# bounded window.
_DENSE_BY_PARTS = ("BYSECOND", "BYMINUTE")


def validate_rrule_frequency(rrule: str, *, count_exempt_at_most: int | None = None) -> None:
    """Refuse a recurrence rule dense enough to never finish expanding.

    expand_instances()'s own MAX_EXPANDED_OCCURRENCES guard cannot help
    with this: recurring-ical-events' between() materialises every
    occurrence in one call, so the walk itself -- not its result --
    already happened before that guard ever runs (see
    _bounded_between()'s own docstring). Refusing the rule's own text
    before it is ever stored or expanded is what actually bounds it, at
    the point of creation or edit for an event this application
    originates, at intake for one that arrives by mail (calendar/
    intake.py), and again here for anything already stored, since a
    stored object proves nothing about which of those paths it passed
    through -- expand_instances() calls this on every VEVENT it is about
    to walk, not only for a series this application ever validated
    itself.

    count_exempt_at_most lets a caller accept an otherwise-dense rule
    whose own COUNT bounds the series to no more than that many
    occurrences *ever*, regardless of window or distance from DTSTART --
    the library still has to walk that many, but never more, so the cost
    is the same whether FREQ is YEARLY or SECONDLY. Only expand_instances()
    passes this: a rule this application originates is refused outright
    whatever its COUNT says, since nothing it can create legitimately
    needs FREQ=SECONDLY in the first place, but a small COUNT already
    stored (a DAV-synced ten-second alarm, say) has no reason to be
    refused on read merely for naming a frequency this application would
    never have created itself.
    """
    parsed = _parse_rrule_value(rrule)
    if count_exempt_at_most is not None:
        count_values = parsed.get("COUNT")
        if count_values and int(count_values[0]) <= count_exempt_at_most:
            return
    freq_values = parsed.get("FREQ")
    freq = str(freq_values[0]).upper() if freq_values else ""
    if freq in ("SECONDLY", "MINUTELY"):
        raise ValueError(f"FREQ={freq} recurs too frequently to be usable")
    dense_part = next((part for part in _DENSE_BY_PARTS if parsed.get(part)), None)
    if dense_part is not None:
        raise ValueError(f"{dense_part} recurs too frequently to be usable")


def recurrence_id_to_datetime(recurrence_id: str) -> datetime:
    """The occurrence datetime a recurrence id names -- the exact inverse
    of _recurrence_id_value(), which is what makes the id resolvable at
    all. RFC 5545 ties every RECURRENCE-ID to the DTSTART of the
    occurrence it overrides, so this is where that exact occurrence would
    be found: used to search a window of hours around one specific
    occurrence instead of the whole series when looking one up."""
    value = vDDDTypes.from_ical(recurrence_id)
    return _to_datetime(value, not isinstance(value, datetime))


def _serialize(component: Any) -> str:
    """icalendar's to_ical()/decode() chain is untyped -- this is the one
    place that tells mypy the result is the str every function here
    promises to return."""
    return cast(str, component.to_ical().decode("utf-8"))


def _parse_calendar(data: str) -> Calendar:
    """Calendar.from_ical() is inherited from Component and its stub
    returns Component even when called on Calendar -- this is the one
    place that casts back to what every VCALENDAR parse here actually
    is."""
    return cast(Calendar, Calendar.from_ical(data))


def _set(component: Component, name: str, value: Any) -> None:
    """
    Replace a singular property with a properly-typed value.

    `component[name] = value` (dict-style) stores whatever it's given
    completely unencoded -- a raw datetime has no .to_ical() of its own,
    so a later direct .to_ical() read (or even the whole calendar's own
    serialization) renders it with Python's str() instead of the RFC 5545
    wire format. `component.add(name, value)` does encode correctly, but
    never replaces -- called twice it leaves two properties of the same
    name. This does both: drop whatever is there, then add the encoded
    replacement.
    """
    if name in component:
        del component[name]
    component.add(name, value)


# icalendar represents a single-valued property (ORGANIZER, one ATTENDEE)
# as the bare value, and a multi-valued one (several ATTENDEEs) as a list
# -- this is what normalises both shapes to a list, always. Typed Any
# rather than the vCalAddress icalendar actually returns: every caller
# only ever reads .params off the result, which a stricter type would not
# make any safer here.
def _as_list(value: Any | None) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _addr_email(addr: object) -> str:
    """The bare email from a vCalAddress/str value, stripping mailto:."""
    text = str(addr)
    if text.lower().startswith("mailto:"):
        text = text[7:]
    return text.strip()


def _addr_cn(addr: Any) -> str | None:
    params = getattr(addr, "params", None)
    if not params:
        return None
    cn = params.get("CN")
    return str(cn) if cn else None


@dataclass
class Organizer:
    email: str
    cn: str | None = None


@dataclass
class Attendee:
    email: str
    cn: str | None = None
    partstat: str = "needs-action"
    role: str = "req-participant"


@dataclass
class Reminder:
    """One VALARM:DISPLAY trigger -- exactly one of the two is set.
    offset_minutes keeps iCalendar's own sign convention (negative =
    before the start, positive = after) rather than inventing "minutes
    before"; a positive offset is a legitimate after-the-start reminder.
    at is an absolute trigger, RFC 5545's TRIGGER;VALUE=DATE-TIME."""

    offset_minutes: int | None = None
    at: datetime | None = None


@dataclass
class ParsedEvent:
    """One VEVENT component -- the master, an exception, or an expanded
    instance. dtstart/dtend/all_day/tz describe this component's own
    occurrence; recurrence_id is None on the master."""

    uid: str
    summary: str
    dtstart: datetime
    dtend: datetime
    tz: str | None
    all_day: bool
    location: str | None
    description: str | None
    status: str
    sequence: int
    organizer: Organizer | None
    attendees: list[Attendee] = field(default_factory=list)
    recurrence_id: str | None = None
    rrule: str | None = None
    is_recurring: bool = False
    is_exception: bool = False
    reminders: list[Reminder] = field(default_factory=list)
    # TRANSP absent means OPAQUE per RFC 5545 -- defaulted here rather
    # than reported as null, the same way a component with no STATUS
    # reports "confirmed" above.
    transparency: Literal["opaque", "transparent"] = "opaque"
    # The component's URL property as stored, any scheme.
    url: str | None = None


@dataclass
class ParsedInvitation:
    """A whole VCALENDAR lifted out of an email attachment -- METHOD plus
    the master component (and any exception components alongside it)."""

    method: str
    master: ParsedEvent
    exceptions: list[ParsedEvent]


def _partstat_of(addr: Any) -> str:
    params = getattr(addr, "params", None)
    raw = str(params.get("PARTSTAT", "NEEDS-ACTION")) if params else "NEEDS-ACTION"
    return raw.lower().replace("_", "-")


def _role_of(addr: Any) -> str:
    params = getattr(addr, "params", None)
    raw = str(params.get("ROLE", "REQ-PARTICIPANT")) if params else "REQ-PARTICIPANT"
    return raw.lower()


def _to_datetime(value: object, all_day: bool) -> datetime:
    """icalendar hands back a date for an all-day VEVENT, a datetime
    otherwise -- normalise to a timezone-aware datetime either way, since
    every consumer of ParsedEvent expects one."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    raise ValueError(f"Unsupported DTSTART/DTEND value: {value!r}")


def _tz_name(value: object) -> str | None:
    if isinstance(value, datetime) and value.tzinfo is not None:
        return getattr(value.tzinfo, "key", None) or str(value.tzinfo)
    return None


def _recurrence_id_value(component: Component) -> str | None:
    """
    The occurrence identifier this component names, in the one form every
    reader of it agrees on: an absolute instant in UTC ("...Z") for a
    timed occurrence, the bare day for an all-day one. None on a master.

    RECURRENCE-ID carries its zone in a TZID *parameter*, and serialising
    the property's value alone drops it -- so a zone-bound occurrence's
    identifier reads back as a floating local time and anything resolving
    it to an instant has to guess a zone. That guess is made in a
    different place from where the identifier is produced, which is the
    whole defect: the id crosses the API, a URL and a React key, and has
    to mean the same thing at every one of them. Normalising here is what
    lets recurrence_id_to_datetime() be its exact inverse.

    A floating RECURRENCE-ID -- no TZID and no "Z", which a server or an
    earlier client may have written -- is resolved against this
    component's own DTSTART zone, the zone RFC 5545 requires the two to
    share.
    """
    prop = component.get("RECURRENCE-ID")
    if prop is None:
        return None
    value = prop.dt
    if not isinstance(value, datetime):
        return cast(date, value).strftime("%Y%m%d")
    if value.tzinfo is None:
        dtstart = component.get("DTSTART")
        zone = getattr(dtstart.dt, "tzinfo", None) if dtstart is not None else None
        value = value.replace(tzinfo=zone or timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _parse_reminders(component: Component) -> list[Reminder]:
    """Every DISPLAY VALARM's own trigger, in the order stored. An
    EMAIL/AUDIO/PROCEDURE alarm -- something else's client may have
    written one -- is not one of this application's reminders and is
    never read here; _replace_display_alarms() below, its write-side
    twin, is what actually leaves it untouched."""
    reminders: list[Reminder] = []
    for alarm in component.subcomponents:
        if alarm.name != "VALARM" or str(alarm.get("ACTION", "")).upper() != "DISPLAY":
            continue
        trigger = alarm.get("TRIGGER")
        if trigger is None:
            continue
        value = trigger.dt
        if isinstance(value, timedelta):
            reminders.append(Reminder(offset_minutes=int(value.total_seconds() // 60)))
        elif isinstance(value, datetime):
            at = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
            reminders.append(Reminder(at=at))
    return reminders


def _parse_transparency(component: Component) -> Literal["opaque", "transparent"]:
    raw = str(component.get("TRANSP", "OPAQUE")).upper()
    return "transparent" if raw == "TRANSPARENT" else "opaque"


def _build_display_alarm(reminder: Reminder) -> Alarm:
    if reminder.offset_minutes is None and reminder.at is None:
        raise ValueError("Reminder needs offset_minutes or at")
    alarm = Alarm()
    alarm.add("ACTION", "DISPLAY")
    alarm.add("DESCRIPTION", "Reminder")
    if reminder.offset_minutes is not None:
        alarm.add("TRIGGER", timedelta(minutes=reminder.offset_minutes))
    else:
        assert reminder.at is not None
        alarm.add("TRIGGER", reminder.at, parameters={"VALUE": "DATE-TIME"})
    return alarm


def _replace_display_alarms(component: Component, reminders: list[Reminder]) -> None:
    """Whole-list replace of this component's own DISPLAY reminders --
    never a per-alarm patch, so there is exactly one way to end up with
    the set requested. An alarm whose ACTION is not DISPLAY is left
    exactly where it is: dropping it would be silent data loss for a
    client this application does not know about."""
    kept = [
        c for c in component.subcomponents
        if not (c.name == "VALARM" and str(c.get("ACTION", "")).upper() == "DISPLAY")
    ]
    component.subcomponents = kept + [_build_display_alarm(r) for r in reminders]


def _set_transparency(component: Component, transparency: str) -> None:
    _set(component, "TRANSP", "TRANSPARENT" if transparency == "transparent" else "OPAQUE")


def _span_values(component: Component, *, lenient: bool = False) -> tuple[Any, Any]:
    """A component's own DTSTART and end values as icalendar reads them
    (a date for an all-day one): DTEND, else DTSTART plus DURATION, else a
    day for an all-day event and no time for a timed one."""
    dtstart_prop = component.get("DTSTART")
    if dtstart_prop is None:
        if not lenient:
            raise ValueError("VEVENT has no DTSTART")
        # A REPLY commonly omits DTSTART (RFC 5546 does not require it) --
        # DTSTAMP is required on every component, and stands in.
        dtstamp_prop = component.get("DTSTAMP")
        dtstart_val: Any = (
            dtstamp_prop.dt if dtstamp_prop is not None else datetime.now(timezone.utc)
        )
    else:
        dtstart_val = dtstart_prop.dt
    all_day = not isinstance(dtstart_val, datetime)

    dtend_prop = component.get("DTEND")
    if dtend_prop is not None:
        dtend_val = dtend_prop.dt
    else:
        duration = component.get("DURATION")
        if duration is not None:
            dtend_val = dtstart_val + duration.dt
        elif all_day:
            dtend_val = dtstart_val + timedelta(days=1)
        else:
            dtend_val = dtstart_val
    return dtstart_val, dtend_val


def _parse_component(
    component: Component, *, is_recurring: bool, is_exception: bool, lenient: bool = False,
) -> ParsedEvent:
    dtstart_val, dtend_val = _span_values(component, lenient=lenient)
    all_day = not isinstance(dtstart_val, datetime)

    organizer_prop = component.get("ORGANIZER")
    organizer = (
        Organizer(email=_addr_email(organizer_prop), cn=_addr_cn(organizer_prop))
        if organizer_prop is not None
        else None
    )

    attendees = [
        Attendee(
            email=_addr_email(a), cn=_addr_cn(a),
            partstat=_partstat_of(a), role=_role_of(a),
        )
        for a in _as_list(component.get("ATTENDEE"))
    ]

    recurrence_id = _recurrence_id_value(component)

    status_raw = str(component.get("STATUS", "CONFIRMED")).lower()

    # icalendar returns a bare vRecur for one RRULE, a list for a
    # repeated property (RFC 5545 allows at most one, but real-world
    # data doesn't always) -- _as_list() normalises both, the same
    # tolerance test_two_rrule_lines_do_not_crash already proves for the
    # occurrence bound. The first is as good a representative as any.
    rrule_props = _as_list(component.get("RRULE"))
    rrule = rrule_props[0].to_ical().decode("utf-8") if rrule_props else None

    return ParsedEvent(
        uid=str(component.get("UID", "")),
        summary=str(component.get("SUMMARY", "")),
        dtstart=_to_datetime(dtstart_val, all_day),
        dtend=_to_datetime(dtend_val, all_day),
        tz=_tz_name(dtstart_val),
        all_day=all_day,
        location=str(component["LOCATION"]) if component.get("LOCATION") else None,
        description=str(component["DESCRIPTION"]) if component.get("DESCRIPTION") else None,
        status=status_raw if status_raw in ("confirmed", "tentative", "cancelled") else "confirmed",
        sequence=int(component.get("SEQUENCE", 0)),
        organizer=organizer,
        attendees=attendees,
        recurrence_id=recurrence_id,
        rrule=rrule,
        is_recurring=is_recurring,
        is_exception=is_exception,
        reminders=_parse_reminders(component),
        transparency=_parse_transparency(component),
        url=str(component["URL"]) if component.get("URL") else None,
    )


def _components(data: str) -> list[Component]:
    cal = _parse_calendar(data)
    return [c for c in cal.walk() if c.name == "VEVENT"]


def get_method(data: str) -> str | None:
    """The METHOD property of a VCALENDAR body, or None if absent."""
    cal = _parse_calendar(data)
    method = cal.get("METHOD")
    return str(method) if method is not None else None


def get_uid(data: str) -> str:
    """The UID shared by the master and every exception in this body."""
    components = _components(data)
    if not components:
        raise ValueError("VCALENDAR has no VEVENT component")
    return str(components[0].get("UID", ""))


def parse_master_and_exceptions(data: str) -> tuple[ParsedEvent, list[ParsedEvent]]:
    """The master component (no RECURRENCE-ID) and every exception
    alongside it, as stored -- never expanded."""
    return _master_and_exceptions(_components(data))


def stored_components(eq: ExpansionQuery) -> tuple[ParsedEvent, list[ParsedEvent]]:
    """parse_master_and_exceptions() over a body build_expansion_query()
    already parsed."""
    return _master_and_exceptions(eq.vevents)


def _master_and_exceptions(components: list[Component]) -> tuple[ParsedEvent, list[ParsedEvent]]:
    if not components:
        raise ValueError("VCALENDAR has no VEVENT component")
    master_component = next((c for c in components if c.get("RECURRENCE-ID") is None), None)
    if master_component is None:
        raise ValueError("VCALENDAR has no master VEVENT (every component carries RECURRENCE-ID)")
    is_recurring = bool(master_component.get("RRULE") or master_component.get("RDATE"))
    master = _parse_component(master_component, is_recurring=is_recurring, is_exception=False)
    exceptions = [
        _parse_component(c, is_recurring=is_recurring, is_exception=True)
        for c in components
        if c.get("RECURRENCE-ID") is not None
    ]
    # An exception's own component never carries RRULE -- it does not
    # recur its own series, and _get_or_clone_exception() strips it when
    # cloning one from the master. "What does this occurrence's event
    # repeat as" is a series-level question, though, so it reports the
    # master's own rule rather than the None its own component would give.
    for exception in exceptions:
        exception.rrule = master.rrule
    return master, exceptions


def parse_invitation(data: str) -> ParsedInvitation:
    """A whole invitation body: METHOD plus the master and its exceptions."""
    method = get_method(data)
    if method is None:
        raise ValueError("Invitation carries no METHOD")
    master, exceptions = parse_master_and_exceptions(data)
    return ParsedInvitation(method=method, master=master, exceptions=exceptions)


def parse_itip_message(data: str) -> ParsedInvitation:
    """
    A raw iTIP message lifted out of an email attachment -- REQUEST, REPLY
    or CANCEL, for calendar/intake.py. parse_invitation() (and
    parse_master_and_exceptions() underneath it) is for a stored resource
    and is stricter than a message on the wire is guaranteed to be: a
    REPLY commonly omits DTSTART/DTEND/SUMMARY (RFC 5546 does not require
    them), and a REQUEST or CANCEL about a single occurrence of a series
    can arrive as a lone RECURRENCE-ID component with no master alongside
    it -- something parse_master_and_exceptions cannot represent at all,
    since it requires finding one.

    Whichever component appears first becomes "master" here regardless of
    whether it carries RECURRENCE-ID -- unlike the stored-resource
    functions, this reads exactly what the message says about itself
    rather than assuming it holds a whole series.
    """
    method = get_method(data)
    if method is None:
        raise ValueError("Invitation carries no METHOD")
    components = _components(data)
    if not components:
        raise ValueError("VCALENDAR has no VEVENT component")
    is_recurring = bool(components[0].get("RRULE") or components[0].get("RDATE"))
    master = _parse_component(
        components[0], is_recurring=is_recurring,
        is_exception=components[0].get("RECURRENCE-ID") is not None, lenient=True,
    )
    exceptions = [
        _parse_component(c, is_recurring=is_recurring, is_exception=True, lenient=True)
        for c in components[1:]
    ]
    return ParsedInvitation(method=method, master=master, exceptions=exceptions)


@dataclass
class ExpansionQuery:
    """A pre-parsed VCALENDAR plus recurring-ical-events' own query object
    over it -- the two costs expand_instances() pays on every call
    regardless of the window asked for (icalendar parsing, and for a
    recurring series, building the query object), and which never change
    for an unchanged object body. calendar/expansion_cache.py is what
    actually caches this, keyed on (object id, etag); expand_from_query()
    below is then a plain between() call plus the per-window parsing that
    does depend on which occurrences came back."""

    vevents: list[Component]
    is_recurring: bool
    query: Any


def build_expansion_query(data: str) -> ExpansionQuery:
    """The parse-and-validate half of expand_instances(), split out so a
    caller expanding the same object over several windows (a month view
    re-requested, or several visible months at once) pays it once. Raises
    the same as expand_instances() for a rule too dense to expand."""
    cal = _parse_calendar(data)
    vevents = [c for c in cal.walk() if c.name == "VEVENT"]
    # Every store-time path validates the RRULE it writes, but a stored
    # object proves nothing about which path it passed through -- a row
    # from before this check existed, or one a bug in some other writer
    # let through. recurring-ical-events' own walk is what actually hangs
    # (_bounded_between()'s MAX_EXPANDED_OCCURRENCES only ever sees the
    # result of a call that already finished), so this has to run before
    # that call rather than bound it afterward.
    for component in vevents:
        for rrule_prop in _as_list(component.get("RRULE")):
            validate_rrule_frequency(
                rrule_prop.to_ical().decode("utf-8"),
                count_exempt_at_most=MAX_EXPANDED_OCCURRENCES,
            )
    is_recurring = any(c.get("RRULE") or c.get("RDATE") for c in vevents)
    return ExpansionQuery(
        vevents=vevents, is_recurring=is_recurring, query=recurring_ical_events.of(cal),
    )


def expand_from_query(
    eq: ExpansionQuery, window_start: datetime, window_end: datetime,
) -> list[ParsedEvent]:
    """The window-dependent half of expand_instances() -- everything
    build_expansion_query() above does not already cover."""
    occurrences = (
        _bounded_between(eq.query, window_start, window_end)
        if eq.is_recurring
        else eq.query.between(window_start, window_end)
    )
    return sorted(_finished(eq, occurrences), key=lambda e: e.dtstart)


def series_ends(eq: ExpansionQuery) -> bool:
    """Whether a series has a last occurrence: its master repeats by RDATE
    alone, or every RRULE it carries has a COUNT or an UNTIL."""
    master = next((c for c in eq.vevents if c.get("RECURRENCE-ID") is None), None)
    if master is None:
        return True
    rules = [r.to_ical().decode("utf-8").upper() for r in _as_list(master.get("RRULE"))]
    return all("COUNT=" in rule or "UNTIL=" in rule for rule in rules)


@dataclass(frozen=True)
class Occurrence:
    """One generated occurrence before it is read in full: its time, status
    and identifier, which is what a caller choosing among many compares,
    and read() for the whole ParsedEvent."""

    start: datetime
    end: datetime
    status: str
    recurrence_id: str | None
    _eq: ExpansionQuery = field(repr=False, compare=False)
    _component: Component = field(repr=False, compare=False)

    def read(self) -> ParsedEvent:
        """This occurrence as expand_from_query() reads one."""
        return next(_finished(self._eq, [self._component]))


def occurrences_after(eq: ExpansionQuery, earliest_end: datetime) -> Iterator[Occurrence]:
    """Every occurrence not yet ended at earliest_end, by start. Lazy, and
    cheap per occurrence until one is read: the caller stops when it has
    what it needs, and bounds how far it reads."""
    for component in eq.query.after(earliest_end):
        dtstart_val, dtend_val = _span_values(component)
        all_day = not isinstance(dtstart_val, datetime)
        status = str(component.get("STATUS", "CONFIRMED")).lower()
        yield Occurrence(
            start=_to_datetime(dtstart_val, all_day), end=_to_datetime(dtend_val, all_day),
            status=status,
            recurrence_id=_recurrence_id_value(component) if eq.is_recurring else None,
            _eq=eq, _component=component,
        )


def _finished(eq: ExpansionQuery, occurrences: Iterable[Any]) -> Iterator[ParsedEvent]:
    """Generated occurrences as ParsedEvents, each saying whether it is a
    stored exception and what its series repeats as."""
    # recurring-ical-events stamps a RECURRENCE-ID on every occurrence it
    # generates, naming the occurrence's own start -- so an occurrence
    # carrying one says nothing about whether the stored body overrides
    # it, and a plain event's single occurrence carries one too. What
    # is_exception means is that this occurrence is overridden, which the
    # stored components are the only record of.
    exception_ids = {
        _recurrence_id_value(c) for c in eq.vevents if c.get("RECURRENCE-ID") is not None
    }
    # recurring-ical-events does not carry RRULE onto the occurrences it
    # generates -- each is one instant, not itself a recurring component --
    # so it is restored from the master's own text, the same fix
    # parse_master_and_exceptions() makes for a stored exception. Without
    # it, every expanded occurrence (which is all this application's month
    # view ever returns) reports no repeat at all despite is_recurring
    # being true.
    master_rrule: str | None = None
    if eq.is_recurring:
        master_component = next((c for c in eq.vevents if c.get("RECURRENCE-ID") is None), None)
        if master_component is not None:
            master_rrule = _parse_component(
                master_component, is_recurring=True, is_exception=False,
            ).rrule
    for occ in occurrences:
        occurrence = _parse_component(
            occ, is_recurring=eq.is_recurring,
            is_exception=_recurrence_id_value(occ) in exception_ids,
        )
        if eq.is_recurring:
            occurrence.rrule = master_rrule
        else:
            # A non-recurring object has no series for its synthetic
            # RECURRENCE-ID to be naming an occurrence *of* -- get_event's
            # master-parse path already reports recurrence_id=None and
            # is_exception=False for this same object, and everything that
            # stores or looks up an RSVP reply (calendar_replies, own_reply
            # resolution) keys on exactly that. Left as recurring-ical-events
            # stamped it, a plain invitation answered from the month view
            # stores its reply under an occurrence id the single-event view
            # never asks for, and own_reply never resolves there.
            occurrence.recurrence_id = None
            occurrence.is_exception = False
        yield occurrence


def expand_instances(data: str, window_start: datetime, window_end: datetime) -> list[ParsedEvent]:
    """
    Every occurrence between window_start and window_end, master and
    recurring alike -- recurring-ical-events resolves RRULE/RDATE/EXDATE
    and applies stored exceptions by RECURRENCE-ID itself, so a modified
    occurrence in the returned list already carries its exception's own
    fields (a moved time, a different summary) rather than the series
    default.

    Args:
        data: The whole VCALENDAR body (one UID)
        window_start: Inclusive start of the date range
        window_end: Exclusive end of the date range

    Returns:
        One ParsedEvent per occurrence in range, dtstart-ordered

    Raises:
        TooManyOccurrencesError: the series actually produced more than
            MAX_EXPANDED_OCCURRENCES occurrences in this window -- see
            _bounded_between().
        ValueError: a stored RRULE is too dense to expand safely -- see
            validate_rrule_frequency().
    """
    return expand_from_query(build_expansion_query(data), window_start, window_end)


def find_occurrence(data: str, recurrence_id: str) -> ParsedEvent | None:
    """
    One occurrence of a series as it reads now: the stored exception at
    recurrence_id, else the occurrence the series itself computes there,
    else None (no such occurrence, or an id that names no time).

    RECURRENCE-ID is the occurrence's own original DTSTART (RFC 5545), so
    a one-day window from that moment is where it would be, without
    expanding the whole series to look for it.
    """
    _, exceptions = parse_master_and_exceptions(data)
    stored = next((e for e in exceptions if e.recurrence_id == recurrence_id), None)
    if stored is not None:
        return stored
    try:
        target = recurrence_id_to_datetime(recurrence_id)
        candidates = expand_instances(data, target, target + timedelta(days=1))
    except (ValueError, TypeError):
        return None
    return next((c for c in candidates if c.recurrence_id == recurrence_id), None)


def _as_guests_see_it(event: ParsedEvent) -> ParsedEvent:
    """An event without what is only its holder's own: their reminders,
    Busy/Free and SEQUENCE (which follows from a change, never is one),
    and whether the occurrence is stored as an exception."""
    return replace(
        event, reminders=[], transparency="opaque", sequence=0, is_exception=False,
    )


def changed_for_guests(before: str, after: str, recurrence_id: str | None = None) -> bool:
    """
    Whether an edit changed anything the event's guests see: its time,
    title, place, notes, repeat rule, link, status or guest list. A change
    of only reminders or Busy/Free is the holder's own and owes nobody an
    update; moving the event to another calendar does not touch its body
    at all.

    recurrence_id names the one occurrence a scope="this" edit touched --
    compared as it reads before and after, so a first edit of one
    occurrence (which stores an exception the series did not have) counts
    only what it actually changed. None compares the master and every
    stored exception.
    """
    if recurrence_id is not None:
        old = find_occurrence(before, recurrence_id)
        new = find_occurrence(after, recurrence_id)
        if old is None or new is None:
            return old is not new
        return _as_guests_see_it(old) != _as_guests_see_it(new)
    old_master, old_exceptions = parse_master_and_exceptions(before)
    new_master, new_exceptions = parse_master_and_exceptions(after)
    return _as_guests_see_it(old_master) != _as_guests_see_it(new_master) or (
        {e.recurrence_id: _as_guests_see_it(e) for e in old_exceptions}
        != {e.recurrence_id: _as_guests_see_it(e) for e in new_exceptions}
    )


def guest_addresses(data: str) -> list[str]:
    """The master's attendee addresses, in stored order -- who a mail
    about the whole event goes to."""
    master, _ = parse_master_and_exceptions(data)
    return [a.email for a in master.attendees]


def set_attendees(
    data: str,
    attendees: list[tuple[str, str | None]],
    *,
    organizer_email: str | None,
    organizer_cn: str | None = None,
) -> str:
    """
    Make the guest list exactly `attendees` ((email, cn) pairs), on the
    master and on every stored exception. A guest who stays keeps their
    own line -- answer, role, every parameter -- untouched; an added one
    gets the line build_new_event() writes (needs-action, RSVP,
    SCHEDULE-AGENT=CLIENT); a removed one is dropped. Addresses compare
    case-insensitively.

    An event that gains its first guest gets organizer_email as ORGANIZER;
    one left with none loses its ORGANIZER, as an event built without
    guests has none.

    Raises:
        ValueError: guests are given for an event without an ORGANIZER and
            organizer_email is None
    """
    wanted: dict[str, tuple[str, str | None]] = {}
    for email, cn in attendees:
        wanted.setdefault(email.strip().lower(), (email.strip(), cn))
    cal = _parse_calendar(data)
    for component in cal.walk():
        if component.name != "VEVENT":
            continue
        kept: list[Any] = []
        held: set[str] = set()
        for attendee in _as_list(component.get("ATTENDEE")):
            key = _addr_email(attendee).lower()
            if key in wanted and key not in held:
                kept.append(attendee)
                held.add(key)
        for key, (email, cn) in wanted.items():
            if key in held:
                continue
            added = vCalAddress(f"mailto:{email}")
            added.params["ROLE"] = vText("REQ-PARTICIPANT")
            added.params["PARTSTAT"] = vText("NEEDS-ACTION")
            added.params["RSVP"] = vText("TRUE")
            added.params["SCHEDULE-AGENT"] = vText("CLIENT")
            if cn:
                added.params["CN"] = vText(cn)
            kept.append(added)
        if "ATTENDEE" in component:
            del component["ATTENDEE"]
        for attendee in kept:
            component.add("ATTENDEE", attendee, encode=False)
        if not kept:
            if "ORGANIZER" in component:
                del component["ORGANIZER"]
        elif component.get("ORGANIZER") is None:
            if not organizer_email:
                raise ValueError("An event with attendees needs an organizer")
            organizer = vCalAddress(f"mailto:{organizer_email}")
            if organizer_cn:
                organizer.params["CN"] = vText(organizer_cn)
            component["ORGANIZER"] = organizer
    return _serialize(cal)


def advance_sequence(data: str, recurrence_id: str | None = None) -> str:
    """Advance SEQUENCE on the master, or on the stored exception at
    recurrence_id -- the organizer's version of what guests were told.
    See replace_master_fields() for when it may advance at all."""
    cal = _parse_calendar(data)
    target = _find_component(cal, recurrence_id)
    _set(target, "SEQUENCE", int(target.get("SEQUENCE", 0)) + 1)
    return _serialize(cal)


def remove_exception(data: str, recurrence_id: str, *, bump_sequence: bool) -> str:
    """
    Drop the stored exception at recurrence_id, so that occurrence follows
    its series again -- everything the exception held goes with it (a
    moved time, a title, its own reminders, its own answers, a
    cancellation).

    With bump_sequence, the master's SEQUENCE moves past both its own and
    the dropped exception's, so a guest's client takes the series sent
    afterwards as newer than the exception it holds. See
    replace_master_fields() for when it may advance at all.

    Raises:
        ValueError: no exception is stored at recurrence_id
    """
    cal = _parse_calendar(data)
    dropped = next(
        (
            c for c in cal.subcomponents
            if c.name == "VEVENT" and _recurrence_id_value(c) == recurrence_id
        ),
        None,
    )
    if dropped is None:
        raise ValueError(f"No VEVENT with RECURRENCE-ID={recurrence_id}")
    cal.subcomponents = [c for c in cal.subcomponents if c is not dropped]
    if bump_sequence:
        master = _find_component(cal, None)
        highest = max(int(master.get("SEQUENCE", 0)), int(dropped.get("SEQUENCE", 0)))
        _set(master, "SEQUENCE", highest + 1)
    return _serialize(cal)


def strip_method(data: str) -> str:
    """Remove METHOD -- a calendar object stored on a server must not
    carry it (Nextcloud refuses it with 415; see the contract's "Do not
    store METHOD")."""
    cal = _parse_calendar(data)
    if "METHOD" in cal:
        del cal["METHOD"]
    return _serialize(cal)


def with_method(data: str, method: str) -> str:
    """The inverse of strip_method() -- for the .ics attachment mailed
    alongside a REQUEST/CANCEL, which does need METHOD, unlike the copy
    this application stores."""
    cal = _parse_calendar(data)
    _set(cal, "METHOD", method)
    return _serialize(cal)


def set_schedule_agent_client_on_organizer(data: str) -> str:
    """Silence a server's own scheduling engine when we hold an
    invitation as an attendee: the ORGANIZER line carries
    SCHEDULE-AGENT=CLIENT, so the server never tries to relay our
    PARTSTAT changes itself -- MailVerdict sends the REPLY."""
    cal = _parse_calendar(data)
    for component in cal.walk():
        if component.name != "VEVENT":
            continue
        organizer = component.get("ORGANIZER")
        if organizer is not None:
            organizer.params["SCHEDULE-AGENT"] = "CLIENT"
    return _serialize(cal)


def set_schedule_agent_client_on_attendees(data: str) -> str:
    """The organizer-side counterpart: every ATTENDEE carries
    SCHEDULE-AGENT=CLIENT, so the server never emails invitations or
    cancellations itself -- MailVerdict sends the REQUEST/CANCEL."""
    cal = _parse_calendar(data)
    for component in cal.walk():
        if component.name != "VEVENT":
            continue
        for attendee in _as_list(component.get("ATTENDEE")):
            attendee.params["SCHEDULE-AGENT"] = "CLIENT"
    return _serialize(cal)


def resolve_zone(tz: str) -> ZoneInfo:
    """
    The named IANA zone, or a ValueError every caller surfaces as its own
    400 -- _bind_to_zone below and calendar_events.py's month-window
    parsing both need the identical answer to "is this a real zone name",
    not two copies of the same lookup.

    Raises:
        ValueError: tz is not a recognised IANA zone name
    """
    try:
        return ZoneInfo(tz)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown timezone: {tz!r}") from exc


def _bind_to_zone(dtstart: datetime, dtend: datetime, tz: str) -> tuple[datetime, datetime]:
    """
    Reattach dtstart/dtend to the named IANA zone, keeping their wall-clock
    reading -- the same thing a CalDAV `DTSTART;TZID=<tz>:<local time>`
    property means: a floating local time, resolved against that zone,
    not the fixed UTC offset the caller's ISO string happened to carry.

    Args:
        dtstart: Start time, any tzinfo (its offset is discarded, not its
            year/month/day/hour/minute/second)
        dtend: End time, same treatment
        tz: An IANA zone name, e.g. "Europe/Berlin"

    Returns:
        (dtstart, dtend) reattached to ZoneInfo(tz)

    Raises:
        ValueError: tz is not a recognised IANA zone name
    """
    zone = resolve_zone(tz)
    return dtstart.replace(tzinfo=zone), dtend.replace(tzinfo=zone)


def build_new_event(
    *,
    summary: str,
    dtstart: datetime,
    dtend: datetime,
    all_day: bool = False,
    location: str | None = None,
    description: str | None = None,
    rrule: str | None = None,
    tz: str | None = None,
    organizer_email: str | None = None,
    organizer_cn: str | None = None,
    attendees: list[tuple[str, str | None]] | None = None,
    reminders: list[Reminder] | None = None,
    transparency: str | None = None,
    uid: str | None = None,
    url: str | None = None,
) -> str:
    """
    Build a fresh VCALENDAR body for an event this application originates.

    Args:
        summary: Event title
        dtstart: Start time (or date-only day, given as midnight UTC, when all_day)
        dtend: End time (exclusive for all-day)
        all_day: Whether DTSTART/DTEND are dates rather than datetimes
        location: Location text
        description: Description text
        rrule: A raw RRULE value (e.g. "FREQ=WEEKLY;BYDAY=MO"), or None
        tz: An IANA zone name (e.g. "Europe/Berlin") to bind DTSTART/DTEND
            to, so the stored object carries a named-zone TZID rather
            than only a fixed UTC offset -- correct across a DST change a
            fixed offset is not. dtstart/dtend's own wall-clock reading
            is kept; only the zone they resolve against changes. Not
            valid with all_day, which has no time-of-day to bind
        organizer_email: This calendar's identity, if attendees are given
        organizer_cn: Display name for the organizer
        attendees: (email, cn) pairs; SCHEDULE-AGENT=CLIENT is set on each
            so the server never sends its own invitations
        reminders: DISPLAY alarms to write; None or empty means none
        transparency: "opaque" or "transparent"; None leaves TRANSP unset,
            which RFC 5545 already defines as OPAQUE
        uid: The event's UID; a fresh one is generated when None
        url: The event's own link (the URL property), or None for none

    Returns:
        A new VCALENDAR body, with the given UID or a freshly generated one

    Raises:
        ValueError: tz is given with all_day, or is not a recognised
            IANA zone name; or dtend does not come after dtstart
    """
    if tz is not None:
        if all_day:
            raise ValueError("tz cannot be given for an all-day event")
        dtstart, dtend = _bind_to_zone(dtstart, dtend, tz)

    # A CalDAV server accepts an inverted range without complaint, and
    # every range query the API's own month view issues then excludes it
    # -- it asks what overlaps a window, and an inverted event overlaps
    # nothing. The object would exist on the server forever with no
    # route back to it from this application, so this is the one place
    # that must refuse it rather than merely warn.
    if dtend <= dtstart:
        raise ValueError("dtend must be after dtstart")

    cal = Calendar()
    cal.add("VERSION", "2.0")
    cal.add("PRODID", "-//MailVerdict//Calendar//EN")

    if tz is not None:
        # RFC 5545 requires the VTIMEZONE definition to travel in the same
        # object as any TZID that references it -- without it, the object
        # is malformed for every recipient but this application, which
        # resolves the TZID against its own zone data regardless.
        # dtstart.tzinfo is the ZoneInfo _bind_to_zone just attached above.
        cal.add_component(Timezone.from_tzinfo(cast(tzinfo, dtstart.tzinfo), tzid=tz))

    event = Event()
    event.add("UID", uid or str(uuid.uuid4()))
    event.add("DTSTAMP", datetime.now(timezone.utc))
    event.add("SUMMARY", summary)
    event.add("DTSTART", dtstart.date() if all_day else dtstart)
    event.add("DTEND", dtend.date() if all_day else dtend)
    event.add("SEQUENCE", 0)
    if location:
        event.add("LOCATION", location)
    if description:
        event.add("DESCRIPTION", description)
    if rrule:
        validate_rrule_frequency(rrule)
        event.add("RRULE", _parse_rrule_value(rrule))
    if transparency is not None:
        _set_transparency(event, transparency)
    if url:
        event.add("URL", url)
    for reminder in reminders or []:
        event.add_component(_build_display_alarm(reminder))

    if attendees:
        if not organizer_email:
            raise ValueError("An event with attendees needs an organizer")
        organizer = vCalAddress(f"mailto:{organizer_email}")
        if organizer_cn:
            organizer.params["CN"] = vText(organizer_cn)
        event["ORGANIZER"] = organizer
        for email, cn in attendees:
            attendee = vCalAddress(f"mailto:{email}")
            attendee.params["ROLE"] = vText("REQ-PARTICIPANT")
            attendee.params["PARTSTAT"] = vText("NEEDS-ACTION")
            attendee.params["RSVP"] = vText("TRUE")
            attendee.params["SCHEDULE-AGENT"] = vText("CLIENT")
            if cn:
                attendee.params["CN"] = vText(cn)
            event.add("ATTENDEE", attendee, encode=False)

    cal.add_component(event)
    return _serialize(cal)


def _parse_rrule_value(rrule: str) -> dict[str, Any]:
    """RRULE as icalendar's `vRecur.from_ical` expects: a
    "FREQ=WEEKLY;BYDAY=MO" string, not the "RRULE:" prefix."""
    from icalendar import vRecur

    return cast(dict[str, Any], vRecur.from_ical(rrule))


def _property_zone(component: Component, name: str) -> tzinfo | None:
    """The zone a date-time property resolves against, or None for an
    all-day date, a floating time, or a property that is not there."""
    prop = component.get(name)
    return getattr(prop.dt, "tzinfo", None) if prop is not None else None


def _in_existing_zone(component: Component, name: str, value: datetime) -> datetime:
    """
    The same instant, expressed in the zone the property being replaced
    already resolves against.

    An edit carries dtstart/dtend as instants -- an ISO string with an
    offset is all a caller has to send -- and writing one verbatim
    replaces a named zone with whatever that offset happened to be:
    `DTSTART;TZID=Europe/Berlin:...` becomes a bare UTC stamp, or an
    invented `TZID="UTC+02:00"` the object defines no VTIMEZONE for. On a
    single event that is only a lost label, since the instant is the same
    either way. A recurring series resolves every later occurrence
    against that zone, so an offset-anchored RRULE holds its offset and
    moves its wall clock by an hour the moment daylight saving changes --
    a weekly 09:00 meeting becomes 08:00 in November.

    The zone comes from the property being replaced, falling back to
    DTSTART's, which is the series' own zone and the one the object's
    VTIMEZONE defines. With nothing to fall back to the value is written
    as it came.
    """
    zone = _property_zone(component, name) or _property_zone(component, "DTSTART")
    return value.astimezone(zone) if zone is not None else value


def _apply_field_overrides(
    component: Component,
    *,
    summary: str | None,
    dtstart: datetime | None,
    dtend: datetime | None,
    all_day: bool | None,
    location: str | None,
    description: str | None,
    rrule: str | None,
    bump_sequence: bool,
    reminders: list[Reminder] | None = None,
    transparency: str | None = None,
    url: str | None = None,
) -> None:
    """Mutate one VEVENT component in place -- fields left as None are
    unchanged. Shared by replace_master_fields() (scope="all") and
    edit_occurrence() (scope="this"). reminders is a whole-list replace,
    never a per-alarm patch -- see _replace_display_alarms(). url "" removes
    the link."""
    if summary is not None:
        _set(component, "SUMMARY", summary)
    if dtstart is not None:
        is_all_day = all_day if all_day is not None else not isinstance(
            component.get("DTSTART").dt, datetime,
        )
        _set(
            component, "DTSTART",
            dtstart.date() if is_all_day else _in_existing_zone(component, "DTSTART", dtstart),
        )
    if dtend is not None:
        is_all_day = all_day if all_day is not None else not isinstance(
            component.get("DTSTART").dt, datetime,
        )
        _set(
            component, "DTEND",
            dtend.date() if is_all_day else _in_existing_zone(component, "DTEND", dtend),
        )
    if dtstart is not None or dtend is not None:
        # Checked after both fields above are applied, so moving only one
        # of the two into an inversion against the other's existing value
        # is caught too -- same reasoning as build_new_event's own check,
        # and the same consequence: an inverted event overlaps nothing a
        # range query asks for, so it would be unreachable the moment
        # this write lands.
        dtstart_prop = component.get("DTSTART")
        dtend_prop = component.get("DTEND")
        if dtstart_prop is not None and dtend_prop is not None:
            start_value, end_value = dtstart_prop.dt, dtend_prop.dt
            same_shape = isinstance(start_value, datetime) == isinstance(end_value, datetime)
            if same_shape and end_value <= start_value:
                raise ValueError("dtend must be after dtstart")
    if location is not None:
        _set(component, "LOCATION", location)
    if description is not None:
        _set(component, "DESCRIPTION", description)
    if rrule is not None:
        if "RRULE" in component:
            del component["RRULE"]
        if rrule:
            validate_rrule_frequency(rrule)
            component.add("RRULE", _parse_rrule_value(rrule))
    if reminders is not None:
        _replace_display_alarms(component, reminders)
    if transparency is not None:
        _set_transparency(component, transparency)
    if url is not None:
        if "URL" in component:
            del component["URL"]
        if url:
            component.add("URL", url)
    if bump_sequence:
        _set(component, "SEQUENCE", int(component.get("SEQUENCE", 0)) + 1)


def replace_master_fields(
    data: str,
    *,
    summary: str | None = None,
    dtstart: datetime | None = None,
    dtend: datetime | None = None,
    all_day: bool | None = None,
    location: str | None = None,
    description: str | None = None,
    rrule: str | None = None,
    bump_sequence: bool = True,
    reminders: list[Reminder] | None = None,
    transparency: str | None = None,
    url: str | None = None,
) -> str:
    """
    Edit the master VEVENT in place -- scope="all" on a recurring series,
    or the only edit path for a non-recurring event. Fields left as None
    are unchanged. reminders is a whole-list replace of this component's
    own DISPLAY alarms; an EMAIL/AUDIO/PROCEDURE alarm is preserved
    regardless.

    SEQUENCE is the ORGANIZER's own version counter (RFC 5545) --
    bump_sequence defaults to True for a caller that already knows this
    calendar organizes the event, and must be passed False otherwise:
    advancing SEQUENCE on an event held only as an attendee makes the
    next genuine update from the real organizer look stale by comparison
    to calendar/intake.py's own staleness check, and lose silently.
    """
    cal = _parse_calendar(data)
    master = next(
        (c for c in cal.walk() if c.name == "VEVENT" and c.get("RECURRENCE-ID") is None), None,
    )
    if master is None:
        raise ValueError("VCALENDAR has no master VEVENT")

    _apply_field_overrides(
        master, summary=summary, dtstart=dtstart, dtend=dtend, all_day=all_day,
        location=location, description=description, rrule=rrule, bump_sequence=bump_sequence,
        reminders=reminders, transparency=transparency, url=url,
    )
    return _serialize(cal)


def _recurrence_id_property(master: Component, recurrence_id: str) -> date | datetime:
    """The RECURRENCE-ID value to write for a recurrence id, in the zone
    RFC 5545 requires it to share with the series' own DTSTART -- so a
    Europe/Berlin series gets `RECURRENCE-ID;TZID=Europe/Berlin:...`
    rather than the bare local time that names no instant at all, or a
    UTC stamp other clients would have to convert back. The inverse of
    _recurrence_id_value(), which reads whichever shape it finds."""
    value = vDDDTypes.from_ical(recurrence_id)
    if not isinstance(value, datetime):
        return cast(date, value)
    dtstart = master.get("DTSTART")
    zone = getattr(dtstart.dt, "tzinfo", None) if dtstart is not None else None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(zone) if zone is not None else value


def _get_or_clone_exception(cal: Calendar, recurrence_id: str) -> Component:
    """
    The exception component at recurrence_id, creating it first if the
    series has none there yet -- the common case, since a occurrence a
    caller names almost always came from expand_instances() rather than
    from a component actually stored in `data`. Cloned from the master,
    with RRULE, RDATE and EXDATE dropped (an exception does not recur its
    own series) and RECURRENCE-ID set to the occurrence actually named --
    never the master's own DTSTART, which is the series' first occurrence
    and would silently misfile every later one. DTSTART is that
    occurrence's start too, and DTEND keeps the master's length, so an
    edit naming no time leaves the occurrence where it was.
    """
    existing = next(
        (c for c in cal.walk() if c.name == "VEVENT" and _recurrence_id_value(c) == recurrence_id),
        None,
    )
    if existing is not None:
        return existing

    master = next(
        (c for c in cal.walk() if c.name == "VEVENT" and c.get("RECURRENCE-ID") is None), None,
    )
    if master is None:
        raise ValueError("VCALENDAR has no master VEVENT")
    exception = deepcopy(master)
    for name in ("RRULE", "RDATE", "EXDATE"):
        if name in exception:
            del exception[name]
    occurrence_start = _recurrence_id_property(master, recurrence_id)
    _set(exception, "RECURRENCE-ID", occurrence_start)
    master_start = master.get("DTSTART")
    master_end = master.get("DTEND")
    _set(exception, "DTSTART", occurrence_start)
    if master_start is not None and master_end is not None:
        _set(exception, "DTEND", occurrence_start + (master_end.dt - master_start.dt))
    cal.add_component(exception)
    return exception


def edit_occurrence(
    data: str,
    recurrence_id: str,
    *,
    summary: str | None = None,
    dtstart: datetime | None = None,
    dtend: datetime | None = None,
    all_day: bool | None = None,
    location: str | None = None,
    description: str | None = None,
    bump_sequence: bool = True,
    reminders: list[Reminder] | None = None,
    transparency: str | None = None,
    url: str | None = None,
) -> str:
    """
    scope="this": edit one occurrence of a series without touching the
    others. Updates the existing exception at recurrence_id if there is
    one, otherwise clones the master as a new exception carrying the
    overrides -- reminders and transparency included, via the same
    deepcopy _get_or_clone_exception() already does, so a per-occurrence
    override starts from the master's own reminders rather than none at
    all. See replace_master_fields() for what bump_sequence gates and why
    it must be False for anything held only as an attendee.
    """
    cal = _parse_calendar(data)
    target = _get_or_clone_exception(cal, recurrence_id)
    _apply_field_overrides(
        target, summary=summary, dtstart=dtstart, dtend=dtend, all_day=all_day,
        location=location, description=description, rrule=None, bump_sequence=bump_sequence,
        reminders=reminders, transparency=transparency, url=url,
    )
    return _serialize(cal)


def set_partstat(
    data: str, attendee_email: str, partstat: str, *, recurrence_id: str | None = None,
) -> str:
    """
    Update one attendee's PARTSTAT on the master (recurrence_id=None) or
    on the exception matching recurrence_id -- responding to an
    invitation.
    """
    cal = _parse_calendar(data)
    target = _find_component(cal, recurrence_id)
    attendee_lower = attendee_email.lower()
    found = False
    for attendee in _as_list(target.get("ATTENDEE")):
        if _addr_email(attendee).lower() == attendee_lower:
            attendee.params["PARTSTAT"] = partstat.upper()
            found = True
    if not found:
        raise ValueError(f"{attendee_email} is not an attendee of this event")
    return _serialize(cal)


def _find_component(cal: Calendar, recurrence_id: str | None) -> Component:
    for component in cal.walk():
        if component.name != "VEVENT":
            continue
        if _recurrence_id_value(component) == recurrence_id:
            return component
    raise ValueError(
        "No matching VEVENT" if recurrence_id is None
        else f"No VEVENT with RECURRENCE-ID={recurrence_id}"
    )


def mark_cancelled(
    data: str, *, recurrence_id: str | None = None, bump_sequence: bool = True,
) -> str:
    """Set STATUS:CANCELLED on the whole series (recurrence_id=None) or
    on one occurrence -- the event stays visible, cancelled, until the
    user removes it (the intake design's CANCEL handling). Cancelling one
    occurrence of a series that has no stored exception there yet clones
    the master as a cancelled exception, the same as edit_occurrence().
    See replace_master_fields() for what bump_sequence gates."""
    cal = _parse_calendar(data)
    target = (
        _get_or_clone_exception(cal, recurrence_id)
        if recurrence_id is not None
        else _find_component(cal, None)
    )
    _set(target, "STATUS", "CANCELLED")
    if bump_sequence:
        _set(target, "SEQUENCE", int(target.get("SEQUENCE", 0)) + 1)
    return _serialize(cal)


def merge_exception(existing_data: str, exception_data: str, recurrence_id: str) -> str:
    """
    Merge an incoming RECURRENCE-ID component into an already-held
    series, replacing an existing exception with the same RECURRENCE-ID.
    """
    existing = _parse_calendar(existing_data)
    incoming = _parse_calendar(exception_data)
    incoming_component = next(
        (c for c in incoming.walk() if c.name == "VEVENT"), None,
    )
    if incoming_component is None:
        raise ValueError("Incoming body has no VEVENT to merge")

    # Rebuild rather than mutate in place: icalendar's Calendar has no
    # remove-component-by-identity, only subcomponents list surgery.
    existing.subcomponents = [
        c for c in existing.subcomponents
        if not (c.name == "VEVENT" and _recurrence_id_value(c) == recurrence_id)
    ]
    existing.add_component(incoming_component)
    return _serialize(existing)


def replace_exception_partstat_or_add(
    existing_data: str, attendee_email: str, partstat: str, recurrence_id: str,
) -> str:
    """REPLY intake for one occurrence of a series: update the exception's
    PARTSTAT if one already exists for recurrence_id, otherwise clone the
    master as a new exception carrying the updated PARTSTAT."""
    cal = _parse_calendar(existing_data)
    exception = _get_or_clone_exception(cal, recurrence_id)
    for attendee in _as_list(exception.get("ATTENDEE")):
        if _addr_email(attendee).lower() == attendee_email.lower():
            attendee.params["PARTSTAT"] = partstat.upper()
    return _serialize(cal)


def build_reply_ics(
    data: str, *, attendee_email: str, partstat: str,
    comment: str | None = None, recurrence_id: str | None = None,
) -> str:
    """
    Build a METHOD:REPLY VCALENDAR: only the ORGANIZER and this one
    ATTENDEE, sent over the identity's own outbox rather than left to the
    server's scheduling engine (which is silenced by
    SCHEDULE-AGENT=CLIENT on every object this application stores).
    """
    source = _parse_calendar(data)
    component = _find_component(source, recurrence_id)
    organizer_prop = component.get("ORGANIZER")
    if organizer_prop is None:
        raise ValueError("Event has no ORGANIZER to reply to")

    reply = Calendar()
    reply.add("VERSION", "2.0")
    reply.add("PRODID", "-//MailVerdict//Calendar//EN")
    reply.add("METHOD", "REPLY")

    event = Event()
    event.add("UID", component.get("UID"))
    event.add("DTSTAMP", datetime.now(timezone.utc))
    event.add("SEQUENCE", component.get("SEQUENCE", 0))
    if recurrence_id is not None:
        event["RECURRENCE-ID"] = component.get("RECURRENCE-ID")
    event["ORGANIZER"] = organizer_prop

    attendee = vCalAddress(f"mailto:{attendee_email}")
    attendee.params["PARTSTAT"] = vText(partstat.upper())
    if comment:
        event.add("COMMENT", comment)
    event.add("ATTENDEE", attendee, encode=False)

    reply.add_component(event)
    return _serialize(reply)
