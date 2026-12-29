/** The /api/unlock routes: setting up, unlocking, devices, the Mail Key.
 * docs/unlock.md is the contract. */

import type { AiProvider } from "@/types/ai-providers";

export type PersonState = "new" | "custody" | "set_up";

/** `GET /api/unlock/state`: where the signed-in person and this browser stand. */
export interface UnlockState {
  user_id: string;
  person: PersonState;
  /** Set up, and no device ever came back after it: a new set-up may take its place. */
  unfinished: boolean;
  /** The server holds no keys of the person. */
  locked: boolean;
  /** A device should unlock now; also true whenever `locked` is. */
  wanted: boolean;
  locked_since: string | null;
  device: {
    opener_id: string;
    kind: "phone" | "browser";
    label: string | null;
    visit: boolean;
    expires_at: string | null;
    proof_due: boolean;
  } | null;
  ways_in: {
    devices: number;
    mail_key: "none" | "unproven" | "proven";
    agent_keys: number;
    /** The person's own ways in that have shown they open. */
    proven: number;
    custody: boolean;
  } | null;
  parked: ParkedMailbox[];
  /** The AI providers in use, for the set-up screen; null for a person who is set up. */
  ai_providers: AiProvider[] | null;
}

/** An earlier mailbox of the person that was set aside. */
export interface ParkedMailbox {
  id: string;
  parked_at: string;
}

export interface SetUpAnswer {
  opener_id: string;
  mail_key: string | null;
}

export interface ApprovalRequest {
  id: string;
  digits: string;
  expires_at: string;
}

export type ApprovalState = "waiting" | "approved" | "refused" | "expired";

/** A device that asks to be let in. */
export interface WaitingDevice {
  id: string;
  kind: "phone" | "browser";
  label: string | null;
  visit: boolean;
  created_at: string;
}

/** What starting over means, in numbers. */
export interface StartOverNumbers {
  accounts: number;
  at_provider: { messages: number };
  only_here: { archived_messages: number; orders: number; rules: number; chats: number };
}

/** One entry of the person's one list of devices. */
export interface OwnDevice {
  id: string;
  kind: "phone" | "browser";
  label: string | null;
  /** False for something signed in that was never set up: it reads nothing. */
  set_up: boolean;
  signed_in: boolean;
  visit: boolean;
  current: boolean;
  created_at: string;
  last_used_at: string | null;
  proven_at: string | null;
  expires_at: string | null;
}

export interface AgentKey {
  id: string;
  subject: string;
  label: string | null;
  can_unlock: boolean;
  created_at: string;
  last_used_at: string | null;
}

/** When the server got the person's keys back. */
export interface UnlockHistoryEntry {
  at: string;
  cause: "cold_start" | "enrolment" | "drill";
  kind: string | null;
  opener_id: string | null;
  locked_since: string | null;
}

/** The text of "What the operator can see", as the server words it. */
export interface OperatorView {
  summary: string;
  now: string | null;
  parts: {
    id: string;
    title: string;
    locked: string | null;
    seen: string;
    details: { about: string; visible: string[] }[];
    compares: boolean;
    can_open: string[];
  }[];
  compares_means: string;
  can_open_means: string;
  beyond: string[];
}
