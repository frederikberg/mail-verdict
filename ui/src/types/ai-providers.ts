/** Which AI providers a person's mail may go to: `/api/me/ai-providers`. */

/** What a provider is used for. A server may name one this page does not know. */
export type AiPurpose = "spam" | "search" | "orders" | "assistant";

export interface AiProvider {
  /** The host mail is sent to; the answer is about this and nothing else. */
  address: string;
  /** The company behind it, where it is a known one. */
  name: string | null;
  purposes: AiPurpose[];
  /** null while the person has not answered. */
  agreed: boolean | null;
}

/** For whoever runs the server: numbers, no names. */
export interface AiProviderUsage {
  address: string;
  name: string | null;
  purposes: AiPurpose[];
  unanswered: number;
}

/** Changed settings, by category. */
export type SettingsChanges = Record<string, Record<string, unknown>>;
