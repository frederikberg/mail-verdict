import { test } from "node:test";
import assert from "node:assert/strict";
import { findMeetingLink, splitLinks } from "./links.ts";

test("a link keeps none of the sentence around it", () => {
  assert.deepEqual(splitLinks("Google Meet (see https://meet.google.com/wrn-gyxs-jai)."), [
    { text: "Google Meet (see " },
    { url: "https://meet.google.com/wrn-gyxs-jai" },
    { text: ")." },
  ]);
});

test("the meeting link is found by its host, not by a lookalike", () => {
  assert.equal(
    findMeetingLink("https://meet.google.com.evil.example/x", "Join: https://zoom.us/j/1")?.url,
    "https://zoom.us/j/1",
  );
  assert.equal(findMeetingLink("Room 3, https://example.com/map"), null);
});
