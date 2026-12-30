/**
 * What the server's answer to Send or Save means for the text in the composer.
 *
 * A request whose answer was lost is made again under the same key, and the
 * server then answers with the message the first one made. That one can have
 * been given up, taken back on another device, or hold an earlier version than
 * the text that is here now. In each of these cases the text is in no other
 * place, so the composer keeps it and says what became of the first.
 */

import type { OutboxCreateResult } from "@/types/api";

/** What a kept mail remembers of the message on the server it follows. */
export interface Attempted {
  /** The server's entry it is another attempt at. */
  outboxId?: string;
  /** That one may have reached its recipients already. */
  mayHaveArrived?: boolean;
  /** An earlier version went out: this one is a second message. */
  earlierSent?: boolean;
}

export type Outcome =
  | { isAccepted: true }
  | {
      isAccepted: false;
      attempted: Attempted;
      /** A whole sentence to show, or null where the reason is `failure`. */
      says: string | null;
      failure?: { errorClass: string | null; error: string | null };
    };

const KEPT = "Your text is kept.";

export function outcomeOf(result: OutboxCreateResult, kind: "send" | "draft"): Outcome {
  if ("status" in result && result.status === "dead") {
    const mayHaveArrived = result.error_class === "unconfirmed";
    return {
      isAccepted: false,
      attempted: { outboxId: result.id, mayHaveArrived },
      says: mayHaveArrived ? `This message may have been sent already. ${KEPT}` : null,
      failure: { errorClass: result.error_class, error: result.error },
    };
  }
  if ("cancelled_at" in result && result.cancelled_at) {
    return {
      isAccepted: false,
      attempted: {},
      says: `Not sent: this message was taken back before it went out. ${KEPT}`,
    };
  }
  if (result.repeated !== "different") return { isAccepted: true };
  if (kind === "draft") {
    return {
      isAccepted: false,
      attempted: {},
      says: `An earlier version was saved as a draft, without your latest changes. ${KEPT} Save it once more.`,
    };
  }
  const isSent = "status" in result && result.status === "sent";
  return {
    isAccepted: false,
    attempted: { earlierSent: true },
    says: `An earlier version of this message ${isSent ? "was sent" : "is on its way"}, without your latest changes. ${KEPT}`,
  };
}
