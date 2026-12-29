/** How the question about an AI provider is put, wherever it is asked. */

import type { AiPurpose } from "@/types/ai-providers";

const PURPOSES: Record<AiPurpose, string> = {
  spam: "the spam check",
  search: "search by meaning",
  orders: "collecting your orders",
  assistant: "the assistant",
};

type Provider = { address: string; name: string | null; purposes: AiPurpose[] };

/** "a", "a and b", "a, b and c". */
export function listed(parts: string[]): string {
  if (parts.length < 2) return parts.join("");
  return `${parts.slice(0, -1).join(", ")} and ${parts[parts.length - 1]}`;
}

export function providerLabel(provider: Pick<Provider, "address" | "name">): string {
  return provider.name ?? provider.address;
}

export function purposesText(purposes: AiPurpose[]): string {
  return listed(purposes.map((p) => PURPOSES[p] ?? "other AI features"));
}

/** "OpenAI for the spam check and search by meaning, and Anthropic for the assistant" */
export function usesText(providers: Provider[]): string {
  const uses = providers.map((p) => `${providerLabel(p)} for ${purposesText(p.purposes)}`);
  // A list inside a list needs the comma to be read.
  return uses.length === 2 ? uses.join(", and ") : listed(uses);
}

export function questionText(providers: Provider[]): string {
  return `This server uses ${usesText(providers)}. May your mail be sent there for that?`;
}

/** What whoever runs the server reads before saving another address. */
export function peopleAskedText(usage: { unanswered: number } & Pick<Provider, "address" | "name">): string {
  const { unanswered: n } = usage;
  return (
    `${n} ${n === 1 ? "person" : "people"} will be asked before their mail goes to ${usage.address}. ` +
    "Until they agree, their mail works without it."
  );
}
