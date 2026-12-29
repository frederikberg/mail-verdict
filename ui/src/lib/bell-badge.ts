/** The alert kinds that are new mail: a message, and the one line for all that
 * waited while the server was locked. Every other kind -- a send stuck on its
 * way out, and any kind added later -- is a system notification: listed
 * under System. What the badge counts is decided by the server
 * (GET /api/alerts/badge), not here. */
export const MAIL_ALERT_KIND = "mail";
const MAIL_ALERT_KINDS: readonly string[] = [MAIL_ALERT_KIND, "mail_summary"];

export function isMailAlertKind(kind: string): boolean {
  return MAIL_ALERT_KINDS.includes(kind);
}
