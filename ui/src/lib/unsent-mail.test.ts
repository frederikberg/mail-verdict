import { afterEach, beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import {
  adoptUnsent,
  holdUnsent,
  isWorthKeeping,
  keepUnsent,
  lostFiles,
  removeUnsent,
  restoreUnsent,
  unsentDetail,
  unsentMails,
  unsentTitle,
  waitingMails,
  type UnsentMail,
} from "./unsent-mail.ts";
import { bindUser, forgetPerson, keepForThisVisitOnly, unbindUser } from "./user-storage.ts";

class FakeStorage {
  data = new Map<string, string>();
  limit = Infinity;
  get length() { return this.data.size; }
  key(i: number) { return [...this.data.keys()][i] ?? null; }
  getItem(k: string) { return this.data.get(k) ?? null; }
  removeItem(k: string) { this.data.delete(k); }
  clear() { this.data.clear(); }
  setItem(k: string, v: string) {
    const others = [...this.data].reduce((sum, [key, value]) => sum + (key === k ? 0 : value.length), 0);
    if (others + v.length > this.limit) throw new Error("QuotaExceededError");
    this.data.set(k, v);
  }
}

const g = globalThis as unknown as { window?: unknown };
let local: FakeStorage;
let tab: FakeStorage;

/** What a new page of the same browser finds. */
function reload(user: string): void {
  unbindUser();
  bindUser(user, local);
}

beforeEach(() => {
  local = new FakeStorage();
  tab = new FakeStorage();
  g.window = { localStorage: local, sessionStorage: tab, addEventListener() {}, removeEventListener() {} };
  bindUser("ann", local);
});

afterEach(() => {
  keepForThisVisitOnly(false);
  unbindUser();
  delete g.window;
});

let written = 0;
const mail = (id: string, more: Partial<UnsentMail> = {}): UnsentMail => ({
  id, origin: "new", to: [], cc: [], bcc: [], typed: {}, names: {}, subject: "", bodyHtml: "<p></p>",
  quotedText: "", preview: "", fileNames: [], sendKey: id, savedAt: ++written, ...more,
});

test("one mail never writes over another, the last written stands first", () => {
  keepUnsent(mail("a", { to: ["ann@x.example"], bodyHtml: "<p>long</p>" }));
  keepUnsent(mail("b", { to: ["bo@x.example"] }));
  assert.deepEqual(unsentMails().map((m) => m.id), ["b", "a"]);
  keepUnsent(mail("a", { bodyHtml: "<p>longer</p>" }));
  assert.deepEqual(unsentMails().map((m) => [m.id, m.bodyHtml]), [["a", "<p>longer</p>"], ["b", "<p></p>"]]);
});

test("it is one person's, and still there on their next sign-in", () => {
  keepUnsent(mail("c", { subject: "Mine" }));
  reload("bo");
  assert.deepEqual(unsentMails(), []);
  reload("ann");
  assert.deepEqual(unsentMails().map((m) => m.subject), ["Mine"]);
});

test("starting the mailbox over takes it along, and nobody else's", () => {
  keepUnsent(mail("l", { subject: "Before" }));
  reload("bo");
  keepUnsent(mail("m", { subject: "Bo's" }));
  reload("ann-anew");
  adoptUnsent(["ann"]);
  assert.deepEqual(unsentMails().map((m) => m.subject), ["Before"]);
  reload("bo");
  assert.deepEqual(unsentMails().map((m) => m.subject), ["Bo's"]);
});

test("a deleted one comes back whole", () => {
  keepUnsent(mail("d", { subject: "Plan" }));
  const gone = removeUnsent("d");
  assert.deepEqual(unsentMails(), []);
  restoreUnsent(gone!);
  assert.equal(unsentMails()[0].subject, "Plan");
});

test("one that is open in a composer is not offered beside it", () => {
  keepUnsent(mail("e"));
  const letGo = holdUnsent("e");
  assert.deepEqual(waitingMails(), []);
  assert.equal(unsentMails().length, 1);
  letGo();
  assert.deepEqual(waitingMails().map((m) => m.id), ["e"]);
});

test("a full browser gives up its copy of the server's answers, never the text", () => {
  local.setItem("mail-verdict-query-cache@ann", "x".repeat(5000));
  local.limit = 5200;
  assert.equal(keepUnsent(mail("f", { bodyHtml: "y".repeat(1000) })), true);
  assert.equal(local.getItem("mail-verdict-query-cache@ann"), null);
  assert.equal(keepUnsent(mail("g", { bodyHtml: "y".repeat(9000) })), false);
  assert.deepEqual(unsentMails().map((m) => m.id), ["f"]);
});

test("on a visit nothing is written to the borrowed computer", () => {
  unbindUser();
  keepForThisVisitOnly(true);
  bindUser("ann", tab);
  keepUnsent(mail("h"));
  assert.equal(local.length, 0);
  assert.equal(unsentMails().length, 1);
  // The visit ends with a composer open, which is taken down after it.
  tab.clear();
  forgetPerson();
  keepUnsent(mail("h"));
  assert.equal(tab.length + local.length, 0);
});

test("it is named by whom it is to and what it is about", () => {
  const names = { "jo@x.example": "Jonas" };
  assert.equal(unsentTitle(mail("i", { origin: "reply", to: ["jo@x.example"], names })), "Reply to Jonas");
  assert.equal(
    unsentTitle(mail("i", { to: ["ann@x.example", "jo@x.example"], typed: { to: "bo" } })),
    "Message to ann@x.example and 2 more",
  );
  assert.equal(unsentTitle(mail("i")), "New message");
  assert.equal(unsentDetail(mail("i", { preview: "Dear Jo" })), "Dear Jo");
});

test("a half-typed recipient is worth keeping, an untouched new mail is not", () => {
  assert.equal(isWorthKeeping(mail("j")), false);
  assert.equal(isWorthKeeping(mail("j", { typed: { cc: "an" } })), true);
  assert.equal(isWorthKeeping(mail("j", { bodyHtml: '<p><img src="cid:1"></p>' })), true);
});

test("files that did not come back are named, each once", () => {
  const kept = mail("k", { fileNames: ["a.pdf", "a.pdf", "b.png"] });
  const there = { attachments: [new File([], "a.pdf")], inlineImages: [] };
  assert.deepEqual(lostFiles(kept, there), ["a.pdf", "b.png"]);
});
