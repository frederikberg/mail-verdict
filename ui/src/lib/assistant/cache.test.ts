import { test } from "node:test";
import assert from "node:assert/strict";
import { QueryClient } from "@tanstack/react-query";

import { applyChatDeletedEvent, applyChatEvent, applyItemEvent, assistantKeys } from "./cache.ts";
import { windowFromNewest, type TranscriptWindow } from "./items.ts";
import { assistantText, userMessage } from "./fixtures.ts";
import type { ChatList, ChatSummary } from "../../types/assistant.ts";

const CHAT = "00000000-0000-4000-8000-000000000001";

function row(id: string, updated: string, status = "idle", version = 1): ChatSummary {
  return { id, title: id, title_is_auto: true, starter_kind: "blank", status, preview: "", version, created_at: updated, updated_at: updated };
}

test("a live item lands in its chat's transcript by version", () => {
  const qc = new QueryClient();
  const text = assistantText(2, "Hel");
  qc.setQueryData<TranscriptWindow>(assistantKeys.items(CHAT), windowFromNewest({ items: [userMessage(1), text], version: 2 }));
  applyItemEvent(qc, { chat_id: CHAT, item: { ...text, version: 4, text: "Hello" } });
  applyItemEvent(qc, { chat_id: CHAT, item: { ...text, version: 3, text: "Hell" } });
  const w = qc.getQueryData<TranscriptWindow>(assistantKeys.items(CHAT))!;
  assert.equal((w.items[1] as typeof text).text, "Hello");
  // A chat nobody holds is not created from one event.
  applyItemEvent(qc, { chat_id: "other", item: text });
  assert.equal(qc.getQueryData(assistantKeys.items("other")), undefined);
});

test("row events move, add and remove chats in the loaded list", () => {
  const qc = new QueryClient();
  const pages = {
    pages: [
      { chats: [row("a", "2026-12-11T10:00:00Z"), row("b", "2026-12-11T09:00:00Z")], next_cursor: "p2" },
      { chats: [row("c", "2026-12-10T09:00:00Z")], next_cursor: null },
    ] as ChatList[],
    pageParams: [null, "p2"],
  };
  qc.setQueryData(assistantKeys.chats(""), pages);
  applyChatEvent(qc, { chat: row("c", "2026-12-11T12:00:00Z", "waiting", 2) });
  applyChatEvent(qc, { chat: row("new", "2026-12-11T11:00:00Z") });
  applyChatDeletedEvent(qc, { chat_id: "a" });
  const data = qc.getQueryData<{ pages: ChatList[]; pageParams: unknown[] }>(assistantKeys.chats(""))!;
  const all = data.pages.flatMap((p) => p.chats.map((c) => c.id));
  assert.deepEqual(all, ["c", "new", "b"]);
  assert.equal(data.pages.at(-1)!.next_cursor, null, "paging continues where the server left off");
  assert.equal(data.pageParams.length, 2);
});

test("the waiting count is read again when a chat stops waiting, whatever the chat list holds", () => {
  const answered = row("a", "2026-12-11T10:05:00Z", "running", 3);
  const lists: Record<string, ChatSummary[] | null> = {
    "never loaded": null,
    "already read again": [answered],
    "still waiting": [row("a", "2026-12-11T10:00:00Z", "waiting", 2)],
  };
  for (const [name, chats] of Object.entries(lists)) {
    const qc = new QueryClient();
    if (chats) qc.setQueryData(assistantKeys.chats(""), { pages: [{ chats, next_cursor: null }], pageParams: [null] });
    qc.setQueryData(assistantKeys.state, { waiting_chats: 1 });
    applyChatEvent(qc, { chat: answered });
    assert.equal(qc.getQueryState(assistantKeys.state)!.isInvalidated, true, name);

    qc.setQueryData(assistantKeys.state, { waiting_chats: 1 });
    applyChatDeletedEvent(qc, { chat_id: "a" });
    assert.equal(qc.getQueryState(assistantKeys.state)!.isInvalidated, true, `${name}, deleted`);
  }
});
