import { test } from "node:test";
import assert from "node:assert/strict";
import { drawnAsBar } from "./layout.ts";

test("half an hour over midnight is a block at its hours, a day or more is a bar", () => {
  const over = { all_day: false, dtstart: "2031-03-10T23:48:00Z", dtend: "2031-03-11T00:18:00Z" };
  assert.equal(drawnAsBar(over), false);
  assert.equal(drawnAsBar({ ...over, dtend: "2031-03-11T23:48:00Z" }), true);
  assert.equal(drawnAsBar({ ...over, all_day: true }), true);
});
