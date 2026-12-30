import { test } from "node:test";
import assert from "node:assert/strict";
import { doneSentence } from "./action-words.ts";

const one = { count: 1, wholeConversations: false, conversationSize: 1, moves: true } as const;

test("a move names where the mail went", () => {
  assert.equal(doneSentence({ ...one, action: "move", folderName: "Newsletter" }), "Moved to Newsletter");
  assert.equal(doneSentence({ ...one, action: "spam" }), "Moved to Junk");
});

test("within a conversation it says whether one mail or all of it went", () => {
  assert.equal(doneSentence({ ...one, action: "archive", conversationSize: 3 }), "This mail moved to Archive");
  assert.equal(
    doneSentence({ ...one, action: "archive", conversationSize: 3, wholeConversations: true }),
    "Conversation moved to Archive",
  );
  assert.equal(
    doneSentence({ ...one, action: "spam", count: 3, wholeConversations: true }),
    "3 conversations moved to Junk",
  );
});

test("a ruling that moves nothing does not claim a move", () => {
  assert.equal(doneSentence({ ...one, action: "spam", moves: false }), "Marked as spam");
});
