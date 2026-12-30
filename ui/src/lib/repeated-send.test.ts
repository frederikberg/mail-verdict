import { test } from "node:test";
import assert from "node:assert/strict";
import type { OutboxCreateResult } from "@/types/api";
import { outcomeOf } from "./repeated-send.ts";

const row = (fields: object) =>
  ({ id: "o1", status: "pending", error: null, error_class: null, repeated: null, ...fields }) as OutboxCreateResult;
const staged = (fields: object) =>
  ({ id: "o1", send_after: "2027-01-01T00:00:00Z", cancelled_at: null, repeated: null, ...fields }) as OutboxCreateResult;

test("a first request, and a repeat of the same mail, are done with", () => {
  for (const result of [row({}), staged({}), row({ status: "sent", repeated: "same" }), staged({ repeated: "same" })]) {
    assert.equal(outcomeOf(result, "send").isAccepted, true);
  }
});

test("changes made since the first request are never taken for sent", () => {
  for (const result of [
    row({ status: "sent", repeated: "different" }), row({ repeated: "different" }), staged({ repeated: "different" }),
  ]) {
    const outcome = outcomeOf(result, "send");
    assert.ok(!outcome.isAccepted);
    assert.equal(outcome.attempted.earlierSent, true);
    assert.match(outcome.says ?? "", /earlier version.*Your text is kept/);
  }
  assert.equal(outcomeOf(row({ status: "sent", repeated: "different" }), "draft").isAccepted, false);
});

test("a message taken back or given up went to nobody, however it was asked again", () => {
  const takenBack = outcomeOf(staged({ cancelled_at: "2027-01-01T00:00:00Z", repeated: "same" }), "send");
  assert.ok(!takenBack.isAccepted);
  assert.equal(takenBack.attempted.earlierSent, undefined);
  const dead = outcomeOf(row({ status: "dead", error_class: "server_refused", repeated: "different" }), "send");
  assert.ok(!dead.isAccepted);
  assert.deepEqual(dead.attempted, { outboxId: "o1", mayHaveArrived: false });
  const unclear = outcomeOf(row({ status: "dead", error_class: "unconfirmed", repeated: "same" }), "send");
  assert.ok(!unclear.isAccepted && unclear.attempted.mayHaveArrived);
});
