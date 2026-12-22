import { test } from "node:test";
import assert from "node:assert/strict";

const {
  allDayOffset,
  allDayOffsetLabel,
  allDayParts,
  answerReminderDefault,
  answerReminders,
  nextReminderOffset,
  sameReminders,
  timedOffsetLabel,
} = await import("./event-reminders.ts");

const before = (minutes: number) => ({ offset_minutes: -minutes, at: null });

test("a timed reminder after the start reads as after, not as a negative before", () => {
  assert.equal(timedOffsetLabel(-15), "15 minutes before");
  assert.equal(timedOffsetLabel(-60), "1 hour before");
  assert.equal(timedOffsetLabel(-2880), "2 days before");
  assert.equal(timedOffsetLabel(-10080), "1 week before");
  assert.equal(timedOffsetLabel(-90), "90 minutes before");
  assert.equal(timedOffsetLabel(0), "At time of event");
  assert.equal(timedOffsetLabel(15), "15 minutes after the start");
  assert.equal(timedOffsetLabel(120), "2 hours after the start");
});

test("the all-day presets read as a day and a time", () => {
  assert.equal(allDayOffsetLabel(540), "On the day at 09:00");
  assert.equal(allDayOffsetLabel(-360), "The day before at 18:00");
  assert.equal(allDayOffsetLabel(-2340), "2 days before at 09:00");
  assert.equal(allDayOffsetLabel(-9540), "1 week before at 09:00");
  // What a minutes-before reminder on an all-day event really does.
  assert.equal(allDayOffsetLabel(-15), "The day before at 23:45");
  assert.equal(allDayOffsetLabel(0), "On the day at 00:00");
  assert.equal(allDayOffsetLabel(1440 + 540), "The day after at 09:00");
});

test("an all-day offset splits into a day and a time and back", () => {
  for (const offset of [540, -360, -2340, -9540, -15, 0, 1980, -4320]) {
    const { daysBefore, minuteOfDay } = allDayParts(offset);
    assert.ok(minuteOfDay >= 0 && minuteOfDay < 1440, String(offset));
    assert.equal(allDayOffset(daysBefore, minuteOfDay), offset);
  }
  assert.deepEqual(allDayParts(-2340), { daysBefore: 2, minuteOfDay: 540 });
});

test("an added reminder takes the first preset the event does not have yet", () => {
  assert.equal(nextReminderOffset([], false), -15);
  assert.equal(nextReminderOffset([before(15)], false), 0);
  assert.equal(nextReminderOffset([], true), 540);
  assert.equal(nextReminderOffset([{ offset_minutes: 540, at: null }], true), -360);
});

test("the reply's reminder starts on the event's own reminders when it has any", () => {
  const event = { all_day: false, reminders: [{ ...before(30), id: "mvr-x@1", fires_at: "2027-01-01T09:30:00Z" }] };
  assert.deepEqual(answerReminderDefault(event, 15), [before(30)]);
});

test("a timed event without reminders starts on the calendar's usual one", () => {
  assert.deepEqual(answerReminderDefault({ all_day: false, reminders: [] }, 15), [before(15)]);
  assert.deepEqual(answerReminderDefault({ all_day: false, reminders: [] }, null), []);
});

test("an all-day event without reminders starts on none", () => {
  assert.deepEqual(answerReminderDefault({ all_day: true, reminders: [] }, 15), []);
});

test("an answer sends reminders only for Accept and Tentative, and only when they change", () => {
  const stored = [{ ...before(30), id: "mvr-x@1", fires_at: "2027-01-01T09:30:00Z" }];
  assert.deepEqual(answerReminders("accepted", [before(15)], { reminders: [] }), [before(15)]);
  assert.deepEqual(answerReminders("tentative", [], { reminders: stored }), []);
  assert.equal(answerReminders("accepted", [before(30)], { reminders: stored }), undefined);
  assert.equal(answerReminders("declined", [before(15)], { reminders: [] }), undefined);
});

test("reminders compare by the alarm alone", () => {
  assert.ok(sameReminders([before(5)], [{ ...before(5), id: "a", fires_at: null }]));
  assert.ok(!sameReminders([before(5)], [before(10)]));
  assert.ok(
    sameReminders(
      [{ offset_minutes: null, at: "2027-01-01T09:00:00Z" }],
      [{ offset_minutes: null, at: "2027-01-01T10:00:00+01:00" }],
    ),
  );
});
