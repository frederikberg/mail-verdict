import { test } from "node:test";
import assert from "node:assert/strict";
import { calendarUrl, parseCalendarDate, parseCalendarEvent, withCalendarEvent } from "./calendar-url.ts";

test("calendarUrl writes the view and the local calendar day", () => {
  assert.equal(calendarUrl("month", new Date(2026, 3, 20, 23, 30)), "/calendar?view=month&date=2026-04-20");
});

test("parseCalendarDate is the inverse of calendarUrl's date parameter", () => {
  // A day in the past: today's own date stands in no address.
  const day = new Date(2024, 1, 29);
  const url = new URL(calendarUrl("week", day), "http://x");
  const back = parseCalendarDate(url.searchParams.get("date"));
  assert.equal(back?.getTime(), day.getTime());
  assert.equal(calendarUrl("week", back!), calendarUrl("week", day));
});

test("parseCalendarDate rejects anything that is not a yyyy-mm-dd", () => {
  for (const bad of [null, "", "2026-4-20", "20260420", "2026-04-20T00:00", "not a date"]) {
    assert.equal(parseCalendarDate(bad), null, String(bad));
  }
});

test("a link names the event it opens, and its occurrence", () => {
  const url = withCalendarEvent("/calendar?view=day&date=2026-12-21", "obj-1", "20261221T140000Z");
  assert.equal(url, "/calendar?view=day&date=2026-12-21&event=obj-1&occurrence=20261221T140000Z");
  const params = new URL(url, "http://x").searchParams;
  assert.deepEqual(parseCalendarEvent(params), { objectId: "obj-1", recurrenceId: "20261221T140000Z" });
});

test("an event that does not repeat opens without an occurrence", () => {
  const url = withCalendarEvent("/calendar?view=day&date=2026-12-21", "obj-1", null);
  assert.deepEqual(parseCalendarEvent(new URL(url, "http://x").searchParams), {
    objectId: "obj-1", recurrenceId: null,
  });
  assert.equal(parseCalendarEvent(new URLSearchParams("view=day")), null);
});
