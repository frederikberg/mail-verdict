import { test } from "node:test";
import assert from "node:assert/strict";
import {
  contactBirthdayValue,
  distinctEnvelopeSender,
  formatContactBirthday,
  formatCount,
  formatInZone,
  formatFullDate,
  formatRecipientList,
  formatRelativeAgo,
  formatRelativeDate,
  parseContactBirthday, recipientLine } from "./format.ts";

/** "Now" for every test below: a Thursday, well clear of midnight so the
 * day-boundary cases (today/yesterday) land unambiguously. */
const NOW = new Date(2026, 8, 3, 17, 35).getTime(); // Thu 3 Sep 2026, 17:35 local

function withFrozenClock(fn: () => void) {
  test.mock.timers.enable({ apis: ["Date"], now: NOW });
  try {
    fn();
  } finally {
    test.mock.timers.reset();
  }
}

test("formatRelativeDate: today reads as a bare 24-hour time", () => {
  withFrozenClock(() => {
    const earlierToday = new Date(2026, 8, 3, 9, 5).toISOString();
    assert.equal(formatRelativeDate(earlierToday), "09:05");
  });
});

test("formatRelativeDate: yesterday reads as the word, not a duration", () => {
  withFrozenClock(() => {
    const yesterday = new Date(2026, 8, 2, 22, 0).toISOString();
    assert.equal(formatRelativeDate(yesterday), "Yesterday");
  });
});

test("formatRelativeDate: within the last week reads as a weekday name", () => {
  withFrozenClock(() => {
    const fourDaysAgo = new Date(2026, 7, 30, 8, 0).toISOString(); // Sunday
    assert.equal(formatRelativeDate(fourDaysAgo), "Sun");
  });
});

test("formatRelativeDate: a date after today reads as the date, never a weekday", () => {
  withFrozenClock(() => {
    const nextMonday = new Date(2026, 8, 7, 8, 0).toISOString();
    assert.equal(formatRelativeDate(nextMonday), "7 Sep");
  });
});

test("formatRelativeDate: older than a week reads as a day-first date, same year", () => {
  withFrozenClock(() => {
    const threeWeeksAgo = new Date(2026, 7, 12, 8, 0).toISOString();
    assert.equal(formatRelativeDate(threeWeeksAgo), "12 Aug");
  });
});

test("formatRelativeDate: a previous year gets the year appended", () => {
  withFrozenClock(() => {
    const lastYear = new Date(2025, 11, 24, 8, 0).toISOString();
    assert.equal(formatRelativeDate(lastYear), "24 Dec 2025");
  });
});

test("formatRelativeDate: no date renders nothing", () => {
  assert.equal(formatRelativeDate(null), "");
});

test("formatRelativeAgo: a few minutes ago reads as a duration", () => {
  withFrozenClock(() => {
    const fiveMinAgo = new Date(NOW - 5 * 60_000).toISOString();
    assert.equal(formatRelativeAgo(fiveMinAgo), "5m ago");
  });
});

test("formatRelativeAgo: under a minute reads as 'just now'", () => {
  withFrozenClock(() => {
    assert.equal(formatRelativeAgo(new Date(NOW - 1000).toISOString()), "just now");
  });
});

test("formatRelativeAgo: an hour or more falls back to the plain list format", () => {
  withFrozenClock(() => {
    const yesterday = new Date(2026, 8, 2, 22, 0).toISOString();
    assert.equal(formatRelativeAgo(yesterday), "Yesterday");
  });
});

test("formatFullDate: day-first, 24-hour, with the weekday", () => {
  const iso = new Date(2026, 8, 3, 17, 35).toISOString();
  assert.equal(formatFullDate(iso), "Thu, 3 Sep 2026, 17:35");
});

test("formatRecipientList: full addresses, not display names", () => {
  const addrs = ['"Frederik Berg" <fberg@posteo.de>', "frederik.berg@posteo.net"];
  assert.equal(formatRecipientList(addrs), "fberg@posteo.de, frederik.berg@posteo.net");
});

test("formatRecipientList: truncates with a count tail past the max", () => {
  const addrs = ["a@x.com", "b@x.com", "c@x.com", "d@x.com"];
  assert.equal(formatRecipientList(addrs, 2), "a@x.com, b@x.com +2 more");
});

test("formatRecipientList: empty or missing renders nothing", () => {
  assert.equal(formatRecipientList(null), null);
  assert.equal(formatRecipientList([]), null);
});

test("distinctEnvelopeSender shows an envelope sender only when it differs from From", () => {
  const from = "Jane Doe <Jane@example.com>";
  assert.equal(distinctEnvelopeSender("bounce@mailer.example", from), "bounce@mailer.example");
  assert.equal(distinctEnvelopeSender("jane@example.com", from), null);
  assert.equal(distinctEnvelopeSender(null, from), null);
});

test("formatInZone: the event's own clock and city, date only when the day differs", () => {
  // 20:00Z is still 19 November from UTC through Berlin, and already the
  // 20th in Tokyo.
  assert.equal(formatInZone("2026-11-19T20:00:00Z", "America/Los_Angeles"), "12:00 in Los Angeles");
  assert.equal(formatInZone("2026-11-19T20:00:00Z", "Asia/Tokyo"), "20.11. 05:00 in Tokyo");
});

test("formatCount: short forms past a thousand", () => {
  assert.equal(formatCount(30), "30");
  assert.equal(formatCount(999), "999");
  assert.equal(formatCount(1000), "1k");
  assert.equal(formatCount(1240), "1.2k");
  assert.equal(formatCount(12_400), "12k");
});

test("a birthday in the year 1604 is Apple's way of writing no year", () => {
  for (const raw of ["1604-03-12", "16040312"]) {
    assert.deepEqual(parseContactBirthday(raw), { year: null, month: 3, day: 12 }, raw);
    assert.equal(formatContactBirthday(raw), formatContactBirthday("--03-12"), raw);
  }
  // A real year next to it stays one.
  assert.deepEqual(parseContactBirthday("1964-03-12"), { year: 1964, month: 3, day: 12 });
});

test("the form's value for an unchanged birthday is the one it opened with", () => {
  // The editor leaves an unchanged birthday out of a save by comparing
  // these, so a year-less card is never rewritten into another shape.
  const opened = parseContactBirthday("1604-03-12")!;
  assert.equal(contactBirthdayValue(opened), "--03-12");
  assert.equal(contactBirthdayValue(parseContactBirthday("1964-03-02")!), "1964-03-02");
});

test("a sent row names two recipients and counts the rest", () => {
  const to = ['"Anna Mueller" <anna@example.com>', "ben@example.com", "c@example.com"];
  assert.equal(recipientLine(to, false), "To: Anna Mueller, ben +1");
  assert.equal(recipientLine(to, false, [null, "Ben Keller"]), "To: Anna Mueller, Ben Keller +1");
  assert.equal(recipientLine([], true), "No recipient yet");
});
