"use client";

/**
 * Adding an account, step one: the address, the password in a key field,
 * further secrets if the provider needs them, and a note for the
 * assistant. Connect opens step two, a chat in which the assistant finds
 * the servers and tests the sign-in. The form by hand stays one click
 * away, and is what an instance whose assistant cannot answer shows.
 *
 * Secrets live only in their input elements and go out in the one request
 * that opens the chat.
 */

import { useRef, useState, type RefObject } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { Info, Loader2, Lock, Plus, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { AccountForm } from "@/components/accounts/accounts-page";
import { DavAccountForm } from "@/components/accounts/dav-account-card";
import { KeyInput, clearValue, readValue } from "@/components/assistant/key-field";
import { useAssistantState } from "@/hooks/use-assistant";
import { presetForAddress } from "@/lib/account-presets";
import { api, ApiError } from "@/lib/api";
import { assistantKeys } from "@/lib/assistant/cache";
import {
  newClientId,
  secretNameProblem,
  setupDavRequest,
  setupMailRequest,
} from "@/lib/assistant/starters";
import { assistantHref } from "@/lib/assistant/url";
import { unavailableWords } from "@/lib/assistant/words";
import type { SecretInput } from "@/types/assistant";

const ACCOUNTS = "/settings/accounts";

interface ExtraSecret {
  key: number;
  name: string;
  ref: RefObject<HTMLInputElement | null>;
}

/** Further secrets: a name and a key field each. */
function ExtraSecrets({
  rows,
  setRows,
  taken,
}: {
  rows: ExtraSecret[];
  setRows: (update: (rows: ExtraSecret[]) => ExtraSecret[]) => void;
  taken: readonly string[];
}) {
  const nextKey = useRef(1);
  return (
    <div className="flex flex-col gap-2">
      {rows.map((row) => {
        const others = [...taken, ...rows.filter((r) => r.key !== row.key).map((r) => r.name)];
        const problem = row.name ? secretNameProblem(row.name, others) : null;
        return (
          <div key={row.key} className="flex flex-col gap-1 rounded-md border p-2">
            <div className="flex items-center gap-2">
              <Input
                aria-label="Name of this secret"
                placeholder="Name, for example smtp-password"
                value={row.name}
                autoComplete="off"
                spellCheck={false}
                className="h-8 flex-1"
                onChange={(e) => {
                  const name = e.target.value.toLowerCase();
                  setRows((all) => all.map((r) => (r.key === row.key ? { ...r, name } : r)));
                }}
              />
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="h-8 w-8"
                aria-label="Remove this secret"
                onClick={() => setRows((all) => all.filter((r) => r.key !== row.key))}
              >
                <X className="h-4 w-4" />
              </Button>
            </div>
            {problem && <p className="text-xs text-destructive">{problem}</p>}
            <KeyInput inputRef={row.ref} label={row.name ? `Value of ${row.name}` : "Value"} placeholder="Value" />
          </div>
        );
      })}
      <div>
        <button
          type="button"
          className="inline-flex items-center gap-1 text-sm text-primary hover:underline"
          onClick={() => setRows((all) => [...all, { key: nextKey.current++, name: "", ref: { current: null } }])}
        >
          <Plus className="h-3.5 w-3.5" />
          Add another secret
        </button>
        <p className="text-xs text-muted-foreground">
          Only if your provider needs more than one, for example a separate password for sending.
        </p>
      </div>
    </div>
  );
}

/** The secrets as the request carries them, read from their fields now;
 * or why they cannot be sent. */
function collectSecrets(
  password: RefObject<HTMLInputElement | null>,
  extra: ExtraSecret[],
): { secrets: SecretInput[] } | { problem: string } {
  const first = readValue(password);
  if (!first) return { problem: "Enter the password." };
  const secrets: SecretInput[] = [{ name: "password", value: first }];
  for (const row of extra) {
    const value = readValue(row.ref);
    if (!row.name && !value) continue;
    const problem = secretNameProblem(row.name, secrets.map((s) => s.name));
    if (problem) return { problem: `${row.name || "A further secret"}: ${problem}` };
    if (!value) return { problem: `Enter a value for ${row.name}, or remove it.` };
    secrets.push({ name: row.name, value });
  }
  return { secrets };
}

function refusal(err: unknown): string {
  if (err instanceof ApiError && err.status === 503) {
    return "The assistant cannot answer right now. Set the account up by hand instead, or try again later.";
  }
  return `Could not start: ${err instanceof Error && err.message ? err.message : "unknown error"}`;
}

export function AddAccount({ kind }: { kind: "mail" | "dav" }) {
  const router = useRouter();
  const qc = useQueryClient();
  const { data: state, isLoading } = useAssistantState();
  const [byHand, setByHand] = useState(false);

  const [email, setEmail] = useState("");
  const [url, setUrl] = useState("");
  const [username, setUsername] = useState("");
  const [note, setNote] = useState("");
  const [extra, setExtra] = useState<ExtraSecret[]>([]);
  const [passwordFilled, setPasswordFilled] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [connecting, setConnecting] = useState(false);
  const passwordRef = useRef<HTMLInputElement>(null);
  const busyRef = useRef(false);
  const clientIdRef = useRef<string | null>(null);

  const preset = kind === "mail" ? presetForAddress(email) : null;
  const passwordLabel = preset ? "App password" : "Password";
  const title = kind === "mail" ? "Add a mail account" : "Add a calendar and contacts server";

  if (isLoading) return <p className="text-sm text-muted-foreground">Loading…</p>;

  const setupWorks = !!state?.available && !state.setup_unavailable;
  if (byHand || !setupWorks) {
    const notice = !state?.available ? unavailableWords(state?.unavailable_reason) : state.setup_unavailable?.text;
    return (
      <div className="mx-auto flex w-full max-w-xl flex-col gap-4">
        <h2 className="text-xl font-semibold">{title}</h2>
        {!setupWorks && (
          <p className="flex items-start gap-2 rounded-md bg-muted px-3 py-2 text-sm text-muted-foreground">
            <Info className="mt-0.5 h-4 w-4 shrink-0" />
            {notice} You can set the account up by hand here.
          </p>
        )}
        {kind === "mail" ? (
          <AccountForm onClose={() => router.push(ACCOUNTS)} />
        ) : (
          <DavAccountForm onClose={() => router.push(ACCOUNTS)} />
        )}
        {setupWorks && (
          <button type="button" className="self-center text-sm text-muted-foreground hover:underline" onClick={() => setByHand(false)}>
            Let the assistant set it up instead
          </button>
        )}
      </div>
    );
  }

  const ready =
    passwordFilled && (kind === "mail" ? /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email.trim()) : url.trim().length > 0 && username.trim().length > 0);

  const connect = async () => {
    if (busyRef.current || !ready) return;
    const collected = collectSecrets(passwordRef, extra);
    if ("problem" in collected) {
      setError(collected.problem);
      return;
    }
    busyRef.current = true;
    setConnecting(true);
    setError(null);
    clientIdRef.current ??= newClientId();
    try {
      const request =
        kind === "mail"
          ? setupMailRequest(email, collected.secrets, note, clientIdRef.current)
          : setupDavRequest(url, username, collected.secrets, note, clientIdRef.current);
      const chat = await api.assistant.createChat(request);
      clearValue(passwordRef);
      for (const row of extra) clearValue(row.ref);
      qc.setQueryData(assistantKeys.chat(chat.id), chat);
      qc.invalidateQueries({ queryKey: assistantKeys.chatLists });
      router.push(assistantHref({ kind: "chat", chatId: chat.id }));
    } catch (err) {
      // A refused request stored nothing: the next try is a new one.
      if (err instanceof ApiError) clientIdRef.current = null;
      setError(refusal(err));
    } finally {
      busyRef.current = false;
      setConnecting(false);
    }
  };

  return (
    <form
      className="mx-auto flex w-full max-w-md flex-col gap-4"
      autoComplete="off"
      onSubmit={(e) => {
        e.preventDefault();
        void connect();
      }}
    >
      <h2 className="text-xl font-semibold">{title}</h2>
      {kind === "mail" ? (
        <div className="grid gap-1.5">
          <Label htmlFor="setup-email">Email address</Label>
          <Input
            id="setup-email"
            type="email"
            autoFocus
            autoComplete="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            placeholder="anna@example.com"
          />
        </div>
      ) : (
        <>
          <div className="grid gap-1.5">
            <Label htmlFor="setup-url">Server address</Label>
            <Input
              id="setup-url"
              autoFocus
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder="https://cloud.example.com"
            />
          </div>
          <div className="grid gap-1.5">
            <Label htmlFor="setup-username">User name</Label>
            <Input id="setup-username" value={username} autoComplete="off" onChange={(e) => setUsername(e.target.value)} />
          </div>
        </>
      )}
      {preset && (
        <p className="flex items-start gap-2 rounded-md bg-sky-500/10 px-3 py-2 text-sm">
          <Info className="mt-0.5 h-4 w-4 shrink-0 text-sky-700 dark:text-sky-300" />
          <span>
            {preset.label} needs an app password, not your normal password. {preset.prerequisite}{" "}
            <a href={preset.appPasswordLink.href} target="_blank" rel="noreferrer" className="underline">
              {preset.appPasswordLink.label}
            </a>
          </span>
        </p>
      )}
      <div className="grid gap-1.5">
        <Label htmlFor="setup-password">{passwordLabel}</Label>
        <KeyInput inputRef={passwordRef} id="setup-password" label={passwordLabel} onFilledChange={setPasswordFilled} />
        <p className="flex items-center gap-1 text-xs text-muted-foreground">
          <Lock className="h-3 w-3 shrink-0" />
          Stored encrypted. The assistant can sign in with it but never sees it.
        </p>
      </div>
      <ExtraSecrets rows={extra} setRows={setExtra} taken={["password"]} />
      <div className="grid gap-1.5">
        <Label htmlFor="setup-note">
          Anything the assistant should know? <span className="font-normal text-muted-foreground">(optional)</span>
        </Label>
        <Textarea
          id="setup-note"
          value={note}
          maxLength={2000}
          onChange={(e) => setNote(e.target.value)}
          placeholder={kind === "mail" ? "My provider is mailbox.org" : "It is a Nextcloud"}
        />
        <p className="text-xs text-muted-foreground">Passwords go in the fields above, never here: this note is read by the assistant.</p>
      </div>
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      <Button type="submit" disabled={!ready || connecting}>
        {connecting && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}
        Connect
      </Button>
      <div className="flex justify-center gap-4 text-sm text-muted-foreground">
        <button type="button" className="hover:underline" onClick={() => setByHand(true)}>
          Set up by hand instead
        </button>
        <Link href={ACCOUNTS} prefetch={false} className="hover:underline">
          Cancel
        </Link>
      </div>
    </form>
  );
}
