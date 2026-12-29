/**
 * Remembers that a Mail Key was made here and its screen never finished.
 *
 * The key is shown once. Somebody who closes the tab in that moment would
 * otherwise come back to a working mailbox and no way back into it, and
 * nobody would say so. With the mark, the next start makes a new key and
 * shows that one.
 */

import { userLocalStorage } from "@/lib/user-storage";

const SHOWN_KEY = "mailverdict:mail-key-unfinished";
const REMIND_KEY = "mailverdict:ways-in-reminder-at";
const DAY_MS = 24 * 3600 * 1000;

function store<T>(use: (storage: ReturnType<typeof userLocalStorage>) => T, otherwise: T): T {
  try {
    return use(userLocalStorage());
  } catch {
    return otherwise;
  }
}

export function markMailKeyShown(): void {
  store((s) => s.setItem(SHOWN_KEY, "1"), undefined);
}

export function mailKeyUnfinished(): boolean {
  return store((s) => s.getItem(SHOWN_KEY) !== null, false);
}

/** The person went on: ask them to check the key another day. */
export function finishMailKey(): void {
  store((s) => s.removeItem(SHOWN_KEY), undefined);
  remindInDays(1);
}

/** When the card about a single way in may come up again. */
export function remindInDays(days: number): void {
  store((s) => s.setItem(REMIND_KEY, String(Date.now() + days * DAY_MS)), undefined);
}

export function mayRemind(): boolean {
  return store((s) => Number(s.getItem(REMIND_KEY) ?? 0) <= Date.now(), true);
}
