/**
 * The client's own sentences about the assistant: how much of the month's
 * allowance is used, why it cannot answer, and why a message did not go
 * out. Everything inside a chat is the server's; these are about the
 * request and the app around it.
 */

import type { AssistantAllowance } from "@/types/assistant";

const FRACTIONS: [number, string][] = [
  [0.1, "a tenth"],
  [0.25, "a quarter"],
  [1 / 3, "a third"],
  [0.5, "half"],
  [2 / 3, "two thirds"],
  [0.75, "three quarters"],
  [0.9, "nine tenths"],
];

/** "About a third of this month used." in words a person reads at a glance. */
export function allowanceUsedWords(fraction: number): string {
  if (fraction >= 1) return "This month's allowance is used up.";
  if (fraction >= 0.95) return "Nearly all of this month used.";
  if (fraction < 0.05) return "Hardly any of this month used yet.";
  let best = FRACTIONS[0];
  for (const candidate of FRACTIONS) {
    if (Math.abs(candidate[0] - fraction) < Math.abs(best[0] - fraction)) best = candidate;
  }
  return `About ${best[1]} of this month used.`;
}

/** What waits for a yes whatever Ask before changes says; the settings
 * page and every chat's switch explain the switch with it. */
export const ALWAYS_WAITS =
  "Sending, invitations, deleting, rule changes, a new contact with an e-mail address, changing a contact's e-mail addresses, signing in to a server the address does not point to or on an unusual port, a note written after reading a mail, a web page or someone else's event, and steps that change many things always wait, either way.";

/** Which chats the allowance leaves out. */
export const SETUP_IS_FREE =
  "A chat that sets up an account is free until its first sign-in test passes, up to a daily number of free replies per person.";

export type AllowanceTone = "normal" | "low" | "exhausted";

/** Amber from 80 percent, the same point at which the chat says so. */
export function allowanceTone(allowance: Pick<AssistantAllowance, "used_fraction" | "exhausted">): AllowanceTone {
  if (allowance.exhausted || allowance.used_fraction >= 1) return "exhausted";
  if (allowance.used_fraction >= 0.8) return "low";
  return "normal";
}

/** "1 January", in the reader's own calendar. */
export function resetDay(iso: string): string {
  return new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "long" });
}

/** Why the assistant cannot answer the person at all. An unknown reason
 * reads as the general case. */
export function unavailableWords(reason: string | null | undefined): string {
  switch (reason) {
    case "no_provider_key":
      return "The assistant needs an AI provider key, and none is set up. Your administrator adds one under Administration, Providers & keys.";
    case "provider_unsupported":
      return "The assistant does not work with the AI provider this server is set to use. Your administrator can choose another under Administration, Models.";
    case "disabled_for_user":
      return "The assistant is switched off for you. Your administrator can switch it on.";
    case "own_key_unreadable":
      return "Your own Anthropic key can no longer be read on this server. Enter it again, or remove it to use the shared one.";
    default:
      return "The assistant cannot answer right now.";
  }
}

/** What a refused message means, and that the text is still there. */
export function sendRefusalWords(
  status: number,
  detail: string,
  allowance: Pick<AssistantAllowance, "resets_at"> | null,
): string {
  const kept = "Your message is still in the box.";
  if (status === 409 && detail.includes("run_active")) {
    return `The assistant is still working on this chat. Stop it first, or wait until it is done. ${kept}`;
  }
  if (status === 429) {
    const when = allowance ? ` It starts again on ${resetDay(allowance.resets_at)}.` : "";
    return `This month's allowance is used up.${when} ${kept}`;
  }
  if (status === 403) return `The assistant is switched off for you. ${kept}`;
  if (status === 503) return `The assistant cannot answer right now. ${kept}`;
  if (status === 0) return `Could not reach the server. ${kept}`;
  return `Could not send: ${detail || `error ${status}`}. ${kept}`;
}

/** "62k of 100k" for the technical details header. */
export function tokensOfLimit(used: number, limit: number): string {
  const k = (n: number) => (n >= 1000 ? `${Math.round(n / 1000)}k` : String(n));
  return `${k(used)} of ${k(limit)}`;
}

/** Tokens in a form a person can compare: 3 M, 250 k, 900. */
/** What use cost, "€0.42"; "cost unknown" where a model used has no price on
 * this server. A display figure: tokens are what limits use. */
export function euroAmount(eur: number | null): string {
  if (eur === null) return "cost unknown";
  return new Intl.NumberFormat("en-IE", { style: "currency", currency: "EUR" }).format(eur);
}

export function tokenAmount(n: number): string {
  if (n >= 1_000_000) return `${Number((n / 1_000_000).toFixed(1))} M`;
  if (n >= 1000) return `${Math.round(n / 1000)} k`;
  return String(n);
}
