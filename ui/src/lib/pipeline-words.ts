/** The codes the pipeline and the AI providers answer with, in words. A code
 * without words of its own is shown as it is, spaces for underscores. */

const SKIPPED: Record<string, string> = {
  message_gone: "The mail was deleted or moved away before its turn.",
  out_of_scope: "The mail is in a folder the pipeline leaves alone.",
  pipeline_disabled: "The pipeline is switched off.",
  account_has_no_owner: "The mail account belongs to nobody.",
};

const PROVIDER_TROUBLE: Record<string, string> = {
  no_api_key: "No API key is stored for the provider.",
  no_base_url: "The address of the provider is missing.",
  api_key_rejected: "The provider refuses the API key.",
  credit_balance_exhausted: "The credit at the provider is used up.",
  token_allowance_spent: "The token allowance at the provider is used up.",
  rate_limited: "The provider asks for fewer requests for a while.",
  no_answer: "The provider does not answer.",
  unavailable: "The provider cannot be used right now.",
  call_failed: "The provider answers with an error.",
  provider_error: "The provider answers with an error.",
};

/** What a provider is paused for, by the second half of the breaker's name. */
const TASKS: Record<string, string> = {
  ai: "The spam check",
  semantic: "Search by meaning",
  orders: "Collecting orders",
};

export function pausedTaskText(breaker: string): string {
  return TASKS[breaker.split(":")[1]] ?? "Another AI feature";
}

/** What a run or a queue's entry is doing. The search index comes first: a run
 * waits until its mail is in it. */
const STATUS: Record<string, string> = {
  waiting: "waiting for the index",
  pending: "queued",
  claimed: "running",
};

export function statusText(status: string): string {
  return STATUS[status] ?? status;
}

function words(known: Record<string, string>, code: string): string {
  return known[code] ?? code.replaceAll("_", " ");
}

export function skipText(code: string): string {
  return words(SKIPPED, code);
}

export function providerTroubleText(code: string): string {
  return words(PROVIDER_TROUBLE, code);
}
