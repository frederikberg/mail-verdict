import { test } from "node:test";
import assert from "node:assert/strict";

import { receiptLines, undoDeadline, undoShortfall } from "./receipts.ts";
import type { ReceiptRow } from "../../types/assistant.ts";

function moved(id: string, subject: string, folder = "Newsletters", status = "ok"): ReceiptRow {
  return {
    id,
    icon: "move",
    sentence: `${status === "failed" ? "Could not move" : "Moved"} “${subject}” to ${folder}`,
    chips: [{ kind: "mail", id: `m-${id}`, label: subject }],
    status,
    at: "2026-12-11T14:00:00Z",
    can_undo: status === "ok",
  };
}

test("rows saying the same thing about one mail each fold into one line, in order", () => {
  const rows = [
    moved("a", "Deals"),
    moved("b", "Week 49"),
    moved("c", "Sale"),
    moved("d", "Invoice", "Receipts"),
    moved("e", "Broken", "Newsletters", "failed"),
    moved("f", "Late deal"),
  ];
  const lines = receiptLines(rows);
  assert.deepEqual(
    lines.map((l) => [l.sentence, l.rows.map((r) => r.id).join("")]),
    [
      ["Moved 3 mails to Newsletters", "abc"],
      ["Moved “Invoice” to Receipts", "d"],
      ["Could not move “Broken” to Newsletters", "e"],
      ["Moved “Late deal” to Newsletters", "f"],
    ],
  );
  assert.equal(lines.flatMap((l) => l.rows).length, rows.length, "every row is on exactly one line");
});

test("a row naming no single thing never folds with its neighbours", () => {
  const note: ReceiptRow = { id: "n", icon: "note", sentence: "Remembered: likes tea", status: "ok", at: "2026-12-11T14:00:00Z" };
  assert.deepEqual(receiptLines([note, { ...note, id: "m" }]).map((l) => l.rows.length), [1, 1]);
});

test("a send's Undo ends when the window its sentence names has passed", () => {
  const sent: ReceiptRow = {
    id: "s",
    icon: "send",
    sentence: "Sent “Hello” to Lena (can be taken back for 5 seconds)",
    status: "ok",
    at: "2026-12-11T14:00:00Z",
    can_undo: true,
  };
  assert.equal(undoDeadline(sent), Date.parse("2026-12-11T14:00:05Z"));
  assert.equal(undoDeadline(moved("a", "Deals")), null);
});

test("a row's undo_until decides when its Undo ends, over its sentence", () => {
  const sent: ReceiptRow = {
    id: "s",
    icon: "send",
    sentence: "Sent “Hello” to Lena (can be taken back for 5 seconds)",
    status: "ok",
    at: "2026-12-11T14:00:00Z",
    can_undo: true,
    undo_until: "2026-12-11T14:00:30Z",
  };
  assert.equal(undoDeadline(sent), Date.parse("2026-12-11T14:00:30Z"));
});

test("an undo the server could not carry out says why", () => {
  const sent: ReceiptRow = { id: "s", icon: "send", sentence: "Sent “Hello” to Lena", status: "ok", at: "2026-12-11T14:00:00Z" };
  assert.equal(undoShortfall([sent], [sent]), "Too late: it was already sent.");
  const rows = [moved("a", "A"), moved("b", "B")];
  assert.equal(undoShortfall(rows, rows.map((r) => ({ ...r, status: "undone" }))), null);
  assert.match(undoShortfall(rows, [{ ...rows[0], status: "undone" }, rows[1]]) ?? "", /^Undid 1 of 2\./);
});

test("rows of two calls saying the same thing stay two lines, rows of one call fold", () => {
  const fromCall = (id: string, subject: string, callId: string): ReceiptRow => ({ ...moved(id, subject), call_id: callId });
  const lines = receiptLines([
    fromCall("a", "Deals", "call-1"),
    fromCall("b", "Week 49", "call-1"),
    fromCall("c", "Sale", "call-2"),
    fromCall("d", "Late deal", "call-2"),
  ]);
  assert.deepEqual(
    lines.map((l) => l.sentence),
    ["Moved 2 mails to Newsletters", "Moved 2 mails to Newsletters"],
  );
  assert.deepEqual(lines.map((l) => l.rows.map((r) => r.id).join("")), ["ab", "cd"]);
});
