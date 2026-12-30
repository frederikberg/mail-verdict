/** What a refusal of the unlock routes means, in the person's words. */

const WORDS: Record<string, string> = {
  refused: "This Mail Key does not open this mailbox. If you made a newer one, use that.",
  wrong_mail_key: "This is not your Mail Key as it is now. Check for a typing mistake, or use the newest one.",
  wrong_digits: "These are not the digits it shows. Look again.",
  slow_down: "That was a lot of tries. Wait a few minutes.",
  last_way_in: "This is your last way in. Check your Mail Key or set up another device first.",
  proof_refused: "This browser could not show that it is yours. Reload the page and try again.",
  not_found: "It is not there any more.",
  unreachable: "The server does not answer right now. Try again in a moment.",
};

/** Anything without words of its own is told as `fallback`. */
export function unlockProblem(err: unknown, fallback: string): string {
  const message = err instanceof Error ? err.message : "";
  return WORDS[message] ?? fallback;
}
