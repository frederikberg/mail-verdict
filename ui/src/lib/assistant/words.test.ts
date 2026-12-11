import { test } from "node:test";
import assert from "node:assert/strict";

import { allowanceTone, allowanceUsedWords, sendRefusalWords } from "./words.ts";

test("the allowance bar turns amber at 80 percent and red when used up", () => {
  assert.equal(allowanceTone({ used_fraction: 0.79, exhausted: false }), "normal");
  assert.equal(allowanceTone({ used_fraction: 0.8, exhausted: false }), "low");
  assert.equal(allowanceTone({ used_fraction: 1.2, exhausted: false }), "exhausted");
  // The server's own verdict wins over the fraction.
  assert.equal(allowanceTone({ used_fraction: 0.5, exhausted: true }), "exhausted");
});

test("the allowance reads as a rough share, never as a number", () => {
  assert.equal(allowanceUsedWords(0.34), "About a third of this month used.");
  assert.equal(allowanceUsedWords(0.01), "Hardly any of this month used yet.");
  assert.equal(allowanceUsedWords(0.97), "Nearly all of this month used.");
  assert.equal(allowanceUsedWords(1), "This month's allowance is used up.");
  assert.doesNotMatch(allowanceUsedWords(0.6), /\d/);
});

test("every refused message says the text is still there", () => {
  for (const [status, detail] of [[409, "run_active"], [429, "allowance_exhausted"], [403, "assistant_disabled"], [503, "x"], [0, ""], [500, "boom"]] as const) {
    assert.match(sendRefusalWords(status, detail, { resets_at: "2027-01-01T00:00:00Z" }), /still in the box/);
  }
  assert.match(sendRefusalWords(429, "allowance_exhausted", { resets_at: "2027-01-01T00:00:00Z" }), /1 January/);
});
