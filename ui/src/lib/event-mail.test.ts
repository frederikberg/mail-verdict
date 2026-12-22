import { test } from "node:test";
import assert from "node:assert/strict";

const { attendeesField, deleteToast, guestDiff, mailedPhrase, moveUndo, planSaveMail } = await import("./event-mail.ts");

const none = { invited: [], updated: [], cancelled: [] };

test("a guest whose address changes only in case is kept, not removed and added", () => {
  const diff = guestDiff(["Ana@Example.com", "ben@example.com"], ["ana@example.com", "cleo@example.com"]);
  assert.deepEqual(diff, {
    added: ["cleo@example.com"],
    removed: ["ben@example.com"],
    kept: ["ana@example.com"],
  });
});

test("an edit sends the guest list only when it changed", () => {
  assert.equal(attendeesField(["a@example.com"], ["A@example.com"]), undefined);
  assert.deepEqual(attendeesField(["a@example.com"], []), []);
  assert.deepEqual(attendeesField([], ["a@example.com"]), [{ email: "a@example.com" }]);
});

test("a changed guest list invites the added, cancels for the removed and updates the rest", () => {
  assert.deepEqual(
    planSaveMail({
      organizes: true,
      before: ["a@example.com", "b@example.com"],
      after: ["a@example.com", "c@example.com"],
      changedForGuests: false,
    }),
    { invite: ["c@example.com"], cancel: ["b@example.com"], update: ["a@example.com"] },
  );
});

test("a change of only the person's own side asks nothing about mail", () => {
  assert.equal(
    planSaveMail({ organizes: true, before: ["a@example.com"], after: ["a@example.com"], changedForGuests: false }),
    null,
  );
});

test("a change guests see is an update to every guest", () => {
  assert.deepEqual(
    planSaveMail({ organizes: true, before: ["a@example.com"], after: ["a@example.com"], changedForGuests: true }),
    { invite: [], cancel: [], update: ["a@example.com"] },
  );
});

test("an event someone else organizes, or one without guests, mails nobody", () => {
  assert.equal(
    planSaveMail({ organizes: false, before: ["a@example.com"], after: ["a@example.com"], changedForGuests: true }),
    null,
  );
  assert.equal(planSaveMail({ organizes: true, before: [], after: [], changedForGuests: true }), null);
});

test("removing the last guest still asks, since they get a cancellation", () => {
  assert.deepEqual(
    planSaveMail({ organizes: true, before: ["a@example.com"], after: [], changedForGuests: false }),
    { invite: [], cancel: ["a@example.com"], update: [] },
  );
});

test("Undo of a moved occurrence reverts only when it followed its series before", () => {
  assert.equal(moveUndo({ scope: "this", wasException: false, mailed: none }), "revert");
  assert.equal(moveUndo({ scope: "this", wasException: true, mailed: none }), "times");
  assert.equal(moveUndo({ scope: "all", wasException: false, mailed: none }), "times");
  assert.equal(moveUndo({ scope: undefined, wasException: false, mailed: none }), "times");
  assert.equal(moveUndo({ scope: undefined, wasException: false, mailed: null }), "times");
});

test("a move that mailed anyone offers no Undo", () => {
  const told = { invited: [], updated: ["a@example.com"], cancelled: [] };
  assert.equal(moveUndo({ scope: "this", wasException: false, mailed: told }), null);
  assert.equal(moveUndo({ scope: undefined, wasException: false, mailed: told }), null);
});

test("the toast says nothing about mail when nobody was mailed, and names who was", () => {
  assert.equal(mailedPhrase(none), null);
  assert.equal(mailedPhrase(null), null);
  assert.match(mailedPhrase({ ...none, updated: ["a@example.com"] }) ?? "", /a@example\.com/);
  assert.match(mailedPhrase({ ...none, updated: ["a@example.com", "b@example.com"] }) ?? "", /2 guests/);
  assert.match(
    mailedPhrase({ invited: ["c@example.com"], updated: ["a@example.com"], cancelled: ["b@example.com"] }) ?? "",
    /3 guests/,
  );
});

test("a delete's toast names whom the server says it told", () => {
  const told = deleteToast({ mailed: { ...none, cancelled: ["ana@example.com"] } }, false);
  assert.match(told, /^Event deleted\. /);
  assert.ok(told.includes("ana@example.com"), told);
  // The server's answer wins over what the person chose.
  assert.ok(deleteToast({ mailed: { ...none, cancelled: ["a@x", "b@x"] } }, true).includes("2 guests"));
});

test("a delete nobody was told of, or an older server's empty answer, says only what is certain", () => {
  assert.equal(deleteToast({ mailed: none }, false), "Event deleted");
  assert.equal(deleteToast({ mailed: none }, true), "Event deleted. Guests were not mailed.");
  assert.equal(deleteToast(undefined, true), "Event deleted. Guests were not mailed.");
  assert.equal(deleteToast(undefined, false), "Event deleted");
});
