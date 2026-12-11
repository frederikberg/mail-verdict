import { test } from "node:test";
import assert from "node:assert/strict";

import {
  answerLine,
  applyCatchUp,
  isKnownItem,
  isWaiting,
  KNOWN_ITEM_KINDS,
  mergeItems,
  messageDeclinesWaiting,
  prependOlder,
  sendAnswer,
  sendStateWords,
  windowFromNewest,
  workingLine,
} from "./items.ts";
import {
  activity,
  assistantText,
  confirmation,
  everyKnownKind,
  notice,
  receipt,
  secretRequest,
  unknownKind,
  userMessage,
} from "./fixtures.ts";

test("every kind of the contract is known, and nothing else", () => {
  const kinds = everyKnownKind().map((item) => item.kind);
  assert.deepEqual(new Set(kinds), KNOWN_ITEM_KINDS);
  for (const item of everyKnownKind()) assert.equal(isKnownItem(item), true);
  assert.equal(isKnownItem(unknownKind(12)), false);
});

test("a newest page is sorted by seq whatever order it came in", () => {
  const w = windowFromNewest({ items: [receipt(3), userMessage(1), assistantText(2)], version: 9, has_more: true });
  assert.deepEqual(w.items.map((i) => i.seq), [1, 2, 3]);
  assert.equal(w.version, 9);
  assert.equal(w.hasOlder, true);
});

test("a higher version replaces the held copy, a lower one does not", () => {
  const item = assistantText(5);
  const w = windowFromNewest({ items: [item], version: 5 });
  const newer = { ...item, version: 7, text: "longer" };
  const replaced = mergeItems(w, [newer]);
  assert.equal((replaced.items[0] as typeof item).text, "longer");
  const stale = { ...item, version: 6, text: "stale" };
  assert.equal(mergeItems(replaced, [stale]), replaced, "an older copy changes nothing");
  assert.equal(mergeItems(replaced, [newer]), replaced, "the same version changes nothing");
});

test("events arriving out of order end in the newest copy", () => {
  const item = assistantText(5);
  const v6 = { ...item, version: 6, text: "a" };
  const v8 = { ...item, version: 8, text: "abc" };
  const v7 = { ...item, version: 7, text: "ab" };
  let w = windowFromNewest({ items: [], version: 0 });
  for (const event of [v6, v8, v7]) w = mergeItems(w, [event]);
  assert.equal(w.items.length, 1);
  assert.equal((w.items[0] as typeof item).text, "abc");
});

test("a new item goes in seq order", () => {
  const w = windowFromNewest({ items: [userMessage(1), receipt(3)], version: 3 });
  const merged = mergeItems(w, [assistantText(2)]);
  assert.deepEqual(merged.items.map((i) => i.seq), [1, 2, 3]);
});

test("a new item older than an incomplete window is left for paging", () => {
  const w = windowFromNewest({ items: [userMessage(50), receipt(51)], version: 60, has_more: true });
  assert.equal(mergeItems(w, [assistantText(10)]), w);
  const complete = { ...w, hasOlder: false };
  assert.equal(mergeItems(complete, [assistantText(10)]).items[0].seq, 10);
});

test("a catch-up moves the window's version even when every item was already live", () => {
  const item = assistantText(2, "x");
  const w = mergeItems(windowFromNewest({ items: [userMessage(1)], version: 1 }), [item]);
  const caught = applyCatchUp(w, { items: [item], version: 2 });
  assert.equal(caught.version, 2);
  assert.equal(caught.items.length, 2);
});

test("an older page goes in front and says whether more exist", () => {
  const w = windowFromNewest({ items: [userMessage(5), receipt(6)], version: 6, has_more: true });
  const before = prependOlder(w, { items: [assistantText(3), activityLike(4)], version: 6, has_more: false });
  assert.deepEqual(before.items.map((i) => i.seq), [3, 4, 5, 6]);
  assert.equal(before.hasOlder, false);
});

function activityLike(seq: number) {
  return notice(seq);
}

test("what waits for the person", () => {
  assert.equal(isWaiting(confirmation(1)), true);
  assert.equal(isWaiting({ ...confirmation(1), state: "approved", actions: [] }), false);
  assert.equal(isWaiting(secretRequest(1)), true);
  assert.equal(isWaiting(notice(1)), true);
  assert.equal(isWaiting({ ...notice(1), answer: { decision: "continue", at: "2026-12-11T14:00:00Z" } }), false);
  assert.equal(isWaiting(receipt(1)), false);
  assert.equal(isWaiting(unknownKind(1)), false);
});

test("only confirmations, send previews and rule proposals are declined by a message", () => {
  assert.equal(messageDeclinesWaiting([confirmation(1)]), true);
  assert.equal(messageDeclinesWaiting([secretRequest(1), notice(2)]), false);
});

test("an answer reads with its device and time", () => {
  const at = (iso: string) => iso.slice(11, 16);
  assert.equal(answerLine({ decision: "approve", at: "2026-12-11T14:02:00Z", device: "iPhone" }, at), "Approved on iPhone, 14:02");
  assert.equal(answerLine({ decision: "something_new", at: "2026-12-11T14:02:00Z" }, at), "Answered, 14:02");
  assert.equal(answerLine({ decision: "send", at: "2026-12-11T14:02:00Z" }, at), "Send pressed, 14:02");
});

test("a send preview taken back reads as cancelled, and every state after the answer has words", () => {
  assert.match(sendStateWords("cancelled"), /cancelled.*Nothing was sent/);
  for (const state of ["sent", "kept_as_draft", "editing", "declined", "cancelled", "expired"]) {
    assert.notEqual(sendStateWords(state), "", state);
  }
});

test("a sender without an identity row is never named in the answer", () => {
  const own = { identity_id: null, account_id: "a1", address: "me@example.org" };
  const other = { identity_id: "i2", account_id: "a1", address: "alias@example.org" };
  assert.deepEqual(sendAnswer("send", "", own), { decision: "send" });
  assert.deepEqual(sendAnswer("send", "i2", own), { decision: "send", from_identity_id: "i2" });
  assert.deepEqual(sendAnswer("send", "i2", other), { decision: "send" });
  assert.deepEqual(sendAnswer("edit", "i2", own), { decision: "edit" });
});

test("the end of the transcript says the run is working unless the newest item already shows it", () => {
  const done = [userMessage(1), { ...activity(2), state: "done" }];
  assert.equal(workingLine(done, true), "Working…", "between steps nothing else moves");
  assert.equal(workingLine(done, false), null);
  assert.equal(workingLine([userMessage(1), { ...activity(2), state: "running" }], true), null);
  assert.equal(workingLine([userMessage(1), { ...assistantText(2), streaming: true }], true), null);
});
