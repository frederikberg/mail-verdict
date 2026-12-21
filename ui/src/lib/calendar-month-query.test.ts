import { test } from "node:test";
import assert from "node:assert/strict";
import { calendarMonthQuery } from "./calendar-month-query.ts";
import { resolveCalendarInvalidationTargets } from "../components/calendar/calendar-sse-targets.ts";

test("a month is asked for in the browser's zone, the month a live update names", () => {
  process.env.TZ = "Europe/Berlin";

  // 00:30 on 1 September in Berlin is 22:30 UTC on 31 August: without the
  // zone the server puts it in August, while the live update targets September.
  const edge = { dtstart: "2026-08-31T22:30:00Z", dtend: "2026-08-31T23:00:00Z", is_recurring: false };
  assert.deepEqual(resolveCalendarInvalidationTargets(edge, []), ["2026-09"]);

  assert.deepEqual(calendarMonthQuery("2026-09"), {
    month: "2026-09", calendars: undefined, tz: "Europe/Berlin",
  });
});
