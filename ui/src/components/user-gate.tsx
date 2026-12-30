"use client";

/**
 * Decides at the start of the page, and again whenever this browser turns out
 * to have no way in any more, what stands in front of the mailbox. The
 * mailbox itself is rendered only for a browser that is set up, of a person
 * who is unlocked, so nobody ever sees an empty one that is only locked.
 *
 * Everything persisted in this browser is namespaced by the user's id
 * (lib/user-storage.ts) and, on a visit, kept in the tab, so nothing may read
 * stored state before this has answered. A 401, or a 403 the proxy answers
 * with, is handled in the API client by reloading into the proxy's login.
 *
 * The prerender and the first client render both show nothing, so hydration
 * agrees.
 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { Button } from "@/components/ui/button";
import { LetInScene } from "@/components/unlock/let-in-scene";
import { MailKeyScene } from "@/components/unlock/mail-key-scene";
import { OpeningScene, Problem, Scene } from "@/components/unlock/scene";
import { ApiError, api } from "@/lib/api";
import { formatFullDate } from "@/lib/format";
import {
  fetchWithAccess,
  onShutOut,
  openFor,
  openWithSession,
  whoThisBrowserOpens,
} from "@/lib/unlock/access";
import { catchingUpText } from "@/lib/unlock/catching-up";
import { mailKeyUnfinished } from "@/lib/unlock/mail-key-shown";
import { unlockProblem } from "@/lib/unlock/words";
import { adoptUnsent } from "@/lib/unsent-mail";
import { bindUser, forgetPerson, keepForThisVisitOnly } from "@/lib/user-storage";
import type { AiProvider } from "@/types/ai-providers";
import type { MeResponse } from "@/types/api";
import type { ParkedMailbox, UnlockState } from "@/types/unlock";

/** Nothing is said about a start that takes no longer than this. */
const SAY_NOTHING_MS = 700;
const TRY_AGAIN_MS = 4000;
const SESSION_TRIES = 3;
const OPENING = "Opening your mailbox";
const MAIL_KEY_LOCK = "mail-verdict-mail-key";

type Front =
  | { at: "nothing" }
  | { at: "opening"; text: string }
  | { at: "unreachable" }
  | { at: "stopped"; message: string }
  | { at: "mail-key"; me: MeResponse; replaces: boolean; providers: AiProvider[] }
  | { at: "other-tab" }
  | { at: "let-in"; me: MeResponse }
  | { at: "unfinished"; me: MeResponse }
  | { at: "earlier"; parked: ParkedMailbox }
  | { at: "visit-over" }
  | { at: "mailbox"; me: MeResponse; state: UnlockState };

interface AccessGate {
  /** Shows the screen of a new Mail Key, which replaces the one before. */
  makeNewMailKey: () => void;
  /** Ends a visit: nothing of the person stays in this browser. */
  endVisit: () => Promise<void>;
  /** Looks again where this browser stands. */
  startAgain: () => void;
}

const AccessGateContext = createContext<AccessGate | null>(null);

export function useAccessGate(): AccessGate {
  const gate = useContext(AccessGateContext);
  if (!gate) throw new Error("useAccessGate was used outside the signed-in user's gate");
  return gate;
}

/** What the gate says when it is refused outright, or null for a server
 * that merely does not answer. A browser that was signed out from Settings or
 * by an administrator stays refused until its person signs in again at the
 * identity provider, which a reload alone does not do. */
function refusal(err: unknown): string | null {
  if (!(err instanceof ApiError)) return null;
  if (err.status === 401 && err.message === "device_revoked") {
    return "This browser was signed out. Sign out at your identity provider and sign in again to continue.";
  }
  return err.status === 403 ? "You are not allowed to use this instance." : null;
}

/** Keeps the Mail Key to one tab: a second one making its own would turn the
 * first one's, perhaps saved already, into a key that opens nothing. Answers
 * null when another tab has it. */
function holdMailKey(): Promise<(() => void) | null> {
  if (!navigator.locks?.request) return Promise.resolve(() => undefined);
  return new Promise((resolve) => {
    void navigator.locks.request(MAIL_KEY_LOCK, { ifAvailable: true }, (lock) => {
      if (!lock) {
        resolve(null);
        return undefined;
      }
      return new Promise<void>((release) => resolve(release));
    });
  });
}

export function UserGate({
  children,
}: {
  children: (me: MeResponse, state: UnlockState) => ReactNode;
}) {
  const [front, setFront] = useState<Front>({ at: "nothing" });
  const runs = useRef(0);
  const releaseMailKey = useRef<(() => void) | null>(null);
  // The person left the earlier mailbox this browser still opens aside.
  const leftParked = useRef(false);

  const start = useCallback(async () => {
    const run = ++runs.current;
    const show = (next: Front) => {
      if (run === runs.current) setFront(next);
    };
    let text = OPENING;
    let isSlow = false;
    const say = () => {
      isSlow = true;
      if (run !== runs.current) return;
      setFront((now) =>
        now.at === "nothing" || now.at === "opening" || (now.at === "unreachable" && text !== OPENING)
          ? { at: "opening", text }
          : now,
      );
    };
    const slow = setTimeout(say, SAY_NOTHING_MS);
    const showMailKey = async (me: MeResponse, replaces: boolean, providers: AiProvider[] = []) => {
      releaseMailKey.current ??= await holdMailKey();
      show(releaseMailKey.current ? { at: "mail-key", me, replaces, providers } : { at: "other-tab" });
    };

    try {
      const answers = await Promise.all([api.me.get(), api.unlock.state()]);
      const me = answers[0];
      let state = answers[1];
      if (me.disabled) return show({ at: "stopped", message: "This account has been disabled." });
      openFor(state.user_id);

      let isRefused = false;
      if (state.person !== "new") {
        if (state.locked) {
          text = catchingUpText(state.locked_since);
          if (isSlow) say();
          // Any route that needs the keys: it is answered once they are back.
          const opened = await fetchWithAccess("/api/unlock/devices");
          isRefused = opened.status === 423 || opened.status === 403;
          if (!isRefused) state = await api.unlock.state();
        }
        for (let tries = 0; !isRefused && state.device === null; tries++) {
          // Let in and still not known: never a reason to send the person to
          // another device. Tried again, and then again a little later.
          if (tries === SESSION_TRIES) return show({ at: "unreachable" });
          isRefused = (await openWithSession()) === "refused";
          if (!isRefused) state = await api.unlock.state();
        }
      }
      if (run !== runs.current) return;

      if (state.device !== null) {
        keepForThisVisitOnly(state.device.visit);
        bindUser(state.user_id);
        adoptUnsent(state.parked.map((mailbox) => mailbox.id));
        // The key made here was shown and never put away: another one.
        if (mailKeyUnfinished() && state.ways_in?.mail_key !== "proven") {
          return await showMailKey(me, true);
        }
        return show({ at: "mailbox", me: { ...me, user_id: state.user_id }, state });
      }

      keepForThisVisitOnly(false);
      if (state.person !== "set_up") bindUser(state.user_id);
      if (state.parked.length > 0 && !leftParked.current) {
        const opens = await whoThisBrowserOpens();
        const parked = state.parked.find((mailbox) => opens.includes(mailbox.id));
        if (parked) return show({ at: "earlier", parked });
      }
      if (state.person === "set_up") {
        return show({ at: state.unfinished ? "unfinished" : "let-in", me });
      }
      return await showMailKey(me, false, state.ai_providers ?? []);
    } catch (err) {
      const message = refusal(err);
      if (message !== null) {
        forgetPerson();
        return show({ at: "stopped", message });
      }
      show({ at: "unreachable" });
    } finally {
      clearTimeout(slow);
    }
  }, []);

  useEffect(() => {
    void start();
  }, [start]);

  // The server is down or starting: nobody has to press anything for it.
  useEffect(() => {
    if (front.at !== "unreachable") return;
    const timer = setTimeout(() => void start(), TRY_AGAIN_MS);
    return () => clearTimeout(timer);
  }, [front, start]);

  // This browser was removed on another device, or its visit is over.
  useEffect(() => {
    if (front.at !== "mailbox") return;
    return onShutOut(() => {
      forgetPerson();
      void start();
    });
  }, [front.at, start]);

  // Go on by itself when the tab that shows the key is finished or closed.
  useEffect(() => {
    if (front.at !== "other-tab") return;
    const waiting = new AbortController();
    void navigator.locks
      .request(MAIL_KEY_LOCK, { signal: waiting.signal }, () => undefined)
      .then(() => start(), () => undefined);
    return () => waiting.abort();
  }, [front.at, start]);

  const me = front.at === "mailbox" ? front.me : null;
  const gate = useMemo<AccessGate>(
    () => ({
      makeNewMailKey: () => {
        if (!me) return;
        void holdMailKey().then((release) => {
          if (!release) return;
          releaseMailKey.current = release;
          setFront({ at: "mail-key", me, replaces: true, providers: [] });
        });
      },
      endVisit: async () => {
        await api.unlock.signOut();
        runs.current++;
        forgetPerson();
        setFront({ at: "visit-over" });
      },
      startAgain: () => void start(),
    }),
    [me, start],
  );

  const accountOf = (who: MeResponse) => who.email ?? who.display_name;

  switch (front.at) {
    case "nothing":
      return null;
    case "opening":
      return <OpeningScene text={front.text} />;
    case "unreachable":
      return <OpeningScene text="The server does not answer right now. Trying again" />;
    case "stopped":
      return (
        <Scene>
          <p>{front.message}</p>
          <Button variant="outline" className="self-start" onClick={() => void start()}>
            Try again
          </Button>
        </Scene>
      );
    case "other-tab":
      return (
        <Scene title="Your Mail Key is shown in another tab">
          <p>Finish there, or close that tab to go on here.</p>
        </Scene>
      );
    case "mail-key":
      return (
        <MailKeyScene
          account={accountOf(front.me)}
          replaces={front.replaces}
          providers={front.providers}
          onDone={() => {
            releaseMailKey.current?.();
            releaseMailKey.current = null;
            void start();
          }}
          onTaken={() => void start()}
        />
      );
    case "unfinished":
      return (
        <Scene title="Set up here?">
          <p>
            Setting up your mailbox was begun in another browser or on another device, and never
            finished. Finish it there, or set it up here instead.
          </p>
          <p className="text-muted-foreground">
            A Mail Key you saw there opens nothing any more once you set it up here.
          </p>
          <Button
            size="lg"
            onClick={() => {
              bindUser(front.me.user_id);
              void holdMailKey().then((release) => {
                releaseMailKey.current = release;
                setFront(
                  release ? { at: "mail-key", me: front.me, replaces: false, providers: [] } : { at: "other-tab" },
                );
              });
            }}
          >
            Set up here
          </Button>
        </Scene>
      );
    case "let-in":
      return (
        <LetInScene
          userId={front.me.user_id}
          account={accountOf(front.me)}
          onIn={() => void start()}
        />
      );
    case "earlier":
      return (
        <EarlierScene
          parked={front.parked}
          onBack={() => void start()}
          onLeave={() => {
            leftParked.current = true;
            void start();
          }}
        />
      );
    case "visit-over":
      return (
        <Scene title="This visit is over">
          <p>
            Nothing of your mailbox is kept in this browser. You may still be signed in at the
            service you signed in with: sign out there too, or close every window of this browser.
          </p>
        </Scene>
      );
    case "mailbox":
      return (
        <AccessGateContext.Provider value={gate}>
          {children(front.me, front.state)}
        </AccessGateContext.Provider>
      );
  }
}

/** This browser still opens a mailbox the person set aside. */
function EarlierScene({
  parked,
  onBack,
  onLeave,
}: {
  parked: ParkedMailbox;
  onBack: () => void;
  onLeave: () => void;
}) {
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  return (
    <Scene title="Your earlier mailbox">
      <p>
        Your earlier mailbox was set aside on {formatFullDate(parked.parked_at)}. This browser still
        opens it.
      </p>
      {problem && <Problem>{problem}</Problem>}
      <div className="flex gap-2">
        <Button
          disabled={busy}
          onClick={() => {
            setBusy(true);
            api.unlock
              .openParked(parked.id)
              .then(onBack)
              .catch((err: unknown) =>
                setProblem(unlockProblem(err, "The server does not answer right now. Try again in a moment.")),
              )
              .finally(() => setBusy(false));
          }}
        >
          Bring it back
        </Button>
        <Button variant="outline" onClick={onLeave}>
          Leave it where it is
        </Button>
      </div>
      <p className="text-xs text-muted-foreground">
        Nothing is deleted either way. What you have now is set aside when the earlier mailbox comes
        back.
      </p>
    </Scene>
  );
}
