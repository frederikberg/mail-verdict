import { test } from "node:test";
import assert from "node:assert/strict";

import { launchTarget, viewOnOpen } from "./dock.ts";

const ask = { kind: "mail", messageId: "m1", intent: "ask" } as const;

test("a chat started from a mail opens in the dock on a wide screen and as a page on a phone", () => {
  assert.deepEqual(launchTarget(true, ask), { kind: "dock", view: { kind: "draft", draft: ask } });
  assert.deepEqual(launchTarget(false, ask), { kind: "page" });
});

test("opening the dock keeps what it showed, and otherwise asks about the open mail", () => {
  const chat = { kind: "chat", chatId: "c1" } as const;
  assert.deepEqual(viewOnOpen(chat, "m2"), chat);
  assert.deepEqual(viewOnOpen({ kind: "none" }, "m2"), {
    kind: "draft",
    draft: { kind: "mail", messageId: "m2", intent: "ask" },
  });
  assert.deepEqual(viewOnOpen({ kind: "none" }, null), { kind: "none" });
});
