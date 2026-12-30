/**
 * What was typed into a form that was left without saving: a reload, the
 * browser's Back, a closed tab. Each opening of a form writes an entry of its
 * own, so filling one in never touches what an earlier one left.
 *
 * Kept where everything else of the person is in this browser
 * (`personStorage`). A form with a password leaves it out of its values.
 */

import { mayKeepTyped, personStorage, requireUserId, scopedKeyFor } from "@/lib/user-storage";

export interface KeptForm<T = unknown> {
  id: string;
  /** Which form: "event:new", "contact:<id>". */
  form: string;
  /** What the person would call it: the title typed so far. */
  title: string;
  values: T;
  savedAt: number;
}

const PREFIX = "mailverdict:form:";

function keyOf(id: string): string {
  return scopedKeyFor(requireUserId(), PREFIX + id);
}

/** Those of one form, the last one written first. */
export function keptForms<T>(form: string): KeptForm<T>[] {
  const found: KeptForm<T>[] = [];
  try {
    const storage = personStorage();
    const ending = scopedKeyFor(requireUserId(), "");
    for (let i = 0; i < storage.length; i++) {
      const key = storage.key(i);
      if (!key?.startsWith(PREFIX) || !key.endsWith(ending)) continue;
      const entry = JSON.parse(storage.getItem(key) ?? "null") as KeptForm<T> | null;
      if (entry?.form === form) found.push(entry);
    }
  } catch {
    // Storage blocked: nothing was kept.
  }
  return found.sort((a, b) => b.savedAt - a.savedAt);
}

export function keepForm(entry: KeptForm): void {
  if (!mayKeepTyped()) return;
  try {
    personStorage().setItem(keyOf(entry.id), JSON.stringify(entry));
  } catch {
    // No room: the form still asks before it is closed.
  }
}

export function dropForm(id: string): void {
  try {
    personStorage().removeItem(keyOf(id));
  } catch {
    // See keepForm.
  }
}
