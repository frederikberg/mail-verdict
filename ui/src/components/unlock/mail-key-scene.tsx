"use client";

/**
 * "Your Mail Key": the one new screen at set-up, and the same one when a new
 * key is made later.
 *
 * Between making the key and Continue the page sends nothing else: a set-up
 * whose browser never came back gives way to a new one (docs/unlock.md), and
 * a request would already count as coming back.
 */

import { useEffect, useRef, useState, type FormEvent } from "react";
import { format } from "date-fns";
import { Check, CircleCheck, Copy, FileDown, KeyRound } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Skeleton } from "@/components/ui/skeleton";
import { MailKeyForm } from "@/components/unlock/mail-key-form";
import { Problem, Scene } from "@/components/unlock/scene";
import { ApiError, api } from "@/lib/api";
import { usesText } from "@/lib/ai-provider-words";
import { deviceLabel } from "@/lib/unlock/device-label";
import { finishMailKey, markMailKeyShown } from "@/lib/unlock/mail-key-shown";
import { mailKeyPdf } from "@/lib/unlock/mail-key-pdf";
import type { AiProvider } from "@/types/ai-providers";

interface PasswordCredentials {
  new (data: { id: string; password: string; name: string }): Credential;
}

function downloadPdf(key: string, account: string): void {
  // Two of them may lie side by side; only the last one opens anything.
  const madeAt = format(new Date(), "d MMM yyyy, HH:mm");
  const pdf = mailKeyPdf(key, account, window.location.host, madeAt);
  const url = URL.createObjectURL(new Blob([pdf as BlobPart], { type: "application/pdf" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = `MailVerdict Mail Key, ${format(new Date(), "yyyy-MM-dd HH.mm")}.pdf`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
}

export function MailKeyScene({
  account,
  replaces,
  providers,
  onDone,
  onTaken,
}: {
  account: string;
  /** This browser is set up and the key replaces the one before. */
  replaces: boolean;
  /** The AI providers in use, for somebody who sets themselves up. */
  providers: AiProvider[];
  onDone: () => void;
  /** Another device set this person up in the meantime. */
  onTaken: () => void;
}) {
  const [key, setKey] = useState<string | null>(null);
  // Refused, the key from before still works; without an answer nobody knows,
  // and trying again makes one that does.
  const [failed, setFailed] = useState<false | "refused" | "unanswered">(false);
  // Saving in a password manager cannot be observed: the browser answers the
  // same whether the person agreed or not. So it opens Continue, and only a
  // key that was filled in once is called saved.
  const [kept, setKept] = useState(false);
  const [offered, setOffered] = useState(false);
  const [copied, setCopied] = useState(false);
  const [proven, setProven] = useState(false);
  const [useAi, setUseAi] = useState(true);
  const asked = useRef(false);

  const make = async () => {
    if (asked.current) return;
    asked.current = true;
    setFailed(false);
    markMailKeyShown();
    try {
      const made = replaces
        ? await api.unlock.newMailKey()
        : await api.unlock.setUp(deviceLabel(navigator.userAgent));
      setKey(made.mail_key);
    } catch (err) {
      asked.current = false;
      if (err instanceof ApiError && err.message === "already_set_up") onTaken();
      else setFailed(err instanceof ApiError && err.status < 500 ? "refused" : "unanswered");
    }
  };
  useEffect(() => {
    void make();
    // Once: a second run would make a second key.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /** From here on this is the person's key: a page that ends before Continue
   * comes back to the mailbox and not with another key. */
  const isKept = () => {
    finishMailKey();
    setKept(true);
  };

  /** A submitted form with a new password is what every password manager
   * watches for; Chromium's can be asked outright as well. */
  const saveInManager = (e: FormEvent) => {
    e.preventDefault();
    const { PasswordCredential } = window as unknown as { PasswordCredential?: PasswordCredentials };
    if (PasswordCredential && key) {
      void navigator.credentials
        .store(new PasswordCredential({ id: account, password: key, name: account }))
        .catch(() => undefined);
    }
    setOffered(true);
    isKept();
  };

  return (
    <Scene title={replaces ? "Your new Mail Key" : "Your Mail Key"}>
      <p>
        Your mail on this server is encrypted. This key opens it on a new device when no other
        device is at hand.
      </p>
      {replaces && key !== null && (
        <p className="text-muted-foreground">
          This is your Mail Key now. The one before opens nothing any more: delete it
          where you kept it.
        </p>
      )}
      {failed && (
        <div className="flex flex-col items-start gap-3">
          <Problem>
            {replaces && failed === "refused"
              ? "The server made no new key. The one you have still works."
              : "The server does not answer right now. Check the connection and try again."}
          </Problem>
          <div className="flex flex-wrap gap-2">
            <Button variant="outline" onClick={() => void make()}>
              Try again
            </Button>
            {replaces && failed === "refused" && (
              <Button
                variant="ghost"
                onClick={() => {
                  finishMailKey();
                  onDone();
                }}
              >
                Keep the one you have
              </Button>
            )}
          </div>
        </div>
      )}
      {!failed && key === null && <Skeleton className="h-44 w-full" />}
      {key !== null && (
        <>
          <div className="flex flex-col gap-3 rounded-xl bg-card p-4 ring-1 ring-foreground/10">
            <p
              data-testid="mail-key"
              className="text-center font-mono text-[0.95rem] font-semibold tracking-tight select-all sm:text-lg"
            >
              {key}
            </p>
            <div className="flex flex-col gap-2">
              {/* The form goes once it was sent, which is the sign some
                  password managers wait for before they offer to save. */}
              <form key={offered ? "sent" : "form"} onSubmit={saveInManager} className="contents">
                <div aria-hidden className="sr-only">
                  <input type="text" name="username" autoComplete="username" value={account} readOnly tabIndex={-1} />
                  <input type="password" name="password" autoComplete="new-password" value={key} readOnly tabIndex={-1} />
                </div>
                <Button type="submit" variant={kept ? "outline" : "default"} size="lg">
                  <KeyRound /> Save in your password manager
                </Button>
              </form>
              <Button
                variant="outline"
                size="lg"
                onClick={() => {
                  downloadPdf(key, account);
                  isKept();
                }}
              >
                <FileDown /> Save as PDF, to print or keep
              </Button>
              <Button
                variant="outline"
                size="lg"
                onClick={() => {
                  void navigator.clipboard?.writeText(key).then(() => setCopied(true));
                }}
              >
                {copied ? <Check /> : <Copy />} {copied ? "Copied" : "Copy"}
              </Button>
            </div>
          </div>

          {proven ? (
            <p role="status" className="flex items-center gap-2 font-medium text-green-700 dark:text-green-400">
              <CircleCheck className="h-4 w-4" /> Saved and checked
            </p>
          ) : (
            (offered || copied) && (
              <div className="flex flex-col gap-2">
                <p className="text-muted-foreground">
                  {offered && "Did your browser not offer to save it? Copy it into your password manager, or keep the PDF. "}
                  To be sure it was saved, fill it in here once. Otherwise MailVerdict asks another
                  day.
                </p>
                <MailKeyForm
                  account={account}
                  submitLabel="Check"
                  submitVariant="outline"
                  onSubmit={async (typed) => {
                    await api.unlock.proveMailKey(typed);
                    setProven(true);
                    isKept();
                  }}
                />
              </div>
            )
          )}

          {providers.length > 0 && (
            <label className="flex items-start gap-3 rounded-xl bg-card p-4 ring-1 ring-foreground/10">
              <Checkbox className="mt-0.5" checked={useAi} onCheckedChange={(on) => setUseAi(on === true)} />
              <span>
                Use AI features: my mail may be sent to {usesText(providers)}.
                <span className="block text-xs text-muted-foreground">
                  You can change this at any time under Settings, Security.
                </span>
              </span>
            </label>
          )}

          <div className="flex flex-col gap-2">
            <Button
              size="lg"
              variant={kept ? "default" : "secondary"}
              disabled={!kept}
              onClick={() => {
                finishMailKey();
                if (providers.length > 0) {
                  // Lost on the way, it is asked above the mail.
                  void api.aiProviders
                    .answer(Object.fromEntries(providers.map((p) => [p.address, useAi])))
                    .catch(() => undefined)
                    .finally(onDone);
                } else {
                  onDone();
                }
              }}
            >
              Continue
            </Button>
            {!kept && (
              <p className="text-xs text-muted-foreground">
                Save it in your password manager or as a PDF to go on
                {copied ? ", or fill it in above once. " : ". "}A copy alone is easily lost.
              </p>
            )}
          </div>
        </>
      )}
    </Scene>
  );
}
