import { test } from "node:test";
import assert from "node:assert/strict";

import { showAssistantView } from "./navigation.ts";

test("changing the view writes history with no data, so Next updates useSearchParams", () => {
  const data: unknown[] = [];
  const history = {
    // The state Next leaves on its own entries: passed along, its marker
    // makes Next ignore the write and the screen stays where it was.
    state: { __NA: true },
    pushState: (d: unknown) => data.push(d),
    replaceState: (d: unknown) => data.push(d),
  };
  const g = globalThis as { window?: unknown };
  const previous = g.window;
  g.window = { history };
  try {
    showAssistantView({ kind: "chat", chatId: "c1" });
    showAssistantView({ kind: "chat", chatId: "c2" }, "replace");
  } finally {
    g.window = previous;
  }
  assert.deepEqual(data, [null, null]);
});
