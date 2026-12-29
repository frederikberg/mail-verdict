import { test } from "node:test";
import assert from "node:assert/strict";
import { questionText } from "./ai-provider-words.ts";

const openai = { address: "api.openai.com", name: "OpenAI" };
const own = { address: "ai.example.org", name: null };

test("the question stays one sentence and one question however many providers there are", () => {
  assert.equal(
    questionText([{ ...openai, purposes: ["spam", "search", "orders"] }]),
    "This server uses OpenAI for the spam check, search by meaning and collecting your orders. " +
      "May your mail be sent there for that?",
  );
  assert.equal(
    questionText([
      { ...openai, purposes: ["spam", "search"] },
      { ...own, purposes: ["assistant"] },
    ]),
    "This server uses OpenAI for the spam check and search by meaning, and ai.example.org for " +
      "the assistant. May your mail be sent there for that?",
  );
});
