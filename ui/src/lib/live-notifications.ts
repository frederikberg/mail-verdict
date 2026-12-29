/**
 * Raising a system notification for an alert, and closing the ones already
 * shown whose alert is no longer live -- the latter used by use-sse.ts's
 * alert.dismissed handler (read elsewhere, archived, dismissed, a reminder
 * whose event is over), rather than leaving them until the reader dismisses
 * them by hand.
 *
 * There is no id on alert.dismissed itself to close a specific
 * notification by (it is a broadcast telling every open page to refresh,
 * see alerts/resolve.py) -- so the caller asks the server about every
 * notification still shown (POST /alerts/lookup, which answers for every
 * kind, the calendar kinds the bell never lists included) and closes
 * whatever it reports gone or dismissed. That also self-heals regardless
 * of which event triggered it, or how many alerts changed in between.
 */

const ALERT_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** The shown tags that name an alert, once each -- what a lookup asks
 * about. A tag that is not an alert id was raised by something else and is
 * left alone. Pure, like everything here the tests reach. */
export function alertTags(shownTags: readonly string[]): string[] {
  return [...new Set(shownTags)].filter((tag) => ALERT_ID.test(tag));
}

/** Which of `asked` to close: every one the lookup did not return, or
 * returned dismissed. */
export function tagsToClose(
  asked: readonly string[],
  found: readonly { id: string; dismissed_at: string | null }[],
): string[] {
  const live = new Set(found.filter((a) => a.dismissed_at === null).map((a) => a.id));
  return asked.filter((tag) => !live.has(tag));
}

/** Whether this page raises a notification itself for an `alert.new`.
 * Never for the calendar kinds: a browser gets those only as a push behind
 * its own switches (public/sw.js). Never for mail on a browser that takes
 * invitations either: the server pushes such a browser either the mail
 * alert or the invitation that stands in for it, and only the push knows
 * which, so a page raising the mail alert too would show both. */
export function pageRaisesAlert(alert: {
  kind: string | null | undefined;
  folderAllowed: boolean;
  takesInvitations: boolean;
}): boolean {
  if (alert.kind === "reminder" || alert.kind === "invitation") return false;
  // The page asks about a waiting device by itself, over whatever is open.
  if (alert.kind === "device_approval" && document.visibilityState === "visible") return false;
  if (alert.takesInvitations && (alert.kind ?? "mail") === "mail") return false;
  return alert.folderAllowed;
}

/** In-page Notification() instances created directly (not through the
 * service worker's showNotification, which push uses) -- keyed by tag,
 * the only way to close one later since there is no Notification.get(). */
const pageNotifications = new Map<string, Notification>();

export function trackPageNotification(tag: string, notification: Notification): void {
  pageNotifications.set(tag, notification);
  notification.addEventListener("close", () => pageNotifications.delete(tag));
}

/** The icon a push notification is raised with in public/sw.js, repeated
 * here so an alert looks the same whichever route raised it. */
const ALERT_ICON = "/icon-192.png";

/** The chat the assistant dock shows right now, null when the dock is
 * closed, hidden or on something else. The dock is not in the URL, so the
 * page cannot tell from its address that a chat is on screen. */
let dockChatId: string | null = null;

export function setDockChat(chatId: string | null): void {
  dockChatId = chatId;
}

/** Whether `url`, an alert's, opens the chat the dock shows. Pure. */
export function urlIsDockChat(url: string, chatId: string | null): boolean {
  if (!chatId) return false;
  const target = new URL(url, "http://local");
  return target.pathname === "/assistant" && target.searchParams.get("chat") === chatId;
}

/** Whether this page, focused and visible, already shows what an alert's
 * url opens -- the chat a waiting card is in, on the Assistant page or in
 * the dock -- so a notification for it would only interrupt. public/sw.js
 * asks each window this through ServiceWorkerNavigation. */
export function alertIsOnScreen(url: string | null | undefined): boolean {
  if (!url || typeof document === "undefined") return false;
  if (document.visibilityState !== "visible" || !document.hasFocus()) return false;
  return window.location.pathname + window.location.search === url || urlIsDockChat(url, dockChatId);
}

/** The one notification a browser shows for a server that waits for a device
 * (public/sw.js). The server cannot take it back from a browser, so the page
 * does once it knows that the server is unlocked. */
const WAKE_TAG = "mv-unlock";

export function closeWakeNotice(): void {
  void closeNotifications(new Set([WAKE_TAG]));
}

/** What an alert needs to become a system notification. The id is the
 * tag, and the only handle there is for closing it again later. */
export interface AlertNotification {
  id?: string;
  title: string;
  body?: string;
  url?: string;
}

/**
 * Raises a system notification for a new alert, through the service
 * worker wherever this browser has one registered.
 *
 * Which route raises it is not cosmetic. A push raises its notification
 * from the service worker, and a browser holding a push subscription
 * necessarily has a registration -- so on such a browser the same alert
 * is raised twice, once from the SSE event that brings it here and once
 * from the push a moment later. Sharing a tag is what collapses those
 * two into one, and a tag only does that between notifications of the
 * same kind: one constructed as `new Notification` and one shown through
 * a registration are different kinds, and both stay on screen. Going
 * through the registration whenever there is one puts both on the same
 * side of that line.
 *
 * A browser without a registration receives no push either (see
 * use-push.ts, which registers only while subscribing), so raising it
 * directly there cannot duplicate anything.
 */
export async function showAlertNotification(alert: AlertNotification): Promise<void> {
  const options: NotificationOptions = {
    body: alert.body,
    tag: alert.id,
    icon: ALERT_ICON,
    data: { url: alert.url || "/" },
  };

  try {
    const registration =
      typeof navigator !== "undefined" && "serviceWorker" in navigator
        ? await navigator.serviceWorker.getRegistration("/")
        : undefined;

    if (registration) {
      // Clicking it is handled by the service worker's notificationclick,
      // the same path a push notification's click already takes.
      await registration.showNotification(alert.title, options);
      return;
    }

    const notification = new Notification(alert.title, options);
    if (alert.id) trackPageNotification(alert.id, notification);
    notification.onclick = () => {
      window.focus();
      if (alert.url) window.location.href = alert.url;
      notification.close();
    };
  } catch {
    // Best-effort, and awaited by nobody: a browser that refuses to
    // raise it still has the bell, which the caller refreshed first.
  }
}

/** The tags of every notification this browser shows -- raised directly
 * by this page, or by the service worker from a push. Best-effort: no
 * Notification API or no registration just means none from that route. */
export async function shownNotificationTags(): Promise<string[]> {
  const tags = [...pageNotifications.keys()];
  if (typeof navigator === "undefined" || !("serviceWorker" in navigator)) return tags;
  try {
    const registration = await navigator.serviceWorker.getRegistration("/");
    for (const n of (await registration?.getNotifications()) ?? []) {
      if (n.tag) tags.push(n.tag);
    }
  } catch {
    // The browser refused -- nothing more to report.
  }
  return tags;
}

/** Closes every shown notification carrying one of `tags`. */
export async function closeNotifications(tags: ReadonlySet<string>): Promise<void> {
  for (const tag of tags) {
    pageNotifications.get(tag)?.close();
    pageNotifications.delete(tag);
  }
  if (tags.size === 0 || typeof navigator === "undefined" || !("serviceWorker" in navigator)) return;
  try {
    const registration = await navigator.serviceWorker.getRegistration("/");
    for (const n of (await registration?.getNotifications()) ?? []) {
      if (n.tag && tags.has(n.tag)) n.close();
    }
  } catch {
    // No active registration, or the browser refused -- nothing else to do.
  }
}
