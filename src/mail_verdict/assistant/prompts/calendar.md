# Calendar

`list_calendars` gives each calendar's id and name, whether it can be written to, and whether it
can send invitations. Match calendars by name and never guess an id. Which calendar is the person's
main one, which belong to others, and which must never be written to is in their notes; where
nothing says, use the calendar they name, or ask. A read-only calendar cannot be written to.

## Reading

- `list_events` with `month` as `YYYY-MM`, optionally `calendar_ids`: every instance in that
  month, repeating series expanded. There is no search: list the months in question and look
  through them.
- The month window is UTC. An event in the first or last hours of a local day near a month's edge
  can sit in the neighbouring month; list both when it matters.
- `get_event`: one event with guests, reminders and description. Times come back in the event's
  own zone; convert them to the person's before saying them.

## Adding

`create_event` with `calendar_id`, `summary`, `start`, and optionally `end`, `location`,
`description`, `rrule`, `guests`, `reminders`, `transparency`.

- All-day: bare dates, `all_day` true, and `end` is the day AFTER the last day (17 to 18 October
  means `end` 19 October).
- With a time: local wall-clock time such as `2026-11-12T19:00:00`; the person's own zone applies
  unless you pass `timezone`. No `end` means one hour.
- When the person names only a conference or a trip, look up its dates and city if web lookup is
  available and they gave none, and put the city in `location`.
- Repeating: `rrule` is a raw RRULE value: `FREQ=WEEKLY`, `FREQ=WEEKLY;INTERVAL=2;COUNT=6`,
  `FREQ=MONTHLY;BYDAY=1MO`, `FREQ=DAILY;UNTIL=20261231T000000Z`, `FREQ=YEARLY`.
- Reminders: the whole list; each entry sets `offset_minutes` (negative is before the start) or
  `at`. Left out, the calendar's default reminder applies; on `update_event`, `[]` removes all.

## Changing and deleting

- `update_event` with only the fields that change; `calendar_id` moves it. For one occurrence use
  `scope` `this` with its `recurrence_id`. "This and following" is not offered: change the whole
  series, or end it with an `rrule` carrying `UNTIL`. Guests of an existing event cannot be
  changed.
- `delete_event` is real deletion. Read the event first and make sure it is the one meant.
- `change_calendar_settings`: name, colour, default reminder, shown or hidden.

## Guests and invitations

Inviting, changing or deleting an event that has guests mails them. Say who gets what before doing
it. `respond_to_event` answers an invitation (`accepted`, `declined`, `tentative`, optionally a
`comment`, and `recurrence_id` for one occurrence); it mails the organiser. The address answered
from is found from the guest list when not given.

Read each result before saying a thing is done.
