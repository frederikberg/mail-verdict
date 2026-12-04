import { test } from "node:test";
import assert from "node:assert/strict";

// Before any Date exists: the end of a local day is a different UTC
// instant here than on a UTC machine, which is what the UNTIL cases need.
process.env.TZ = "Europe/Berlin";

const { buildRrule, parseRrule, recurrencePresets, sameRule } = await import("./recurrence.ts");

test("the rules the form offers read back unchanged", () => {
  for (const rule of [
    "FREQ=DAILY;INTERVAL=3;COUNT=10",
    "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH",
    "FREQ=MONTHLY;BYDAY=-1FR",
    "FREQ=MONTHLY;BYMONTHDAY=31",
    "FREQ=YEARLY;UNTIL=20300101",
  ]) {
    const parsed = parseRrule(rule);
    assert.ok(parsed?.editable, rule);
    assert.equal(buildRrule(parsed, true), rule);
  }
});

test("a rule the form cannot show is kept exactly as stored", () => {
  const rule = "FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1";
  const parsed = parseRrule(rule);
  assert.equal(parsed?.editable, false);
  assert.equal(buildRrule(parsed!, false), rule);
});

test("a timed series ends after the last local day, and reads back as that day", () => {
  const rule = buildRrule(
    { ...parseRrule("FREQ=WEEKLY;BYDAY=TU")!, end: { kind: "until", date: "2027-03-30" } },
    false,
  );
  // 23:59:59 in Berlin on 30 Mar (summer time) is 21:59:59 UTC.
  assert.equal(rule, "FREQ=WEEKLY;BYDAY=TU;UNTIL=20270330T215959Z");
  assert.deepEqual(parseRrule(rule)?.end, { kind: "until", date: "2027-03-30" });
});

test("every preset is a rule the form can show", () => {
  // The last Friday of a month, the fifth week: no "fifth" preset, a "last" one.
  for (const preset of recurrencePresets(new Date(2026, 9, 30, 10))) {
    assert.ok(parseRrule(preset.rrule)?.editable, preset.label);
  }
});

test("a stored rule with an ignored week start still matches its preset", () => {
  assert.ok(sameRule("FREQ=WEEKLY;BYDAY=TH;WKST=MO", "FREQ=WEEKLY;BYDAY=TH", false));
  assert.ok(!sameRule("FREQ=WEEKLY;BYDAY=TH;COUNT=4", "FREQ=WEEKLY;BYDAY=TH", false));
});
