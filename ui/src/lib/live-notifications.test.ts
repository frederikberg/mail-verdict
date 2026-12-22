import { test } from "node:test";
import assert from "node:assert/strict";
import { alertTags, pageRaisesAlert, tagsToClose, urlIsDockChat } from "./live-notifications.ts";

const A = "5c9e2b71-0a3d-4f8e-b6c1-7d2e4f6a8b90";
const B = "8b3d5f7a-2c4e-4a6b-9d8f-0e1a2b3c4d5e";
const C = "19a8b7c6-d5e4-4f3a-8b2c-1d0e9f8a7b6c";

test("only alert ids are asked about, once each", () => {
  assert.deepEqual(alertTags([A, A, "not-an-alert", B]), [A, B]);
});

test("a notification whose alert is gone or dismissed is closed", () => {
  const found = [
    { id: A, dismissed_at: null },
    { id: B, dismissed_at: "2026-12-21T15:50:00Z" },
  ];
  assert.deepEqual(tagsToClose([A, B, C], found), [B, C]);
});

test("every alert still live stays open, whatever its kind", () => {
  // The lookup answers for reminders and invitations too, which the bell
  // never lists: reading the bell's list instead would close them all.
  assert.deepEqual(tagsToClose([A], [{ id: A, dismissed_at: null }]), []);
});

test("a page never raises the calendar kinds itself", () => {
  for (const kind of ["reminder", "invitation"]) {
    assert.equal(pageRaisesAlert({ kind, folderAllowed: true, takesInvitations: false }), false);
  }
});

test("a page raises mail only where the push cannot stand in an invitation for it", () => {
  assert.equal(pageRaisesAlert({ kind: "mail", folderAllowed: true, takesInvitations: false }), true);
  assert.equal(pageRaisesAlert({ kind: "mail", folderAllowed: true, takesInvitations: true }), false);
  assert.equal(pageRaisesAlert({ kind: "mail", folderAllowed: false, takesInvitations: false }), false);
  // Other kinds keep following the folder rule.
  assert.equal(pageRaisesAlert({ kind: "send_failed", folderAllowed: true, takesInvitations: true }), true);
});

test("a waiting card's url is on screen while the dock shows that chat", () => {
  assert.equal(urlIsDockChat("/assistant?chat=abc", "abc"), true);
});

test("a url is not on screen when the dock is closed or shows another chat", () => {
  assert.equal(urlIsDockChat("/assistant?chat=abc", null), false);
  assert.equal(urlIsDockChat("/assistant?chat=abc", "other"), false);
  assert.equal(urlIsDockChat("/?message=abc", "abc"), false);
});
