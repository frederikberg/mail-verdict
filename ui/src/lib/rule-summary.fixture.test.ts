import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describeRule, summaryText } from "./rule-summary.ts";
import type { StageOut } from "../types/api.ts";

// The same file the server's rule sentence is checked against
// (tests/unit/test_rule_describe.py), so the two wordings cannot drift apart.
const FIXTURE = new URL("../../../tests/fixtures/rule_sentences.json", import.meta.url);

interface Case {
  name: string;
  folders: Record<string, string>;
  stage: StageOut;
  expected: { sentence: string; when: string; then: string; stop: boolean; permanent: boolean };
}

const cases: Case[] = JSON.parse(readFileSync(FIXTURE, "utf8"));

const plain = (parts: { text: string }[]) => parts.map((p) => p.text).join("");

test("the fixture is read", () => {
  assert.ok(cases.length > 50);
});

for (const c of cases) {
  test(`sentence: ${c.name}`, () => {
    const summary = describeRule(c.stage, (id) => c.folders[id]);
    assert.deepEqual(
      {
        sentence: summaryText(summary),
        when: plain(summary.when),
        then: plain(summary.then),
        stop: summary.stop,
        permanent: summary.permanent,
      },
      c.expected,
    );
  });
}
