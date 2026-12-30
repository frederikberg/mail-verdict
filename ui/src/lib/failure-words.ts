/** Failures in the words of whoever reads them. */

import { ApiError } from "@/lib/api";

/** Why a request did not work: what the server said, or that it said nothing. */
export function requestProblem(err: unknown): string {
  const isAnswer = err instanceof ApiError && ![502, 503, 504].includes(err.status);
  return isAnswer ? err.message.replace(/\.$/, "") : "The server is not reachable";
}

const MAIL_SERVER: Record<string, string> = {
  sign_in_refused: "the mail server refused the password",
  host_unreachable: "the mail server could not be reached",
  tls_failed: "no secure connection to the mail server was possible",
  timeout: "the mail server did not answer in time",
  too_large: "it is too large for the mail server",
  not_found: "what it was about is no longer on the mail server",
  conflict: "it was changed on the mail server meanwhile",
  internal: "something went wrong on this server",
};

/** Why the mail server did not do something. Only a refusal is quoted: that is
 * a sentence of the mail server's own, the rest names this server's parts. */
export function mailServerProblem(errorClass: string | null, text: string | null): string | null {
  if (errorClass && errorClass in MAIL_SERVER) return MAIL_SERVER[errorClass];
  return text;
}
