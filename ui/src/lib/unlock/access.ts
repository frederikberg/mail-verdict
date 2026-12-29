/**
 * The one door to the API: every request goes through `fetchWithAccess`,
 * which unlocks the server when it turns out to be locked and then sends the
 * request again, so that nobody notices and nothing that was typed is lost.
 *
 * Two answers lead here (docs/unlock.md):
 *
 * - 423 `locked`: the server lost the person's keys. This browser unlocks it
 *   with its cookie. Nothing was carried out, so sending again is safe.
 * - 403 `device_required`: this browser's session ended. It gets a new one
 *   with the same cookie.
 *
 * Any number of requests share one unlocking. A read waits for it as long as
 * it takes: an open wait is the truth, an empty list would not be. Anything
 * that changes something gives up after a while and says so.
 *
 * When the cookie opens nothing any more, this browser was removed or its
 * visit is over: `onShutOut` listeners bring up the way back in.
 */

import { noteLocked, noteOpened } from "@/lib/unlock/catching-up";
import type { UnlockState } from "@/types/unlock";

/** How long a request that changes something waits for the unlock. */
const WRITE_WAITS_MS = 60_000;
/** Pauses between tries while the server cannot unlock yet; the last repeats. */
const PAUSES_MS = [500, 1000, 2000, 3000, 5000];
/** An unlocked server may take a moment to have the keys everywhere: it is
 * asked again for so long before it is unlocked once more. */
const SETTLES_MS = 4000;
const REPEATS = 8;
const LOCK_NAME = "mail-verdict-unlock";
/** When this browser last got a session, for its other tabs: a new session
 * ends the one before, so two tabs must not each fetch their own. */
const SESSION_AT_KEY = "device-session-at";

type Need = "locked" | "device_required";
type Opened = "opened" | "refused";

let opening: { session: boolean; done: Promise<Opened> } | null = null;
let sessionAt = 0;
let openedAt = 0;
let person: string | null = null;
const shutOut = new Set<() => void>();

/** Whose requests these are: a browser two people share opens for both, and
 * only this one's counts. */
export function openFor(userId: string | null): void {
  person = userId;
}

/** Called when this browser has no way in any more. */
export function onShutOut(listener: () => void): () => void {
  shutOut.add(listener);
  return () => shutOut.delete(listener);
}

async function detailOf(res: Response): Promise<string | null> {
  if (!(res.headers.get("content-type") ?? "").includes("json")) return null;
  const body = (await res.clone().json().catch(() => null)) as { detail?: unknown } | null;
  return typeof body?.detail === "string" ? body.detail : null;
}

async function needOf(res: Response): Promise<Need | null> {
  if (res.status !== 423 && res.status !== 403) return null;
  const detail = await detailOf(res);
  if (res.status === 423 && detail === "locked") return "locked";
  if (res.status === 403 && detail === "device_required") return "device_required";
  return null;
}

function pause(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function lastSession(): number {
  try {
    return Math.max(sessionAt, Number(window.localStorage.getItem(SESSION_AT_KEY) ?? 0));
  } catch {
    return sessionAt;
  }
}

function noteSession(): void {
  sessionAt = Date.now();
  try {
    window.localStorage.setItem(SESSION_AT_KEY, String(sessionAt));
  } catch {
    // Storage blocked: the tabs of this browser may take a session from each
    // other once more than needed.
  }
}

/** One tab of this browser at a time. */
function alone<T>(work: () => Promise<T>): Promise<T> {
  const locks = typeof navigator === "undefined" ? undefined : navigator.locks;
  if (!locks?.request) return work();
  return locks.request(LOCK_NAME, work) as Promise<T>;
}

/** Shows the server this browser's cookie until it answers either way. */
async function show(session: boolean): Promise<Opened> {
  for (let tries = 0; ; tries++) {
    const res = await fetch("/api/unlock", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(session ? { session } : {}),
    }).catch(() => null);
    if (res?.ok) {
      const { unlocked } = (await res.json()) as { unlocked: string[] };
      if (person !== null && !unlocked.includes(person)) return "refused";
      if (session) noteSession();
      openedAt = Date.now();
      return "opened";
    }
    // Only this very answer ends a way in. A proxy's bare 403, a server that
    // is still starting or no network at all never do.
    if (res?.status === 403 && (await detailOf(res)) === "refused") return "refused";
    await pause(PAUSES_MS[Math.min(tries, PAUSES_MS.length - 1)]);
  }
}

/** Unlocks with this browser's cookie, once for everybody who asks. */
function open(session: boolean, askedAt = Date.now(), isLocked = false): Promise<Opened> {
  if (opening !== null && (opening.session || !session)) return opening.done;
  const done = alone(async () => {
    if (session && lastSession() > askedAt) return "opened" as const;
    // Since when it is locked is told only for as long as it is.
    if (isLocked) noteLocked((await readState())?.locked_since ?? null);
    return show(session);
  }).finally(() => {
    if (opening?.done === done) opening = null;
  });
  opening = { session, done };
  return done;
}

async function readState(): Promise<UnlockState | null> {
  const res = await fetch("/api/unlock/state").catch(() => null);
  return res?.ok ? ((await res.json()) as UnlockState) : null;
}

/** Brings this browser back in after an answer that said it is not. */
async function getIn(need: Need, askedAt: number): Promise<Opened> {
  const opened = await open(need === "device_required", askedAt, need === "locked");
  if (opened === "opened") noteOpened();
  else for (const listener of shutOut) listener();
  return opened;
}

/** `work`, or a rejection as soon as `signal` gives up on it. */
function unless<T>(signal: AbortSignal | null | undefined, work: Promise<T>): Promise<T> {
  if (!signal) return work;
  if (signal.aborted) return Promise.reject(signal.reason);
  return new Promise((resolve, reject) => {
    const stop = () => reject(signal.reason);
    signal.addEventListener("abort", stop, { once: true });
    work.then(resolve, reject).finally(() => signal.removeEventListener("abort", stop));
  });
}

export async function fetchWithAccess(url: string, init: RequestInit = {}): Promise<Response> {
  const changes = !["GET", "HEAD"].includes((init.method ?? "GET").toUpperCase());
  const startedAt = Date.now();
  for (let tries = 0; ; tries++) {
    const sentAt = Date.now();
    const res = await fetch(url, init);
    const need = await needOf(res);
    if (need === null || tries === REPEATS) return res;
    if (tries > 0) await unless(init.signal, pause(PAUSES_MS[0]));
    if (need === "locked" && Date.now() - openedAt < SETTLES_MS) continue;
    const left = startedAt + WRITE_WAITS_MS - Date.now();
    const opened = await unless(
      init.signal,
      changes
        ? Promise.race([getIn(need, sentAt), pause(left).then(() => "waited" as const)])
        : getIn(need, sentAt),
    );
    if (opened !== "opened") return res;
  }
}

/** Reads where this browser stands and does what is due: for a moment that
 * brings no refused request, a page coming back into view or a broken event
 * stream. Null when the server does not answer. */
export async function lookAfterAccess(): Promise<UnlockState | null> {
  const askedAt = Date.now();
  const state = await readState();
  if (state === null || state.person === "new" || state.user_id !== person) return state;
  if (state.locked) {
    if ((await getIn("locked", askedAt)) === "opened") return readState();
    return state;
  }
  noteOpened();
  if (state.device === null) {
    if ((await getIn("device_required", askedAt)) === "opened") return readState();
  } else if (state.wanted) {
    void openQuietly();
  }
  return state;
}

/** The key service lost the keys and the server still has them: hand them
 * back without a word, since the person's mail goes on. */
export async function openQuietly(): Promise<void> {
  await open(false);
}

/** For the start of the page: a session with this browser's cookie. */
export function openWithSession(): Promise<Opened> {
  return open(true);
}

/** The people this browser's cookies open, without waiting for a server
 * that is not ready; for a mailbox that was set aside. */
export async function whoThisBrowserOpens(): Promise<string[]> {
  const res = await fetch("/api/unlock", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  }).catch(() => null);
  return res?.ok ? ((await res.json()) as { unlocked: string[] }).unlocked : [];
}
