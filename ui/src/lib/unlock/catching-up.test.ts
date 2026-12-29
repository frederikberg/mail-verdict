import { test } from "node:test";
import assert from "node:assert/strict";
import { catchingUpText, shownBetween, type Gap } from "./catching-up.ts";

const gap = (more: Partial<Gap>): Gap => ({
  since: null, noticedAt: 10_000, openedAt: null, lastArrivalAt: null, ...more,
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

test("the line names the time, and the day once it is not today", () => {
  const at = new Date();
  at.setHours(3, 2, 0, 0);
  assert.equal(catchingUpText(at.toISOString()), "Catching up since 03:02");
  at.setDate(at.getDate() - 1);
  assert.equal(catchingUpText(at.toISOString()), "Catching up since yesterday 03:02");
  assert.equal(catchingUpText(null), "Catching up");
});
