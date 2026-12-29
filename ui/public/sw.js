// MailVerdict's service worker.
//
// Three jobs, and nothing else: raise a notification for a push message (or
// withdraw the ones the server no longer holds live), focus (or open) the app
// when that notification is clicked, and unlock the server when a push says it
// waits for a device (docs/unlock.md). It caches nothing -- offline
// support is a separate decision, and every "rebuild needs a restart" trap
// this application already has would be far worse layered under a cache
// this file does not manage.
//
// A push message is `{title, body, url, tag: alert id, kind, ...}`, the
// alert's own words (push/send.py). The calendar kinds carry more: a
// reminder names its occurrence (object_id, recurrence_id) and a video
// meeting link, an invitation what it is (invitation: new, change,
// cancellation) and, when it reached a calendar, its event. Their tap opens
// where the person acts on them: the event itself, centred in the calendar,
// for a reminder and for a new invitation in a calendar (its answer is
// there); the invitation mail, whose card applies a change or a
// cancellation or files the invitation, for every other one.

self.addEventListener("install", () => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("push", (event) => {
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch {
    payload = {};
  }
  if (payload.type === "read-sync") {
    // Mail read elsewhere: withdraw its notifications, raise nothing.
    const resolved = new Set(payload.resolved || []);
    event.waitUntil(
      self.registration
        .getNotifications()
        .then((shown) => shown.filter((n) => resolved.has(n.tag)).forEach((n) => n.close())),
    );
    return;
  }
  if (payload.wake === "keys") {
    event.waitUntil(unlockAndSay(payload));
    return;
  }
  event.waitUntil(
    (async () => {
      // A window already showing what the notification would open (the
      // chat a waiting card is in) needs no notification: the person is
      // looking at it.
      if (!(payload.url && (await isOnScreen(payload.url)))) {
        const shown = notificationFor(payload);
        await self.registration.showNotification(shown.title, shown.options);
      }
      // A browser is never sent a read-sync, so each push is the moment to
      // close what the server dismissed since: mail read elsewhere, a
      // reminder whose event is over, an invitation answered.
      await closeDismissed();
    })(),
  );
});

// A browser gives a push some thirty seconds; the notification it insists on
// has to be up before they are over.
const UNLOCK_WITHIN_MS = 18000;

// The server lost everybody's keys and this browser holds a way in: shows it
// with its cookie, then says what came of it. The notification replaces the
// one of the step before and is withdrawn by its tag.
async function unlockAndSay(payload) {
  const outcome = await unlock();
  const words = {
    opened: "Mail is arriving again. There is nothing to do.",
    refused: "Open MailVerdict to keep receiving mail.",
    "no-answer": payload.step === "quiet"
      ? "Catching up after a restart. This continues by itself."
      : "Open MailVerdict to keep receiving mail.",
  };
  await self.registration.showNotification("MailVerdict", {
    body: words[outcome],
    tag: payload.tag || "mv-unlock",
    silent: outcome === "opened" || payload.step === "quiet",
    data: { url: "/", link: null },
    icon: "/icon-192.png",
  });
}

async function unlock() {
  const until = Date.now() + UNLOCK_WITHIN_MS;
  for (let wait = 500; Date.now() < until; wait = Math.min(wait * 2, 4000)) {
    try {
      const res = await fetch("/api/unlock", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: "{}",
        signal: AbortSignal.timeout(Math.max(until - Date.now(), 1)),
      });
      if (res.ok) return "opened";
      // Only this very answer means that this browser has no way in.
      if (res.status === 403) {
        const body = await res.json().catch(() => null);
        if (body && body.detail === "refused") return "refused";
      }
    } catch {
      // The server is still starting, or there is no network.
    }
    await new Promise((resolve) => setTimeout(resolve, wait));
  }
  return "no-answer";
}

function notificationFor(payload) {
  const url = openUrl(payload);
  const options = {
    body: payload.body || undefined,
    tag: payload.tag || undefined,
    data: { url, link: null },
    icon: "/icon-192.png",
  };
  if (payload.kind === "reminder" && isWebLink(payload.link)) {
    options.data.link = payload.link;
    options.actions = [{ action: "join", title: "Join" }];
  }
  return { title: payload.title || "MailVerdict", options };
}

// Where a tap leads. The calendar reads `event` and `occurrence` and opens
// that event (lib/calendar-url.ts, withCalendarEvent and
// parseCalendarEvent, are the same parameters on the app's side).
function openUrl(payload) {
  const base = payload.url || "/";
  if (!payload.object_id) return base;
  if (payload.kind === "reminder") return withEvent(base, payload);
  if (payload.kind === "invitation" && payload.invitation === "new" && payload.start) {
    return withEvent(`/calendar?view=day&date=${localDay(payload.start, payload.all_day)}`, payload);
  }
  return base;
}

function withEvent(url, payload) {
  const target = new URL(url, self.location.origin);
  target.searchParams.set("event", payload.object_id);
  if (payload.recurrence_id) target.searchParams.set("occurrence", payload.recurrence_id);
  return target.pathname + target.search;
}

// The day an instant falls on here, as yyyy-mm-dd; an all-day start is
// midnight UTC of its own day.
function localDay(iso, allDay) {
  const d = new Date(iso);
  const parts = allDay
    ? [d.getUTCFullYear(), d.getUTCMonth() + 1, d.getUTCDate()]
    : [d.getFullYear(), d.getMonth() + 1, d.getDate()];
  return parts.map((n, i) => String(n).padStart(i === 0 ? 4 : 2, "0")).join("-");
}

function isWebLink(link) {
  if (typeof link !== "string") return false;
  try {
    const parsed = new URL(link);
    return parsed.protocol === "https:" || parsed.protocol === "http:";
  } catch {
    return false;
  }
}

const ALERT_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// Closes every shown notification whose alert the server reports gone or
// dismissed (POST /api/alerts/lookup answers for every kind). Best-effort:
// a refused or failed lookup leaves them as they are.
async function closeDismissed() {
  try {
    const shown = (await self.registration.getNotifications()).filter(
      (n) => n.tag && ALERT_ID.test(n.tag),
    );
    if (shown.length === 0) return;
    const ids = [...new Set(shown.map((n) => n.tag))].slice(0, 200);
    const res = await fetch("/api/alerts/lookup", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids }),
    });
    if (!res.ok) return;
    const live = new Set(
      (await res.json()).filter((a) => a.dismissed_at === null).map((a) => a.id),
    );
    for (const n of shown) {
      if (ids.includes(n.tag) && !live.has(n.tag)) n.close();
    }
  } catch {
    // Nothing more to do; the next push tries again.
  }
}

// Whether a focused, visible window already shows `url`. Each window is
// asked, because the chat in the assistant dock is not in its address; one
// that does not answer in time (an older build, one still loading) is judged
// by its address.
async function isOnScreen(url) {
  const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
  const answers = windows
    .filter((c) => c.focused && c.visibilityState === "visible")
    .map(
      (c) =>
        new Promise((resolve) => {
          const channel = new MessageChannel();
          const timer = setTimeout(() => {
            const shown = new URL(c.url);
            resolve(shown.pathname + shown.search === url);
          }, 500);
          channel.port1.onmessage = (event) => {
            clearTimeout(timer);
            resolve(event.data === true);
          };
          c.postMessage({ type: "mailverdict:shows-url", url }, [channel.port2]);
        }),
    );
  return (await Promise.all(answers)).some(Boolean);
}

// An open window is asked to open the URL itself -- the same in-app path a
// click in the bell takes, so nothing reloads. A window that does not
// answer in time (an older build, one still loading) is navigated instead.
function askClientToOpen(client, url) {
  return new Promise((resolve) => {
    const channel = new MessageChannel();
    const timer = setTimeout(() => resolve(false), 1500);
    channel.port1.onmessage = () => {
      clearTimeout(timer);
      resolve(true);
    };
    client.postMessage({ type: "mailverdict:open-url", url }, [channel.port2]);
  });
}

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const data = event.notification.data || {};
  if (event.action === "join" && data.link) {
    event.waitUntil(self.clients.openWindow(data.link));
    return;
  }
  const url = data.url || "/";
  event.waitUntil(
    (async () => {
      const clientsList = await self.clients.matchAll({
        type: "window",
        includeUncontrolled: true,
      });
      const client = clientsList.find((c) => c.focused) || clientsList[0];
      if (!client) {
        await self.clients.openWindow(url);
        return;
      }
      if ("focus" in client) {
        try {
          await client.focus();
        } catch {
          // Opening the message in it is still most of the value.
        }
      }
      if (await askClientToOpen(client, url)) return;
      if ("navigate" in client) {
        try {
          await client.navigate(url);
        } catch {
          // Focusing the existing window is still most of the value.
        }
      }
    })(),
  );
});
