/**
 * public/sw.js run as it is, in a context standing in for a service
 * worker: what it shows for a push of each calendar kind, where a tap on
 * it leads, and which shown notifications it closes. The push messages
 * are built from the server's own envelope fixtures the way push/send.py
 * builds a browser's message: the alert's words and keys, `tag` = its id.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import vm from "node:vm";

const UI_ROOT = path.resolve(import.meta.dirname, "../..");
const SW_SOURCE = readFileSync(path.join(UI_ROOT, "public/sw.js"), "utf8");
const FIXTURES = path.join(UI_ROOT, "../tests/fixtures");

/** The Web Push message the server sends a browser for a fixture's alert. */
function webPushMessage(fixture: string): Record<string, unknown> {
  const raw = JSON.parse(readFileSync(path.join(FIXTURES, fixture), "utf8"));
  const plain = JSON.parse(raw.plaintext);
  // Keys only the sealed envelope carries for a phone.
  for (const key of ["v", "badge", "resolved", "account_id", "folder_id", "message_id"]) delete plain[key];
  const { alert_id: tag, ...rest } = plain;
  return { ...rest, tag };
}

interface Shown {
  title: string;
  options: { body?: string; tag?: string; data: { url: string; link: string | null }; actions?: { action: string }[] };
  closed: boolean;
}

function serviceWorker(opts: { live?: string[]; lookup?: "fails" } = {}) {
  const handlers: Record<string, (event: unknown) => void> = {};
  const shown: Shown[] = [];
  const lookups: string[][] = [];
  const opened: string[] = [];
  const self = {
    location: { origin: "https://mail.example" },
    addEventListener: (type: string, fn: (event: unknown) => void) => {
      handlers[type] = fn;
    },
    skipWaiting: () => {},
    registration: {
      showNotification: async (title: string, options: Shown["options"]) => {
        shown.push({ title, options, closed: false });
      },
      getNotifications: async () =>
        shown
          .filter((s) => !s.closed)
          .map((s) => ({ tag: s.options.tag, close: () => { s.closed = true; } })),
    },
    clients: {
      matchAll: async () => [],
      openWindow: async (url: string) => {
        opened.push(url);
      },
      claim: async () => {},
    },
  };
  const fetch = async (url: string, init: { body: string }) => {
    assert.equal(url, "/api/alerts/lookup");
    const ids: string[] = JSON.parse(init.body).ids;
    lookups.push(ids);
    if (opts.lookup === "fails") return { ok: false, json: async () => [] };
    return {
      ok: true,
      json: async () => ids.filter((id) => (opts.live ?? ids).includes(id)).map((id) => ({ id, dismissed_at: null })),
    };
  };
  vm.runInNewContext(SW_SOURCE, { self, fetch, URL, setTimeout, clearTimeout, MessageChannel });

  async function dispatch(type: string, event: Record<string, unknown>) {
    let work: Promise<unknown> = Promise.resolve();
    handlers[type]({ ...event, waitUntil: (p: Promise<unknown>) => { work = p; } });
    await work;
  }
  return {
    shown,
    lookups,
    opened,
    push: (message: Record<string, unknown>) =>
      dispatch("push", { data: { json: () => message } }),
    click: (notification: Shown, action = "") =>
      dispatch("notificationclick", {
        action,
        notification: { data: notification.options.data, close: () => {} },
      }),
  };
}

test("a reminder shows its words and opens the event at its occurrence", async () => {
  const sw = serviceWorker();
  const message = webPushMessage("push_envelope_reminder_v1.json");
  await sw.push(message);
  const [reminder] = sw.shown;
  assert.equal(reminder.title, "Dentist");
  assert.equal(reminder.options.body, message.body);
  assert.equal(reminder.options.tag, message.tag);
  assert.equal(
    reminder.options.data.url,
    `/calendar?view=day&date=2026-12-21&event=${message.object_id}`,
  );
  await sw.click(reminder);
  assert.deepEqual(sw.opened, [reminder.options.data.url]);
});

test("a reminder of one occurrence opens that occurrence", async () => {
  const sw = serviceWorker();
  await sw.push({ ...webPushMessage("push_envelope_reminder_v1.json"), recurrence_id: "20261221T140000Z" });
  assert.match(sw.shown[0].options.data.url, /&occurrence=20261221T140000Z$/);
});

test("a reminder with a video meeting offers Join, which opens the meeting", async () => {
  const sw = serviceWorker();
  await sw.push({ ...webPushMessage("push_envelope_reminder_v1.json"), link: "https://meet.example/abc" });
  const [reminder] = sw.shown;
  assert.deepEqual(JSON.parse(JSON.stringify(reminder.options.actions ?? null)), [{ action: "join", title: "Join" }]);
  await sw.click(reminder, "join");
  assert.deepEqual(sw.opened, ["https://meet.example/abc"]);
});

test("a reminder without a link, or with one that is not a web address, has no Join", async () => {
  const sw = serviceWorker();
  await sw.push({ ...webPushMessage("push_envelope_reminder_v1.json"), link: null });
  await sw.push({ ...webPushMessage("push_envelope_reminder_v1.json"), link: "javascript:alert(1)" });
  assert.deepEqual(sw.shown.map((s) => s.options.actions), [undefined, undefined]);
});

test("a new invitation in a calendar shows who, what, when and the overlap, and opens its event", async () => {
  const sw = serviceWorker();
  const message = webPushMessage("push_envelope_invitation_v1.json");
  await sw.push(message);
  const [invitation] = sw.shown;
  assert.equal(invitation.title, "Mira Klein invited you");
  assert.equal(invitation.options.body, message.body);
  const url = new URL(invitation.options.data.url, "https://mail.example");
  assert.equal(url.pathname, "/calendar");
  assert.equal(url.searchParams.get("event"), message.object_id);
  assert.match(url.searchParams.get("date") ?? "", /^2026-12-2[01]$/);
});

test("a change, a cancellation and an invitation in no calendar open their mail", async () => {
  const sw = serviceWorker();
  const message = webPushMessage("push_envelope_invitation_v1.json");
  const { object_id: _object, recurrence_id: _occurrence, ...unfiled } = message;
  await sw.push({ ...message, invitation: "change" });
  await sw.push({ ...message, invitation: "cancellation" });
  await sw.push(unfiled);
  assert.deepEqual(
    sw.shown.map((s) => s.options.data.url),
    [message.url, message.url, message.url],
  );
});

test("a push closes every shown notification the server no longer holds live", async () => {
  const live = webPushMessage("push_envelope_invitation_v1.json");
  const sw = serviceWorker({ live: [live.tag as string] });
  const stale = webPushMessage("push_envelope_reminder_v1.json");
  // The first push's own lookup reports nothing live but the invitation,
  // which has not arrived yet: the reminder it raised closes again.
  await sw.push(stale);
  await sw.push(live);
  assert.deepEqual(sw.shown.map((s) => [s.title, s.closed]), [["Dentist", true], ["Mira Klein invited you", false]]);
  assert.deepEqual(sw.lookups.at(-1), [live.tag]);
});

test("a lookup the server refuses closes nothing", async () => {
  const sw = serviceWorker({ lookup: "fails" });
  await sw.push(webPushMessage("push_envelope_reminder_v1.json"));
  assert.equal(sw.shown[0].closed, false);
});
