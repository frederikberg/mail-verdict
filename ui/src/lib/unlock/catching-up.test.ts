import { test } from "node:test";
import assert from "node:assert/strict";
import { allCompared, catchingUpText, shownBetween, type Gap } from "./catching-up.ts";

const gap = (more: Partial<Gap>): Gap => ({
  since: null, noticedAt: 10_000, openedAt: null, lastArrivalAt: null, caughtUpAt: null, ...more,
});

test("an unlock within a moment is never shown", () => {
  const [from, until] = shownBetween(gap({ openedAt: 11_000 }));
  assert.equal(from, until);
});

test("while locked the line stays", () => {
  assert.deepEqual(shownBetween(gap({})), [11_500, Infinity]);
});

test("after the unlock it goes once nothing has arrived for a while, or never came", () => {
  assert.deepEqual(shownBetween(gap({ openedAt: 20_000 })), [11_500, 60_000]);
  assert.deepEqual(shownBetween(gap({ openedAt: 20_000, lastArrivalAt: 25_000 })), [11_500, 33_000]);
});

test("where the time is known it stays until the mailboxes were compared, whatever arrives", () => {
  const opened = gap({ since: "2026-12-29T03:02:00Z", openedAt: 20_000, lastArrivalAt: 25_000 });
  assert.ok(shownBetween(opened)[1] > 120_000);
  assert.deepEqual(shownBetween({ ...opened, caughtUpAt: 26_000 }), [11_500, 26_000]);
});

test("a mailbox that cannot reach its server is not waited for, a locked one is", () => {
  const since = "2026-12-29T03:02:00+00:00";
  const done = { state: "active", last_full_sync: "2026-12-29T09:00:00Z" };
  assert.ok(allCompared(since, [done, { state: "error", last_full_sync: null }]));
  assert.ok(!allCompared(since, [done, { state: "locked", last_full_sync: "2026-12-29T03:00:00Z" }]));
  assert.ok(!allCompared(since, [done, { state: "syncing", last_full_sync: null }]));
});

test("the line names the time, and the day once it is not today", () => {
  const at = new Date();
  at.setHours(3, 2, 0, 0);
  assert.equal(catchingUpText(at.toISOString()), "Mail since 03:02 is still arriving");
  at.setDate(at.getDate() - 1);
  assert.equal(catchingUpText(at.toISOString()), "Mail since yesterday 03:02 is still arriving");
  assert.equal(catchingUpText(null), "Mail is still arriving");
});
