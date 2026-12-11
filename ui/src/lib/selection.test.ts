import { test } from "node:test";
import assert from "node:assert/strict";

import { buildBulkRequests, EMPTY_SELECTION, type SelectionState } from "./selection.ts";

const predicate = {
  accountId: "acc", folderId: "inbox", filter: "all" as const,
  snapshotAt: "2026-01-01T00:00:00Z", count: 40,
};

function selectAllWithout(threaded: boolean): SelectionState {
  return {
    ...EMPTY_SELECTION,
    predicate,
    scope: { accountId: "acc", folderId: "inbox", threaded },
    excluded: new Map([
      ["m1", { accountId: "acc", threadId: "t1" }],
      ["m2", { accountId: "acc", threadId: "t1" }],
    ]),
  };
}

test("an unticked conversation goes out by its thread and by its rows", () => {
  const [{ target }] = buildBulkRequests(selectAllWithout(true));
  assert.deepEqual(target.scope?.exclude_thread_ids, ["t1"]);
  assert.deepEqual(target.scope?.exclude_ids, ["m1", "m2"]);
});

test("a flat list leaves out the unticked rows only", () => {
  const [{ target }] = buildBulkRequests(selectAllWithout(false));
  assert.deepEqual(target.scope?.exclude_ids, ["m1", "m2"]);
  assert.equal(target.scope?.exclude_thread_ids, undefined);
});
