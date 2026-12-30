"use client";

/**
 * A browser that is signed in and not set up, of a person who is: approved on
 * another device, let in with the Mail Key, or, with neither, starting over.
 */

import { useEffect, useRef, useState } from "react";
import { ChevronRight, KeyRound, Loader2, MonitorSmartphone } from "lucide-react";

import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { MailKeyForm } from "@/components/unlock/mail-key-form";
import { Problem, Scene } from "@/components/unlock/scene";
import { api } from "@/lib/api";
import { formatCount, formatMoment } from "@/lib/format";
import { deviceLabel } from "@/lib/unlock/device-label";
import { unlockProblem } from "@/lib/unlock/words";
import { cn } from "@/lib/utils";
import type { ApprovalRequest, StartOverNumbers } from "@/types/unlock";

const POLL_MS = 2000;
/** The digits this tab waits with: a reload goes on waiting. */
const ASKED_KEY = "mailverdict:asked-to-be-let-in";
const NO_ANSWER = "The server does not answer right now. Try again in a moment.";

type Asked = ApprovalRequest & { user: string };

function readAsked(user: string): Asked | null {
  try {
    const asked = JSON.parse(window.sessionStorage.getItem(ASKED_KEY) ?? "null") as Asked | null;
    return asked?.user === user && new Date(asked.expires_at).getTime() > Date.now() ? asked : null;
  } catch {
    return null;
  }
}

function keepAsked(asked: Asked | null): void {
  try {
    if (asked) window.sessionStorage.setItem(ASKED_KEY, JSON.stringify(asked));
    else window.sessionStorage.removeItem(ASKED_KEY);
  } catch {
    // Without storage a reload asks again, with new digits.
  }
}

type Step =
  | { at: "choice" }
  | { at: "digits"; asked: Asked }
  | { at: "not-let-in"; expired: boolean }
  | { at: "mail-key" }
  | { at: "nothing-left"; numbers: StartOverNumbers };

export function LetInScene({
  userId,
  account,
  onIn,
}: {
  userId: string;
  account: string;
  /** This browser has a way in now, or the person starts over. */
  onIn: () => void;
}) {
  const [step, setStep] = useState<Step>(() => {
    const asked = readAsked(userId);
    return asked ? { at: "digits", asked } : { at: "choice" };
  });
  const [visit, setVisit] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);

  const run = async (work: () => Promise<void>) => {
    setBusy(true);
    setProblem(null);
    try {
      await work();
    } catch (err) {
      setProblem(unlockProblem(err, NO_ANSWER));
    } finally {
      setBusy(false);
    }
  };

  const ask = () =>
    run(async () => {
      const asked = {
        ...(await api.unlock.ask(deviceLabel(navigator.userAgent), visit)),
        user: userId,
      };
      keepAsked(asked);
      setStep({ at: "digits", asked });
    });
  const back = () => {
    setProblem(null);
    setStep({ at: "choice" });
  };

  if (step.at === "digits") {
    return (
      <Digits
        asked={step.asked}
        onApproved={() => {
          keepAsked(null);
          onIn();
        }}
        onOver={(expired) => {
          keepAsked(null);
          setStep({ at: "not-let-in", expired });
        }}
        onCancel={() => {
          keepAsked(null);
          void api.unlock.withdraw(step.asked.id).catch(() => undefined);
          back();
        }}
      />
    );
  }

  if (step.at === "not-let-in") {
    return (
      <Scene title={step.expired ? "Nobody answered" : "Not let in"}>
        <p>
          {step.expired
            ? "The request ended after ten minutes. Ask again when your other device is at hand."
            : "The other device said no, the digits did not match, or the server restarted. You can ask again; the digits change."}
        </p>
        {problem && <Problem>{problem}</Problem>}
        <div className="flex gap-2">
          <Button disabled={busy} onClick={ask}>
            Ask again
          </Button>
          <Button variant="outline" onClick={back}>
            Other ways
          </Button>
        </div>
      </Scene>
    );
  }

  if (step.at === "mail-key") {
    return (
      <Scene title="Your Mail Key">
        <MailKeyForm
          account={account}
          submitLabel="Continue"
          autoFocus
          help="From your password manager, or from the PDF you saved."
          onSubmit={async (key) => {
            await api.unlock.letInByMailKey(key, deviceLabel(navigator.userAgent), visit);
            onIn();
          }}
        />
        <Button variant="link" className="self-start px-0" onClick={back}>
          Other ways
        </Button>
      </Scene>
    );
  }

  if (step.at === "nothing-left") {
    const { numbers } = step;
    const mails = numbers.at_provider.messages;
    const onlyHere = [
      [numbers.only_here.archived_messages, "archived mail", "archived mails"],
      [numbers.only_here.orders, "order", "orders"],
      [numbers.only_here.rules, "rule", "rules"],
      [numbers.only_here.chats, "chat", "chats"],
    ].filter(([count]) => (count as number) > 0) as [number, string, string][];
    return (
      <Scene title="Start over?">
        <p>
          Without another device or your Mail Key, this mailbox stays locked. You can start over
          with an empty one.
        </p>
        {numbers.accounts > 0 && (
          <section className="flex flex-col gap-1">
            <h2 className="font-medium">Comes back once you add your accounts again</h2>
            <p>
              {formatCount(mails)} {mails === 1 ? "mail" : "mails"} in {numbers.accounts}{" "}
              {numbers.accounts === 1 ? "account" : "accounts"}, from your mail provider
            </p>
          </section>
        )}
        {onlyHere.length > 0 && (
          <section className="flex flex-col gap-1">
            <h2 className="font-medium">Exists only here</h2>
            <ul className="list-disc pl-5">
              {onlyHere.map(([count, one, many]) => (
                <li key={many}>
                  {formatCount(count)} {count === 1 ? one : many}
                </li>
              ))}
            </ul>
          </section>
        )}
        <p className="text-muted-foreground">
          The old mailbox is set aside, not deleted. It opens again whenever your Mail Key or an old
          device turns up.
        </p>
        {problem && <Problem>{problem}</Problem>}
        <div className="flex gap-2">
          <Button variant="outline" onClick={back}>
            Go back
          </Button>
          <Button variant="destructive" onClick={() => setConfirming(true)}>
            Start over
          </Button>
        </div>
        <ConfirmDialog
          open={confirming}
          onOpenChange={setConfirming}
          title="Start over with an empty mailbox?"
          description="You add your mail accounts again afterwards. The old mailbox is set aside, not deleted."
          confirmLabel="Start over"
          isConfirming={busy}
          onConfirm={() =>
            void run(async () => {
              await api.unlock.startOver();
              onIn();
            }).finally(() => setConfirming(false))
          }
        />
      </Scene>
    );
  }

  const isPhone = /iPhone|iPad|Android/.test(navigator.userAgent);
  return (
    <Scene title="New in this browser">
      <p>
        Your mailbox is set up on another device already. Let this browser in from there, or with
        your Mail Key.
      </p>
      <fieldset className="flex flex-col gap-2">
        <legend className="mb-2 font-medium">{isPhone ? "Is this your own device?" : "Is this your own computer?"}</legend>
        {[
          { own: true, label: "Yes, my own", help: "This browser stays set up." },
          {
            own: false,
            label: "No, just this visit",
            help: "Nothing is kept here. It ends when you close the browser, after 12 hours at the latest.",
          },
        ].map(({ own, label, help }) => (
          <label
            key={label}
            className={cn(
              "flex cursor-pointer items-start gap-3 rounded-lg border px-3 py-2.5",
              visit !== own && "border-primary bg-accent/50",
            )}
          >
            <input
              type="radio"
              name="own-computer"
              className="mt-0.5 accent-primary"
              checked={visit !== own}
              onChange={() => setVisit(!own)}
            />
            <span className="flex flex-col">
              <span className="font-medium">{label}</span>
              <span className="text-xs text-muted-foreground">{help}</span>
            </span>
          </label>
        ))}
      </fieldset>
      {problem && <Problem>{problem}</Problem>}
      <div className="flex flex-col gap-2">
        <Button size="lg" disabled={busy} onClick={ask}>
          {busy ? <Loader2 className="animate-spin" /> : <MonitorSmartphone />} Approve on another
          device
        </Button>
        <Button
          size="lg"
          variant="outline"
          onClick={() => {
            setProblem(null);
            setStep({ at: "mail-key" });
          }}
        >
          <KeyRound /> Use your Mail Key
        </Button>
      </div>
      <Button
        variant="link"
        className="self-start px-0 text-muted-foreground"
        disabled={busy}
        onClick={() =>
          void run(async () =>
            setStep({ at: "nothing-left", numbers: await api.unlock.whatStartingOverMeans() }),
          )
        }
      >
        I have neither <ChevronRight />
      </Button>
    </Scene>
  );
}

function Digits({
  asked,
  onApproved,
  onOver,
  onCancel,
}: {
  asked: Asked;
  onApproved: () => void;
  onOver: (expired: boolean) => void;
  onCancel: () => void;
}) {
  const answer = useRef({ onApproved, onOver });
  answer.current = { onApproved, onOver };

  useEffect(() => {
    let timer: ReturnType<typeof setTimeout>;
    let over = false;
    const look = async () => {
      // No answer is no news: the request waits on the server.
      const state = await api.unlock.asked(asked.id).then((a) => a.state, () => "waiting" as const);
      if (over) return;
      if (state === "waiting") timer = setTimeout(look, POLL_MS);
      else if (state === "approved") answer.current.onApproved();
      else answer.current.onOver(state === "expired");
    };
    timer = setTimeout(look, POLL_MS);
    return () => {
      over = true;
      clearTimeout(timer);
    };
  }, [asked.id]);

  return (
    <Scene title="Let this browser in">
      <p data-testid="digits" className="text-center text-8xl font-semibold tracking-widest tabular-nums">
        {asked.digits}
      </p>
      <p>
        Open MailVerdict on another device that is set up, and type these two digits there. It asks
        by itself.
      </p>
      <p role="status" className="flex items-center gap-2 text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" /> Waiting until {formatMoment(asked.expires_at)}
      </p>
      <Button variant="outline" className="self-start" onClick={onCancel}>
        Cancel
      </Button>
    </Scene>
  );
}
