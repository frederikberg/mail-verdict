/**
 * The requests that open a chat from somewhere in the app. The server turns
 * the starter into the assistant's instruction; the client only says where
 * the chat came from, and for a setup the person's first message, which
 * they see in the chat as their own.
 */

import type { ChatCreateRequest, MailIntent, SecretInput } from "@/types/assistant";

/** The device's time zone, which the assistant reads dates in. */
export function deviceTimezone(): string | null {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone ?? null;
  } catch {
    return null;
  }
}

/** A fresh id for one attempt, so a repeated request is answered with what
 * the first one made. */
export function newClientId(): string {
  return crypto.randomUUID();
}

export type DraftStarter =
  | { kind: "blank" }
  | { kind: "mail"; messageId: string; intent: MailIntent }
  | { kind: "rule"; messageId: string | null };

/** The chat a draft becomes when its first message is sent. */
export function draftChatRequest(draft: DraftStarter, text: string, clientId: string): ChatCreateRequest {
  const starter =
    draft.kind === "blank"
      ? { kind: "blank" as const }
      : draft.kind === "mail"
        ? { kind: "mail" as const, message_id: draft.messageId, intent: draft.intent }
        : { kind: "rule" as const, message_id: draft.messageId };
  return { starter, text, timezone: deviceTimezone(), client_id: clientId };
}

/** The first message of a setup chat: what is being set up, then the
 * person's own note. */
function setupText(what: string, note: string): string {
  const trimmed = note.trim();
  return trimmed ? `${what}\n\n${trimmed}` : what;
}

export function setupMailRequest(
  email: string,
  secrets: SecretInput[],
  note: string,
  clientId: string,
): ChatCreateRequest {
  const address = email.trim();
  return {
    starter: { kind: "setup_mail", email: address },
    text: setupText(`Set up ${address}`, note),
    secrets,
    timezone: deviceTimezone(),
    client_id: clientId,
  };
}

export function setupDavRequest(
  url: string,
  username: string,
  secrets: SecretInput[],
  note: string,
  clientId: string,
): ChatCreateRequest {
  const address = url.trim();
  return {
    starter: { kind: "setup_dav", url: address, username: username.trim() },
    text: setupText(`Set up the calendar and contacts server ${address}`, note),
    secrets,
    timezone: deviceTimezone(),
    client_id: clientId,
  };
}

export function fixAccountRequest(
  account: { kind: "mail" | "dav"; id: string; name: string },
  clientId: string,
): ChatCreateRequest {
  return {
    starter:
      account.kind === "mail"
        ? { kind: "fix_account", account_id: account.id }
        : { kind: "fix_account", dav_account_id: account.id },
    text: `${account.name} has stopped working. What is wrong, and how do I fix it?`,
    timezone: deviceTimezone(),
    client_id: clientId,
  };
}

const SECRET_NAME = /^[a-z0-9][a-z0-9_-]*$/;

/** Why a secret name cannot be used, or null when it can: lower-case
 * letters, digits, `-` and `_`, starting with a letter or digit, at most
 * 64 characters, and not one the chat already has. */
export function secretNameProblem(name: string, taken: readonly string[]): string | null {
  if (!name) return "Give it a name.";
  if (name.length > 64) return "At most 64 characters.";
  if (!SECRET_NAME.test(name)) return "Lower-case letters, digits, - and _ only, starting with a letter or digit.";
  if (taken.includes(name)) return "This chat already has a secret by that name.";
  return null;
}
