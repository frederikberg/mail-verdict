/** The keyboard's row in the mail list. */

import { atom } from "jotai";

/** Kept by id, so that rows arriving or leaving above do not move the key
 * onto another mail; `index` is where it stood, for when its mail is gone. */
export interface FocusedRow {
  id: string | null;
  index: number;
}

export const focusedRowAtom = atom<FocusedRow>({ id: null, index: -1 });

/** The position of the keyboard's row in `ids`; -1 when it has none. A row
 * that left the list hands its place to the one that moved up into it. */
export function focusedRowIndex(focus: FocusedRow, ids: readonly string[]): number {
  const at = focus.id === null ? -1 : ids.indexOf(focus.id);
  if (at >= 0) return at;
  return focus.index < 0 ? -1 : Math.min(focus.index, ids.length - 1);
}
