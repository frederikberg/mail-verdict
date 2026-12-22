import { test } from "node:test";
import assert from "node:assert/strict";
import { hitTarget, hitWhen, markMatches, matchLine, searchSections } from "./event-search.ts";
import type { EventSearchHit } from "@/types/api";

function hit(over: Partial<EventSearchHit>): EventSearchHit {
  return {
    object_id: "obj",
    recurrence_id: null,
    calendar_id: "cal",
    uid: "uid",
    summary: "Dentist",
    dtstart: "2026-12-21T14:00:00Z",
    dtend: "2026-12-21T14:45:00Z",
    tz: "Europe/Berlin",
    all_day: false,
    location: null,
    status: "confirmed",
    rrule: null,
    is_recurring: false,
    organizer: null,
    partstat: null,
    upcoming: true,
    calendar_hidden: false,
    match: { field: "title", text: "Dentist" },
    ...over,
  };
}

test("upcoming hits come before past ones, each keeping the server's order", () => {
  const hits = [
    hit({ object_id: "past-newest", upcoming: false }),
    hit({ object_id: "next", upcoming: true }),
    hit({ object_id: "past-older", upcoming: false }),
    hit({ object_id: "later", upcoming: true }),
  ];
  assert.deepEqual(
    searchSections(hits).map((s) => [s.title, s.hits.map((h) => h.object_id)]),
    [
      ["Upcoming", ["next", "later"]],
      ["Past", ["past-newest", "past-older"]],
    ],
  );
  assert.deepEqual(searchSections([hit({ upcoming: false })]).map((s) => s.title), ["Past"]);
});

test("a match in the notes or a person says where; one in the title or place adds nothing", () => {
  assert.equal(matchLine({ field: "title", text: "Dentist" }), null);
  assert.equal(matchLine({ field: "place", text: "Praxis" }), null);
  for (const field of ["notes", "guest", "organizer"] as const) {
    const line = matchLine({ field, text: "…bring the x-ray…" });
    assert.ok(line?.includes("…bring the x-ray…"), field);
  }
});

test("the matched words are marked wherever they occur, whatever their case", () => {
  const parts = markMatches("Dentist, then the dentist's bill", "DENTIST");
  assert.deepEqual(parts.filter((p) => p.match).map((p) => p.text), ["Dentist", "dentist"]);
  assert.equal(parts.map((p) => p.text).join(""), "Dentist, then the dentist's bill");
});

test("a hit opens the event at the occurrence the server named, on its day", () => {
  const series = hit({ is_recurring: true, recurrence_id: "20270118T140000Z", dtstart: "2027-01-18T14:00:00Z" });
  const target = hitTarget(series);
  assert.equal(target.objectId, "obj");
  assert.equal(target.recurrenceId, "20270118T140000Z");
  assert.equal(target.date.getTime(), new Date("2027-01-18T14:00:00Z").getTime());
  // An all-day occurrence opens on its own day, wherever the browser is.
  const allDay = hitTarget(hit({ all_day: true, dtstart: "2026-12-24T00:00:00Z", dtend: "2026-12-25T00:00:00Z" }));
  assert.deepEqual([allDay.date.getFullYear(), allDay.date.getMonth(), allDay.date.getDate()], [2026, 11, 24]);
});

test("a date outside the current year carries its year", () => {
  const now = new Date(2026, 11, 22);
  assert.doesNotMatch(hitWhen(hit({}), now), /2026/);
  assert.match(hitWhen(hit({ dtstart: "2025-03-03T09:00:00Z", dtend: "2025-03-03T10:00:00Z" }), now), /2025/);
});
