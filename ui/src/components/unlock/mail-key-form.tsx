"use client";

/**
 * The one field a Mail Key is filled into: a password field beside the
 * person's address, so that a password manager offers what it saved.
 */

import { useRef, useState, type FormEvent, type ReactNode } from "react";
import { Eye, EyeOff, Loader2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Problem } from "@/components/unlock/scene";
import { mailKeyProblem } from "@/lib/unlock/mail-key";
import { unlockProblem } from "@/lib/unlock/words";

export function MailKeyForm({
  account,
  submitLabel,
  submitVariant = "default",
  help,
  autoFocus,
  onSubmit,
}: {
  /** The name the password manager keeps the key under. */
  account: string;
  submitLabel: string;
  submitVariant?: "default" | "outline";
  help?: ReactNode;
  autoFocus?: boolean;
  /** Rejects when the key was not taken; what was typed then stays. */
  onSubmit: (mailKey: string) => Promise<unknown>;
}) {
  const [value, setValue] = useState("");
  const [visible, setVisible] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (busyRef.current) return;
    const wrong = mailKeyProblem(value);
    if (wrong) {
      setProblem(wrong);
      return;
    }
    busyRef.current = true;
    setBusy(true);
    setProblem(null);
    try {
      await onSubmit(value);
    } catch (err) {
      setProblem(unlockProblem(err, "The server does not answer right now. Try again in a moment."));
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  };

  return (
    <form onSubmit={submit} className="flex flex-col gap-2">
      {/* The name a password manager keeps the key under. */}
      <div className="flex items-center gap-1 text-muted-foreground">
        For:
        <Input
          type="text"
          name="username"
          autoComplete="username"
          aria-label="Account"
          value={account}
          readOnly
          tabIndex={-1}
          className="border-transparent px-0 dark:bg-transparent"
        />
      </div>
      <div className="relative">
        <Input
          type={visible ? "text" : "password"}
          name="password"
          autoComplete="current-password"
          autoCapitalize="characters"
          spellCheck={false}
          aria-label="Mail Key"
          aria-invalid={problem !== null || undefined}
          placeholder="Mail Key"
          autoFocus={autoFocus}
          value={value}
          onChange={(e) => {
            setValue(e.target.value);
            setProblem(null);
          }}
          className="pr-9 font-mono"
        />
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          className="absolute top-0.5 right-0.5"
          aria-label={visible ? "Hide the Mail Key" : "Show the Mail Key"}
          onClick={() => setVisible((v) => !v)}
        >
          {visible ? <EyeOff /> : <Eye />}
        </Button>
      </div>
      {problem && <Problem>{problem}</Problem>}
      {help && <p className="text-xs text-muted-foreground">{help}</p>}
      <Button type="submit" variant={submitVariant} disabled={busy || value === ""}>
        {busy && <Loader2 className="animate-spin" />}
        {submitLabel}
      </Button>
    </form>
  );
}
