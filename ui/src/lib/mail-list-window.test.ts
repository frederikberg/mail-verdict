import { test } from "node:test";
import assert from "node:assert/strict";
import { chunkIntoPages, mergeRefreshedWindow, windowRefreshLimit } from "./mail-list-window.ts";

/** Rows one minute apart, newest first -- `row(0)` is the newest. */
function row(minutesAgo: number, id = `m${String(1000 - minutesAgo).padStart(4, "0")}`) {
  const at = new Date(Date.UTC(2026, 8, 11, 12, 0) - minutesAgo * 60_000).toISOString();
  return { id, received_at: at };
}
const ids = (rows: { id: string }[]) => rows.map((r) => r.id);

test("a new message at the top is added and the window keeps its old last row", () => {
  const current = [row(1), row(2), row(3)];
  const fresh = [row(0), row(1), row(2), row(3), row(4), row(5)];
  const merged = mergeRefreshedWindow(current, fresh, true, true);
  assert.deepEqual(ids(merged.rows), ids([row(0), row(1), row(2), row(3)]));
  assert.equal(merged.hasMore, true);
});

test("a message that left the folder is dropped, whatever its position", () => {
  const current = [row(1), row(2), row(3)];
  const fresh = [row(1), row(3), row(4)];
  const merged = mergeRefreshedWindow(current, fresh, false, true);
  assert.deepEqual(ids(merged.rows), ids([row(1), row(3)]));
  assert.equal(merged.hasMore, true, "row(4) was left for paging");
});

test("the old last row leaving still bounds the window by its position", () => {
  const current = [row(1), row(2), row(3)];
  const fresh = [row(1), row(2), row(4), row(5)];
  const merged = mergeRefreshedWindow(current, fresh, true, true);
  assert.deepEqual(ids(merged.rows), ids([row(1), row(2)]));
  assert.equal(merged.hasMore, true);
});

test("a fully loaded folder stays fully loaded", () => {
  const current = [row(1), row(2)];
  const fresh = [row(0), row(1), row(2)];
  const merged = mergeRefreshedWindow(current, fresh, false, false);
  assert.deepEqual(ids(merged.rows), ids(fresh));
  assert.equal(merged.hasMore, false);
});

test("a row coming back below the end of a fully loaded folder is shown", () => {
  // Undoing the archive of a folder's oldest row.
  const current = [row(1), row(2)];
  const fresh = [row(1), row(2), row(3)];
  const merged = mergeRefreshedWindow(current, fresh, false, false);
  assert.deepEqual(ids(merged.rows), ids(fresh));
  assert.equal(merged.hasMore, false);
});

test("rows deeper than one refresh reaches are kept below it", () => {
  const current = [row(1), row(2), row(3), row(4), row(5)];
  const fresh = [row(0), row(1), row(2)];
  const merged = mergeRefreshedWindow(current, fresh, true, true);
  assert.deepEqual(ids(merged.rows), ids([row(0), row(1), row(2), row(3), row(4), row(5)]));
  assert.equal(merged.hasMore, true);
});

test("a row removed inside the reach of a capped refresh is dropped, one below it kept", () => {
  const current = [row(1), row(2), row(3), row(4), row(5)];
  const fresh = [row(1), row(3)];
  const merged = mergeRefreshedWindow(current, fresh, true, false);
  assert.deepEqual(ids(merged.rows), ids([row(1), row(3), row(4), row(5)]));
  assert.equal(merged.hasMore, false);
});

test("a conversation moving to the top changes its row id without duplicating it", () => {
  // Grouped by conversation, a thread's row is its newest message -- a
  // reply arriving replaces the row's id and moves it to the top.
  const current = [row(1), row(2, "old-representative"), row(3)];
  const fresh = [row(0, "new-representative"), row(1), row(3)];
  const merged = mergeRefreshedWindow(current, fresh, false, false);
  assert.deepEqual(ids(merged.rows), ["new-representative", row(1).id, row(3).id]);
});

test("an empty cache takes the fresh read as it is", () => {
  const fresh = [row(0), row(1)];
  assert.deepEqual(mergeRefreshedWindow([], fresh, true, false), { rows: fresh, hasMore: true });
});

test("a message with no date sits above every dated one, as the server orders it", () => {
  const undated = { id: "undated", received_at: null };
  const current = [row(1), row(2)];
  const fresh = [undated, row(1), row(2)];
  const merged = mergeRefreshedWindow(current, fresh, false, false);
  assert.deepEqual(ids(merged.rows), ["undated", row(1).id, row(2).id]);
});

test("a preserved row a fresh unread-only read no longer returns stays, in position", () => {
  // Reading row(2) while an unread-only window is open drops it from the
  // server's own fresh read (it is no longer unread) -- preserveIds keeps
  // it visible anyway, sorted back into its real chronological position.
  const current = [row(1), row(2), row(3)];
  const fresh = [row(1), row(3)];
  const merged = mergeRefreshedWindow(current, fresh, false, true, new Set([row(2).id]));
  assert.deepEqual(ids(merged.rows), ids([row(1), row(2), row(3)]));
});

test("a preserved id already present in the fresh read is not duplicated", () => {
  const current = [row(1), row(2), row(3)];
  const fresh = [row(1), row(2), row(3)];
  const merged = mergeRefreshedWindow(current, fresh, false, false, new Set([row(2).id]));
  assert.deepEqual(ids(merged.rows), ids([row(1), row(2), row(3)]));
});

test("a preserved id for a row that has genuinely left the folder is not resurrected", () => {
  // preserveIds only ever matters against rows still in `current` -- an id
  // from an unrelated list can never appear there, so it has no effect.
  const current = [row(1), row(3)];
  const fresh = [row(1), row(3)];
  const merged = mergeRefreshedWindow(current, fresh, false, false, new Set(["never-loaded"]));
  assert.deepEqual(ids(merged.rows), ids([row(1), row(3)]));
});

test("the refresh reads the loaded window plus slack, capped", () => {
  assert.equal(windowRefreshLimit(0), 50);
  assert.equal(windowRefreshLimit(150), 200);
  assert.equal(windowRefreshLimit(5000), 1000);
});

test("pages are cut at the list's own page size, and never zero pages", () => {
  assert.deepEqual(chunkIntoPages([]), [[]]);
  const rows = Array.from({ length: 120 }, (_, i) => i);
  assert.deepEqual(chunkIntoPages(rows).map((p) => p.length), [50, 50, 20]);
  // Rows from an earlier read never share a page with a fresher read's.
  const readOf = (i: number) => (i < 70 ? "fresh" : "earlier");
  assert.deepEqual(chunkIntoPages(rows, readOf).map((p) => p.length), [50, 20, 50]);
});

test("a row kept after being read is drawn as read", () => {
  const unread = { ...row(2), is_seen: false, unread_in_thread: 1 };
  const merged = mergeRefreshedWindow([row(1), unread], [row(1)], false, false, new Set([unread.id]));
  assert.deepEqual(merged.rows[1], { ...unread, is_seen: true, unread_in_thread: 0 });
});
