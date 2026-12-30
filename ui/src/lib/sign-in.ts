/** Waiting for a mail account's first sign-in, so that a refused password is
 * said in the form that holds it rather than later, elsewhere. */

import { api } from "./api";

/** How long the form waits before it lets the account carry on alone. */
const WAIT_MS = 15_000;
const POLL_MS = 1_000;
/** An error still standing from before a corrected password is not this
 * attempt's answer until the server has had this long to try again. */
const STALE_MS = 6_000;

/** The server's words for a failed sign-in, or null when it did not fail
 * within the wait. */
export async function signInFailure(accountId: string): Promise<string | null> {
  const started = Date.now();
  const until = started + WAIT_MS;
  let tried = false;
  while (Date.now() < until) {
    await new Promise((resolve) => setTimeout(resolve, POLL_MS));
    const account = await api.accounts.get(accountId);
    if (account.state === "active") return null;
    if (account.state !== "error") tried = true;
    else if (tried || Date.now() - started >= STALE_MS) {
      return account.state_error ?? "The server could not be reached.";
    }
  }
  return null;
}

export function signInSentence(failure: string): string {
  return /auth|credential|login|password/i.test(failure)
    ? "The server refused this password."
    : `Could not sign in: ${failure}`;
}
