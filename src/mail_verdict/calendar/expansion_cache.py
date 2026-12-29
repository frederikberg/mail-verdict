"""
A bounded, process-local cache in front of ical.py's expand_instances() --
the same VEVENT body gets re-parsed and re-walked on every month request
that touches it, regardless of whether anything about the object changed
between requests, and 85% of a month view's own CPU cost is exactly this
repeated work over the same handful of recurring series.

Keyed on the object and its body (dav_objects.id and a hash of data,
[, window]) rather than invalidated on write: a changed body simply gets a
different key, so a missed invalidation costs memory, never a stale
answer. Not on the etag: an edit this application writes keeps the row's
old etag until the server has taken the new body (PostIMAP's contract:
the write is conditional on the etag the row holds), so the same etag
names two bodies for as long as that takes -- indefinitely, while the
server is unreachable.

Two levels, matching what actually costs time:
  - the parsed Calendar plus recurring-ical-events' own query object
    (ical.ExpansionQuery) -- icalendar parsing, paid once per object
    however many windows it is later asked about;
  - the expanded occurrence list for one exact window -- a revisited
    month becomes a dict lookup.

Thread-safe: _expand_all_sync (calendar_events.py) runs on a worker
thread, and several requests' worker threads can reach this
concurrently.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections import OrderedDict
from datetime import datetime
from typing import TypeVar

from mail_verdict.calendar import ical
from mail_verdict.seal.keys import when_locked

logger = logging.getLogger(__name__)

# The whole seeded corpus this was measured against (~700 KB of iCalendar
# text across ~1250 objects) fits in a few tens of megabytes parsed --
# these ceilings are generous against that, not a promise about a much
# larger real account, which is the thing to measure before raising them.
_MAX_QUERY_ENTRIES = 4096
_MAX_EXPANSION_ENTRIES = 16384

_K = TypeVar("_K")
_V = TypeVar("_V")


class LruCache(dict[_K, _V]):
    """The stdlib has no bounded ordered dict of its own -- OrderedDict
    plus a max-size eviction on insert is the whole of what LRU means
    here, so this stays over subclassing something heavier."""

    def __init__(self, max_entries: int) -> None:
        super().__init__()
        self._order: OrderedDict[_K, None] = OrderedDict()
        self._max_entries = max_entries

    def get_hit(self, key: _K) -> _V | None:
        if key not in self:
            return None
        self._order.move_to_end(key)
        return self[key]

    def put(self, key: _K, value: _V) -> None:
        self[key] = value
        self._order[key] = None
        self._order.move_to_end(key)
        while len(self) > self._max_entries:
            oldest, _ = self._order.popitem(last=False)
            del self[oldest]

    def forget(self) -> None:
        """Drop everything."""
        self.clear()
        self._order.clear()


_QueryEntry = tuple[ical.ExpansionQuery, threading.Lock]

# Paired with the query object it guards, in the same cache entry, rather
# than in a separate dict keyed the same way: expand_from_query() mutates
# internal series state on ExpansionQuery, and recurring_ical_events makes
# no thread-safety promise about that -- two of the four worker threads
# calling it on the same query object at once (a cache hit on the query,
# a miss on this exact window, from two concurrent month requests) is
# reachable and would otherwise race. Keeping the lock in the same entry
# as the query means an eviction removes both together, so there is never
# a live query object whose lock has already been evicted out from under
# it -- a separate parallel dict of locks could not promise that.
_query_cache: LruCache[tuple[uuid.UUID, int], _QueryEntry] = LruCache(_MAX_QUERY_ENTRIES)
_expansion_cache: LruCache[
    tuple[uuid.UUID, int, datetime, datetime], list[ical.ParsedEvent]
] = LruCache(_MAX_EXPANSION_ENTRIES)
_lock = threading.Lock()


def _forget(_user_id: uuid.UUID) -> None:
    with _lock:
        _query_cache.forget()
        _expansion_cache.forget()


# Kept events are opened content: nobody's outlives their keys.
when_locked(_forget)

_hits = 0
_misses = 0


def occurrences_for(
    object_id: uuid.UUID, data: str, window_start: datetime, window_end: datetime,
) -> list[ical.ParsedEvent]:
    """expand_instances(), cached by (object_id, body[, window])."""
    global _hits, _misses
    expansion_key = (object_id, hash(data), window_start, window_end)
    with _lock:
        cached = _expansion_cache.get_hit(expansion_key)
        if cached is not None:
            _hits += 1
        else:
            _misses += 1
        hits, misses = _hits, _misses
    _log_rate(hits, misses)
    if cached is not None:
        return cached

    query, query_lock = query_for(object_id, data)

    # Global _lock is not held here: expand_from_query's own between()
    # walk is the expensive half of this call, and holding a lock every
    # other object's request also needs would serialize the 4-worker
    # pool down to one. query_lock only ever contends with another
    # request for this exact object and body.
    with query_lock:
        result = ical.expand_from_query(query, window_start, window_end)
    with _lock:
        _expansion_cache.put(expansion_key, result)
    return result


def query_for(object_id: uuid.UUID, data: str) -> tuple[ical.ExpansionQuery, threading.Lock]:
    """build_expansion_query(), cached by (object_id, body), with the lock
    a caller holds while it walks the query's occurrences."""
    query_key = (object_id, hash(data))
    with _lock:
        entry = _query_cache.get_hit(query_key)
    if entry is None:
        entry = (ical.build_expansion_query(data), threading.Lock())
        with _lock:
            _query_cache.put(query_key, entry)
    return entry


def _log_rate(hits: int, misses: int) -> None:
    total = hits + misses
    # Every 500th call rather than every call -- frequent enough to
    # watch the rate settle in as a real account's month views revisit
    # the same objects, cheap enough not to be its own cost.
    if total % 500 == 0:
        logger.info(
            "Calendar expansion cache hit rate",
            extra={"hits": hits, "misses": misses, "hit_rate": hits / total if total else 0.0},
        )
