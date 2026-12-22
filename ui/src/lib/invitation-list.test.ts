import { test } from "node:test";
import assert from "node:assert/strict";
import {
  groupInvitations,
  invitationLine,
  invitationRefresh,
  invitationTarget,
  overlapLine,
} from "./invitation-list.ts";
import type { InvitationItem } from "@/types/api";

function item(over: Partial<InvitationItem>): InvitationItem {
  return {
    item: "event:obj",
    kind: "needs_answer",
    status: null,
    message_id: null,
    method: null,
    uid: "uid",
    summary: "Quarterly planning",
    start: "2026-12-21T14:30:00Z",
    end: "2026-12-21T15:30:00Z",
    all_day: false,
    old_start: null,
    old_end: null,
    organizer: { email: "mira@example.com", cn: "Mira Klein" },
    from_addr: "mira@example.com",
    object_id: "obj",
    recurrence_id: null,
    calendar_id: "cal",
    rrule: null,
    error: null,
    overlaps: [],
    set_aside: false,
    from_spam: false,
    ...over,
  };
}

const answer = item({ item: "event:a", object_id: "a", recurrence_id: "20261221T143000Z" });
const change = item({
  item: "mail:acc:1", kind: "pending_review", status: "pending_review", method: "REQUEST",
  message_id: "m1", old_start: "2026-12-20T09:00:00Z", old_end: "2026-12-20T10:00:00Z",
});
const cancel = item({
  item: "mail:acc:2", kind: "pending_review", status: "pending_review", method: "CANCEL", message_id: "m2",
});
const unfiled = item({
  item: "mail:acc:3", kind: "unfiled", status: "unlinked", message_id: "m3", object_id: null, calendar_id: null,
});

test("the three kinds each land in their own section, in the order a person answers them", () => {
  const { sections } = groupInvitations([unfiled, change, answer, cancel]);
  assert.deepEqual(
    sections.map((s) => [s.kind, s.items.map((i) => i.item)]),
    [
      ["needs_answer", ["event:a"]],
      ["pending_review", ["mail:acc:1", "mail:acc:2"]],
      ["unfiled", ["mail:acc:3"]],
    ],
  );
});

test("set aside and spam items leave the sections, each into its own folded group", () => {
  const aside = item({ item: "event:b", set_aside: true });
  const spam = item({ item: "event:c", from_spam: true, set_aside: true });
  const groups = groupInvitations([answer, aside, spam]);
  assert.deepEqual(groups.sections.flatMap((s) => s.items.map((i) => i.item)), ["event:a"]);
  assert.deepEqual(groups.setAside.map((i) => i.item), ["event:b"]);
  // A spam item is never counted, set aside or not.
  assert.deepEqual(groups.fromSpam.map((i) => i.item), ["event:c"]);
});

test("an answer owed opens its event at the occurrence; the other kinds open their mail", () => {
  const target = invitationTarget(answer);
  assert.equal(target?.kind, "event");
  if (target?.kind === "event") {
    assert.equal(target.objectId, "a");
    assert.equal(target.recurrenceId, "20261221T143000Z");
    assert.equal(target.date.getTime(), new Date("2026-12-21T14:30:00Z").getTime());
  }
  for (const mailItem of [change, cancel, unfiled]) {
    assert.deepEqual(invitationTarget(mailItem), { kind: "mail", messageId: mailItem.message_id });
  }
});

test("a change shows the time held now and the time proposed; a cancellation says so", () => {
  const now = new Date("2026-12-01T00:00:00Z");
  const line = invitationLine(change, now);
  assert.ok(line.includes("→"), line);
  assert.notEqual(line.split("→")[0], line.split("→")[1]);
  assert.match(invitationLine(cancel, now), /^Cancelled: /);
});

test("an overlap names the first event and how many more", () => {
  const overlap = (summary: string) => ({
    object_id: summary, recurrence_id: null, summary, start: "", end: "", calendar_id: "cal",
  });
  assert.equal(overlapLine(answer), null);
  assert.match(overlapLine(item({ overlaps: [overlap("Dentist")] })) ?? "", /Dentist/);
  assert.match(overlapLine(item({ overlaps: [overlap("Dentist"), overlap("Gym")] })) ?? "", /Dentist.*1 more/);
});

test("the count is taken from a live event or a set-aside answer, and read again after a calendar change", () => {
  assert.deepEqual(invitationRefresh("calendar.invitations", { count: 3 }), {
    count: 3, refetchCount: false, refetchList: true,
  });
  assert.deepEqual(invitationRefresh("set-aside", { count: 0 }), {
    count: 0, refetchCount: false, refetchList: true,
  });
  // calendar.object carries no count: whatever changed is asked again.
  assert.deepEqual(invitationRefresh("calendar.object", { count: 9 }), {
    count: null, refetchCount: true, refetchList: true,
  });
  // A payload without a number is never written as a count.
  assert.deepEqual(invitationRefresh("calendar.invitations", null), {
    count: null, refetchCount: true, refetchList: true,
  });
});
