/**
 * The mails that were begun in this browser and neither sent nor saved.
 *
 * The one rule: such a mail leaves only by being sent, saved as a draft or
 * deleted on purpose. Every composer therefore writes a copy under an id of
 * its own; opening, closing or filling another one never touches it.
 *
 * The text is kept where everything else of the person is in this browser
 * (`personStorage`: the tab on a visit, under the person's id otherwise). Files
 * do not fit there. They are held by the page, and by the browser's own
 * database so that they outlive it; on a visit by the page alone.
 */

import { isVisit, mayKeepTyped, personStorage, requireUserId, scopedKeyFor } from "@/lib/user-storage";

export type UnsentOrigin = "new" | "reply" | "reply-all" | "forward" | "draft";
export type TypedRecipients = Partial<Record<"to" | "cc" | "bcc", string>>;

export interface UnsentMail {
  id: string;
  origin: UnsentOrigin;
  /** What it was begun from: the Message-ID of the mail answered or forwarded,
   * the row id of a draft. */
  about?: string;
  accountId?: string;
  identityId?: string;
  to: string[];
  cc: string[];
  bcc: string[];
  /** Typed into a recipient field and not a recipient yet. */
  typed: TypedRecipients;
  /** Names of recipients, by address. */
  names: Record<string, string>;
  subject: string;
  bodyHtml: string;
  /** The plain form of the quote inside `bodyHtml`. */
  quotedText: string;
  /** The first words of what was written. */
  preview: string;
  inReplyTo?: string;
  references?: string[];
  replacesMessageId?: string;
  /** The names of its files; the files themselves are `filesOf`. */
  fileNames: string[];
  /** Kept with the mail: a send whose answer was lost must not become a
   * second message when it is sent again after a reload. */
  sendKey: string;
  /** The message of the server's outbox it was opened from. */
  outboxId?: string;
  /** That one may have reached its recipients already. */
  mayHaveArrived?: boolean;
  /** An earlier version of it went out: this one is a second message. */
  earlierSent?: boolean;
  savedAt: number;
}

export interface UnsentFiles {
  attachments: File[];
  inlineImages: { contentId: string; file: File }[];
}

const PREFIX = "mailverdict:unsent:";
const FILES_DB = "mail-verdict-unsent-files";
const FILES_STORE = "files";
/** The largest thing beside it in the same storage, and only a copy. */
const CACHE_KEY = "mail-verdict-query-cache";

const NONE: readonly UnsentMail[] = [];
let known: { of: string; in: Storage | null; mails: readonly UnsentMail[] } | null = null;
/** Open in a composer of this page, which shows them already. */
const open = new Set<string>();
const files = new Map<string, UnsentFiles>();
const listeners = new Set<() => void>();

function tell(): void {
  for (const listener of listeners) listener();
}

/** What is known of them now, after a change made here. */
function now(mails: readonly UnsentMail[]): void {
  known = { of: requireUserId(), in: placeOf(), mails };
  tell();
}

function keyOf(id: string): string {
  return scopedKeyFor(requireUserId(), PREFIX + id);
}

/** Where they are kept, null where storage is blocked. */
function placeOf(): Storage | null {
  try {
    return personStorage();
  } catch {
    return null;
  }
}

function readAll(user: string): readonly UnsentMail[] {
  const found: UnsentMail[] = [];
  try {
    const storage = personStorage();
    const ending = scopedKeyFor(user, "");
    for (let i = 0; i < storage.length; i++) {
      const key = storage.key(i);
      if (!key?.startsWith(PREFIX) || !key.endsWith(ending)) continue;
      try {
        found.push(JSON.parse(storage.getItem(key) ?? "") as UnsentMail);
      } catch {
        // Cut off while it was written: nothing usable.
      }
    }
  } catch {
    // Storage blocked: nothing was kept.
  }
  return found.sort((a, b) => b.savedAt - a.savedAt);
}

/** All of them, the last one written first. */
export function unsentMails(): readonly UnsentMail[] {
  if (typeof window === "undefined") return NONE;
  const user = requireUserId();
  const place = placeOf();
  if (known === null || known.of !== user || known.in !== place) {
    known = { of: user, in: place, mails: readAll(user) };
  }
  return known.mails;
}

let shown: { of: readonly UnsentMail[]; open: number; mails: readonly UnsentMail[] } | null = null;
let opened = 0;

/** Those no composer of this page has open: what the person is told about. */
export function waitingMails(): readonly UnsentMail[] {
  const all = unsentMails();
  if (shown?.of !== all || shown.open !== opened) {
    shown = { of: all, open: opened, mails: all.filter((mail) => !open.has(mail.id)) };
  }
  return shown.mails;
}

export function subscribeUnsent(listener: () => void): () => void {
  const elsewhere = (event: StorageEvent) => {
    if (event.key !== null && !event.key.startsWith(PREFIX)) return;
    known = null;
    tell();
  };
  if (listeners.size === 0) window.addEventListener("storage", elsewhere);
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", elsewhere);
    if (listeners.size > 0) window.addEventListener("storage", elsewhere);
  };
}

/**
 * Writes a mail down, in place of what was there under its id.
 *
 * Returns whether this browser took it. When its storage is full, the copy of
 * the server's answers makes room: they can be asked for again.
 */
export function keepUnsent(mail: UnsentMail): boolean {
  if (!mayKeepTyped()) return false;
  const write = () => personStorage().setItem(keyOf(mail.id), JSON.stringify(mail));
  try {
    write();
  } catch {
    try {
      personStorage().removeItem(scopedKeyFor(requireUserId(), CACHE_KEY));
      write();
    } catch {
      return false;
    }
  }
  now([mail, ...unsentMails().filter((m) => m.id !== mail.id)].sort((a, b) => b.savedAt - a.savedAt));
  return true;
}

/** It was sent, saved or deleted. Answers what it was, for Undo. */
export function removeUnsent(id: string): UnsentMail | null {
  const mail = unsentMails().find((m) => m.id === id) ?? null;
  try {
    personStorage().removeItem(keyOf(id));
  } catch {
    // Storage blocked: nothing was kept.
  }
  void inDatabase("readwrite", (store) => store.delete(filesKey(id)));
  if (mail) now(unsentMails().filter((m) => m.id !== id));
  return mail;
}

/** Takes back a deletion, files included. */
export function restoreUnsent(mail: UnsentMail): void {
  keepUnsent(mail);
  const held = files.get(mail.id);
  if (held) keepFiles(mail.id, held);
}

/** Takes along what the same person began before they started their mailbox
 * over, which gave them another id. Text alone: files are named as missing. */
export function adoptUnsent(earlierIds: readonly string[]): void {
  try {
    const storage = personStorage();
    const keys = Array.from({ length: storage.length }, (_, i) => storage.key(i) ?? "");
    for (const key of keys) {
      const from = key.startsWith(PREFIX) && earlierIds.find((id) => key.endsWith(scopedKeyFor(id, "")));
      if (!from) continue;
      const mail = storage.getItem(key);
      if (mail !== null) storage.setItem(key.slice(0, -from.length) + requireUserId(), mail);
      storage.removeItem(key);
    }
  } catch {
    // Storage blocked or full: what was kept stays where it is.
  }
  known = null;
}

// --- Files -------------------------------------------------------------------

function filesKey(id: string): string {
  return scopedKeyFor(requireUserId(), id);
}

function inDatabase<T>(
  mode: IDBTransactionMode, use: (store: IDBObjectStore) => IDBRequest,
): Promise<T | undefined> {
  if (isVisit() || typeof indexedDB === "undefined") return Promise.resolve(undefined);
  return new Promise((resolve) => {
    // Without a database the files live as long as the page; the mail names
    // those it lost.
    const give = () => resolve(undefined);
    try {
      const opening = indexedDB.open(FILES_DB, 1);
      opening.onupgradeneeded = () => opening.result.createObjectStore(FILES_STORE);
      opening.onerror = give;
      opening.onsuccess = () => {
        const database = opening.result;
        try {
          const transaction = database.transaction(FILES_STORE, mode);
          const asked = use(transaction.objectStore(FILES_STORE));
          transaction.oncomplete = () => {
            database.close();
            resolve(asked.result as T);
          };
          transaction.onerror = transaction.onabort = () => {
            database.close();
            give();
          };
        } catch {
          database.close();
          give();
        }
      };
    } catch {
      give();
    }
  });
}

/** Holds a mail's files; called when they change. */
export function keepFiles(id: string, held: UnsentFiles): void {
  files.set(id, held);
  const key = filesKey(id);
  void inDatabase("readwrite", (store) =>
    held.attachments.length + held.inlineImages.length > 0 ? store.put(held, key) : store.delete(key),
  );
}

/** The files of a mail as far as they are still there. */
export async function filesOf(mail: UnsentMail): Promise<UnsentFiles> {
  const held = files.get(mail.id);
  if (held) return held;
  const stored = await inDatabase<UnsentFiles | undefined>("readonly", (store) => store.get(filesKey(mail.id)));
  return stored ?? { attachments: [], inlineImages: [] };
}

/** Files the mail names and nobody has any more. */
export function lostFiles(mail: UnsentMail, there: UnsentFiles): string[] {
  const left = [...there.attachments, ...there.inlineImages.map((i) => i.file)].map((f) => f.name);
  return mail.fileNames.filter((name) => {
    const at = left.indexOf(name);
    if (at !== -1) left.splice(at, 1);
    return at === -1;
  });
}

// --- One composer per mail ---------------------------------------------------

function lockName(id: string): string {
  return `mail-verdict-unsent-${id}`;
}

/** Says that a composer has it open, for this page and every other tab of the
 * browser, until the function returned is called or the tab is gone. */
export function holdUnsent(id: string): () => void {
  open.add(id);
  opened++;
  tell();
  let letGo = () => {};
  const until = new Promise<void>((resolve) => {
    letGo = resolve;
  });
  // Rejected only where the page is being taken down.
  navigator.locks?.request(lockName(id), () => until).catch(() => undefined);
  return () => {
    open.delete(id);
    opened++;
    letGo();
    tell();
  };
}

/** Whether another tab has it open: two composers would write over each other. */
export async function isOpenElsewhere(id: string): Promise<boolean> {
  if (open.has(id) || !navigator.locks?.query) return false;
  const { held } = await navigator.locks.query();
  return (held ?? []).some((lock) => lock.name === lockName(id));
}

// --- Words -------------------------------------------------------------------

const NOUNS: Record<UnsentOrigin, [withRecipient: string, alone: string]> = {
  new: ["Message", "New message"],
  reply: ["Reply", "Reply"],
  "reply-all": ["Reply", "Reply"],
  forward: ["Forward", "Forwarded message"],
  draft: ["Draft", "Draft"],
};

/** "Reply to Jonas", "Message to Ann and 2 more". */
export function unsentTitle(mail: Pick<UnsentMail, "origin" | "to" | "typed" | "names">): string {
  const typed = mail.typed.to?.trim();
  const whom = [...mail.to.map((address) => mail.names[address] ?? address), ...(typed ? [typed] : [])];
  const [withRecipient, alone] = NOUNS[mail.origin];
  if (whom.length === 0) return alone;
  return `${withRecipient} to ${whom[0]}${whom.length > 1 ? ` and ${whom.length - 1} more` : ""}`;
}

/** The subject, or the first words where there is none. */
export function unsentDetail(mail: Pick<UnsentMail, "subject" | "preview">): string {
  return mail.subject.trim() || mail.preview;
}

/** Whether there is anything in it a person would miss. */
export function isWorthKeeping(mail: UnsentMail): boolean {
  if (mail.origin !== "new" || mail.outboxId) return true;
  return (
    mail.to.length + mail.cc.length + mail.bcc.length + mail.fileNames.length > 0 ||
    Object.values(mail.typed).some((text) => text?.trim()) ||
    mail.subject.trim() !== "" || mail.preview !== "" || /<(img|table|hr)\b/i.test(mail.bodyHtml)
  );
}
