import { test } from "node:test";
import assert from "node:assert/strict";

import { groupChats, upsertChat } from "./chats.ts";
import { diffWords } from "./word-diff.ts";
import { assistantHref, parseAssistantView } from "./url.ts";
import { draftChatRequest, secretNameProblem, setupDavRequest, setupMailRequest } from "./starters.ts";
import type { ChatSummary } from "../../types/assistant.ts";

function chat(id: string, updated: string, version = 1): ChatSummary {
  return {
    id,
    title: id,
    title_is_auto: true,
    starter_kind: "blank",
    status: "idle",
    preview: "",
    version,
    created_at: updated,
    updated_at: updated,
  };
}

test("a row event moves the chat to its place by last activity, once", () => {
  const list = [chat("a", "2026-12-11T10:00:00Z"), chat("b", "2026-12-11T09:00:00Z")];
  const moved = upsertChat(list, chat("b", "2026-12-11T11:00:00Z", 2));
  assert.deepEqual(moved.map((c) => c.id), ["b", "a"]);
  assert.equal(upsertChat(moved, chat("b", "2026-12-11T08:00:00Z", 1)), moved, "an older row event is ignored");
});

test("chats group into today, this week and earlier by local day", () => {
  const now = new Date(2026, 11, 11, 15, 0);
  const groups = groupChats(
    [
      chat("today", new Date(2026, 11, 11, 0, 5).toISOString()),
      chat("monday", new Date(2026, 11, 7, 9, 0).toISOString()),
      chat("old", new Date(2026, 10, 1).toISOString()),
    ],
    now,
  );
  assert.deepEqual(groups.map((g) => [g.label, g.chats.map((c) => c.id)]), [
    ["Today", ["today"]],
    ["This week", ["monday"]],
    ["Earlier", ["old"]],
  ]);
});

test("every view survives its own address", () => {
  const views = [
    { kind: "chat", chatId: "c1" },
    { kind: "draft", draft: { kind: "blank" } },
    { kind: "draft", draft: { kind: "rule", messageId: null } },
    { kind: "draft", draft: { kind: "rule", messageId: "m1" } },
    { kind: "draft", draft: { kind: "mail", messageId: "m1", intent: "draft_reply" } },
  ] as const;
  for (const view of views) {
    const href = assistantHref(view);
    assert.deepEqual(parseAssistantView(new URL(href, "http://x").searchParams), view, href);
  }
  assert.deepEqual(parseAssistantView(new URLSearchParams("new=mail")), { kind: "none" });
});

test("a mail setup opens from the address alone, a server setup from the person's words", () => {
  const draft = draftChatRequest({ kind: "rule", messageId: "m1" }, "these to Newsletter", "id1");
  assert.equal("secrets" in draft, false);
  const mail = setupMailRequest(" anna@example.com ", "id2");
  assert.equal(mail.starter?.email, "anna@example.com");
  assert.equal(mail.text, undefined);
  const dav = setupDavRequest(" my Nextcloud is cloud.example.org ", "id3");
  assert.equal(dav.text, "my Nextcloud is cloud.example.org");
  assert.equal(dav.starter?.kind, "setup_dav");
});

test("secret names follow the server's rule before anything is sent", () => {
  assert.equal(secretNameProblem("smtp-password", ["password"]), null);
  assert.notEqual(secretNameProblem("SMTP pass", []), null);
  assert.notEqual(secretNameProblem("password", ["password"]), null);
  assert.notEqual(secretNameProblem("-x", []), null);
});

test("only the changed words of a rule sentence are marked", () => {
  const { before, after } = diffWords("If sender is a@x.org, move to Inbox", "If sender is a@x.org, move to Newsletters");
  assert.deepEqual(before.filter((p) => p.changed).map((p) => p.text.trim()), ["Inbox"]);
  assert.deepEqual(after.filter((p) => p.changed).map((p) => p.text.trim()), ["Newsletters"]);
  assert.equal(after.map((p) => p.text).join(""), "If sender is a@x.org, move to Newsletters");
});
