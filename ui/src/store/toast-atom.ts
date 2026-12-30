/** Jotai atom backing the lightweight toast stack. */

import { atom } from "jotai";

export interface ToastItem {
  id: string;
  message: string;
  /** A second, quieter line: what the message is about. */
  detail?: string;
  variant: "info" | "success" | "warning" | "error";
  /** An optional inline action, e.g. "Undo" on a calendar move/resize. */
  action?: { label: string; onClick: () => void };
  /** A second inline action beside the first, e.g. "Discard" beside "Retry". */
  secondaryAction?: { label: string; onClick: () => void };
}

export const toastsAtom = atom<ToastItem[]>([]);
