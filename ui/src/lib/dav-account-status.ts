/**
 * What a calendar server's card says about it: the badge, the sentence for
 * an error, and the one action that sentence leads to. The kind of error is
 * the server's own reading (`state_problem`); the words and actions are the
 * phones' (Change password for a refused sign-in or a server that did not
 * show the account, Sync now for anything else).
 */

import type { DavAccountResponse } from "@/types/api";

export type DavCardAction = "change_password" | "sync_now";

export interface DavCardStatus {
  badge: { variant: "default" | "secondary" | "destructive" | "outline"; label: string };
  /** Synced before and now failing: PostIMAP keeps trying and the mirrored
   * calendars stay. */
  retrying: boolean;
  /** "error" when the person has to act -- a server that never connected,
   * or a password problem, which trying again never fixes; "quiet" for a
   * server that synced before and may well come back by itself. */
  tone: "error" | "quiet";
  /** The error in words; null when nothing is wrong. */
  sentence: string | null;
  /** A second line for a server that has never connected, where a wrong
   * address is as likely as a wrong password. */
  hint: string | null;
  action: DavCardAction | null;
}

const STATE_BADGES: Record<string, DavCardStatus["badge"]> = {
  created: { variant: "outline", label: "Created" },
  syncing: { variant: "default", label: "Syncing" },
  active: { variant: "secondary", label: "Active" },
  error: { variant: "destructive", label: "Error" },
  disabled: { variant: "outline", label: "Paused" },
};

const WRONG_ADDRESS_HINT =
  "If the server address is wrong instead, delete this server and add it again with the right one.";

export function davCardStatus(account: DavAccountResponse): DavCardStatus {
  if (!account.is_active) {
    return { badge: STATE_BADGES.disabled, retrying: false, tone: "quiet", sentence: null, hint: null, action: null };
  }
  const syncedBefore = account.collections.some((c) => c.initial_sync_done);
  const retrying = account.state === "error" && syncedBefore;
  const badge = retrying
    ? { variant: "outline" as const, label: "Retrying" }
    : STATE_BADGES[account.state] ?? { variant: "outline" as const, label: account.state };
  const status: DavCardStatus = { badge, retrying, tone: retrying ? "quiet" : "error", sentence: null, hint: null, action: null };
  if (account.state !== "error") return status;

  const error = account.state_error?.trim() || null;
  switch (account.state_problem) {
    case "sign_in_refused":
      return {
        ...status,
        tone: "error",
        sentence: "The server refused the sign-in.",
        hint: syncedBefore ? null : WRONG_ADDRESS_HINT,
        action: "change_password",
      };
    case "account_not_found":
      return {
        ...status,
        tone: "error",
        sentence: "The server did not show this account. A changed password is the usual reason.",
        hint: syncedBefore ? null : WRONG_ADDRESS_HINT,
        action: "change_password",
      };
    case "unreachable":
      return { ...status, sentence: "The server cannot be reached. It is tried again by itself.", action: "sync_now" };
    default:
      return {
        ...status,
        sentence: retrying ? `Reconnecting after: ${error ?? "an error"}` : (error ?? "Could not connect."),
        action: "sync_now",
      };
  }
}
