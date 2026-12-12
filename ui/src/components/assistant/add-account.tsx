"use client";

/**
 * Adding an account, step one: the address of a mail account, or a few
 * words about a calendar and contacts server. Add opens step two, a chat
 * in which the assistant speaks first: it finds the servers, asks for the
 * password in a key field of its own and tests the sign-in. The form by
 * hand stays one click away, and is what an instance whose assistant
 * cannot answer shows.
 *
 * `first` is the same step as the first thing a person with no mail account
 * sees on the mail screen: a single field, no title and no way out to
 * Settings.
 *
 * No secret is typed here: a password goes into the chat's key field.
 */

import { useRef, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { Info, Loader2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { AccountForm } from "@/components/accounts/accounts-page";
import { DavAccountForm } from "@/components/accounts/dav-account-card";
import { useAssistantState } from "@/hooks/use-assistant";
import { presetForAddress } from "@/lib/account-presets";
import { api, ApiError } from "@/lib/api";
import { assistantKeys } from "@/lib/assistant/cache";
import { newClientId, setupDavRequest, setupMailRequest } from "@/lib/assistant/starters";
import { assistantHref } from "@/lib/assistant/url";
import { unavailableWords } from "@/lib/assistant/words";

const ACCOUNTS = "/settings/accounts";

function refusal(err: unknown): string {
  if (err instanceof ApiError && err.status === 503) {
    return "The assistant cannot answer right now. Set the account up by hand instead, or try again later.";
  }
  return `Could not start: ${err instanceof Error && err.message ? err.message : "unknown error"}`;
}

export function AddAccount({ kind, first = false }: { kind: "mail" | "dav"; first?: boolean }) {
  const router = useRouter();
  const qc = useQueryClient();
  const { data: state, isLoading } = useAssistantState();
  const [byHand, setByHand] = useState(false);

  const [email, setEmail] = useState("");
  const [words, setWords] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [connecting, setConnecting] = useState(false);
  const busyRef = useRef(false);
  const clientIdRef = useRef<string | null>(null);

  const preset = kind === "mail" ? presetForAddress(email) : null;
  const title = kind === "mail" ? "Add a mail account" : "Add a calendar and contacts server";

  if (isLoading) return <p className="text-sm text-muted-foreground">Loading…</p>;

  const setupWorks = !!state?.available && !state.setup_unavailable;
  if (byHand || !setupWorks) {
    const notice = !state?.available ? unavailableWords(state?.unavailable_reason) : state.setup_unavailable?.text;
    return (
      <div className="mx-auto flex w-full max-w-xl flex-col gap-4">
        {!first && <h2 className="text-xl font-semibold">{title}</h2>}
        {!setupWorks && (
          <p className="flex items-start gap-2 rounded-md bg-muted px-3 py-2 text-sm text-muted-foreground">
            <Info className="mt-0.5 h-4 w-4 shrink-0" />
            {notice} You can set the account up by hand here.
          </p>
        )}
        {kind === "mail" ? (
          <AccountForm onClose={() => (first ? setByHand(false) : router.push(ACCOUNTS))} />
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

  const ready = kind === "mail" ? /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email.trim()) : words.trim().length > 0;

  const start = async () => {
    if (busyRef.current || !ready) return;
    busyRef.current = true;
    setConnecting(true);
    setError(null);
    clientIdRef.current ??= newClientId();
    try {
      const request =
        kind === "mail" ? setupMailRequest(email, clientIdRef.current) : setupDavRequest(words, clientIdRef.current);
      const chat = await api.assistant.createChat(request);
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
        void start();
      }}
    >
      {!first && <h2 className="text-xl font-semibold">{title}</h2>}
      {kind === "mail" ? (
        <div className="grid gap-1.5">
          <Label htmlFor="setup-email">{first ? "Your email address" : "Email address"}</Label>
          <Input
            id="setup-email"
            type="email"
            autoFocus
            autoComplete="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            placeholder="anna@example.com"
          />
          <p className="text-xs text-muted-foreground">
            The assistant finds the servers for this address and asks you for the password in the chat.
          </p>
        </div>
      ) : (
        <div className="grid gap-1.5">
          <Label htmlFor="setup-words">What do you know about the server?</Label>
          <Textarea
            id="setup-words"
            autoFocus
            value={words}
            maxLength={2000}
            onChange={(e) => setWords(e.target.value)}
            placeholder="My Nextcloud at https://cloud.example.com, my user name is anna"
          />
          <p className="text-xs text-muted-foreground">
            Say it as you would to a person: the address, your user name, which kind of server it is. The assistant asks
            you for the password in the chat, so do not write it here.
          </p>
        </div>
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
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      <Button type="submit" disabled={!ready || connecting}>
        {connecting && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}
        {first ? "Continue" : "Add account"}
      </Button>
      <div className="flex justify-center gap-4 text-sm text-muted-foreground">
        <button type="button" className="hover:underline" onClick={() => setByHand(true)}>
          Set up by hand instead
        </button>
        {!first && (
          <Link href={ACCOUNTS} prefetch={false} className="hover:underline">
            Cancel
          </Link>
        )}
      </div>
    </form>
  );
}
