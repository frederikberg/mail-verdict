"use client";

/**
 * A chat's secrets by name: the key button beside the composer lists them
 * and adds one, a secret chip shows one. A value is only ever typed into a
 * key field and goes out in the one request that stores it; nothing here
 * can show a value, since the server never sends one.
 */

import { useRef, useState } from "react";
import { KeyRound, Loader2, Plus } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { KeyInput, SaveKeyField, clearValue, readValue } from "@/components/assistant/key-field";
import { useToast } from "@/hooks/use-toast";
import { api } from "@/lib/api";
import { secretNameProblem } from "@/lib/assistant/starters";
import { formatRelativeAgo } from "@/lib/format";
import type { ChatSecret } from "@/types/assistant";

export function secretStateWords(secret: ChatSecret): string {
  switch (secret.state) {
    case "set":
      return "Entered, not used by an account yet";
    case "used":
      return secret.used_for ? `Used for ${secret.used_for}` : "Used for an account";
    case "refused":
      return "Turned down by the server at sign-in, and forgotten";
    case "expired":
      return "Forgotten: no account used it in time";
    case "removed":
      return "Removed";
    default:
      return "";
  }
}

/** One secret: what became of it, and Replace or Remove while it can
 * still be used. */
export function SecretDetails({ chatId, secret }: { chatId: string; secret: ChatSecret }) {
  const { push } = useToast();
  const [replacing, setReplacing] = useState(false);
  const [removing, setRemoving] = useState(false);
  const live = secret.state === "set" || secret.state === "used";
  const refused = secret.state === "refused";
  return (
    <div className="flex flex-col gap-2 text-sm">
      <div className="flex items-center gap-2 font-medium">
        <KeyRound className="h-4 w-4 text-muted-foreground" />
        {secret.name}
      </div>
      <p className="text-xs text-muted-foreground">
        {secretStateWords(secret)}
        {!refused && ` · entered ${formatRelativeAgo(secret.created_at)}`}
      </p>
      {refused && !replacing && (
        <div className="flex flex-col gap-2">
          <p className="text-xs text-muted-foreground">Saving a new value under this name replaces it.</p>
          <div>
            <Button size="sm" variant="outline" onClick={() => setReplacing(true)}>
              Enter a new value
            </Button>
          </div>
        </div>
      )}
      {live && !replacing && (
        <div className="flex gap-2">
          <Button size="sm" variant="outline" onClick={() => setReplacing(true)}>
            Replace
          </Button>
          <Button
            size="sm"
            variant="outline"
            disabled={removing}
            onClick={() => {
              setRemoving(true);
              api.assistant
                .removeSecret(chatId, secret.name)
                .catch((err: Error) => push(`Could not remove it: ${err.message}`, "error"))
                .finally(() => setRemoving(false));
            }}
          >
            Remove
          </Button>
        </div>
      )}
      {replacing && (
        <SaveKeyField
          autoFocus
          label={`New value for ${secret.name}`}
          save={async (value) => {
            await api.assistant.setSecret(chatId, secret.name, value);
            setReplacing(false);
          }}
        />
      )}
    </div>
  );
}

/** The key button beside a setup chat's composer. */
export function SecretsButton({ chatId, secrets }: { chatId: string; secrets: readonly ChatSecret[] }) {
  const [open, setOpen] = useState(false);
  const [adding, setAdding] = useState(false);
  const [name, setName] = useState("");
  const [filled, setFilled] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const valueRef = useRef<HTMLInputElement>(null);
  const busyRef = useRef(false);

  const nameProblem = name ? secretNameProblem(name, secrets.map((s) => s.name)) : null;

  async function add() {
    const value = readValue(valueRef);
    if (!value || !name || nameProblem || busyRef.current) return;
    busyRef.current = true;
    setSaving(true);
    setError(null);
    try {
      await api.assistant.setSecret(chatId, name, value);
      clearValue(valueRef);
      setFilled(false);
      setName("");
      setAdding(false);
    } catch (err) {
      setError(err instanceof Error && err.message ? `Not saved: ${err.message}` : "Not saved. Try again.");
    } finally {
      busyRef.current = false;
      setSaving(false);
    }
  }

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger
        render={
          <Button
            variant="ghost"
            size="icon"
            className="h-8 w-8 shrink-0"
            aria-label="Passwords and other secrets of this chat"
            title="Passwords and other secrets of this chat"
          />
        }
      >
        <KeyRound className="h-4 w-4" />
      </PopoverTrigger>
      <PopoverContent align="start" className="max-h-[70vh] w-[calc(100vw-1.5rem)] overflow-y-auto p-3 sm:w-80">
        <div className="flex flex-col gap-3">
          <p className="text-sm font-medium">Secrets of this chat</p>
          <p className="text-xs text-muted-foreground">
            Stored encrypted. The assistant can sign in with them but never sees them.
          </p>
          {secrets.length === 0 && <p className="text-sm text-muted-foreground">None yet.</p>}
          {secrets.map((secret) => (
            <div key={secret.name} className="rounded-md border p-2">
              <SecretDetails chatId={chatId} secret={secret} />
            </div>
          ))}
          {adding ? (
            <div className="flex flex-col gap-2 rounded-md border p-2">
              <Input
                aria-label="Name of the secret"
                placeholder="Name, for example smtp-password"
                value={name}
                autoFocus
                autoComplete="off"
                spellCheck={false}
                onChange={(e) => setName(e.target.value.toLowerCase())}
              />
              {nameProblem && <p className="text-xs text-destructive">{nameProblem}</p>}
              <KeyInput inputRef={valueRef} label="Value" placeholder="Value" onFilledChange={setFilled} onEnter={() => void add()} />
              {error && (
                <p role="alert" className="text-xs text-destructive">
                  {error}
                </p>
              )}
              <div className="flex justify-end gap-2">
                <Button size="sm" variant="outline" onClick={() => setAdding(false)}>
                  Cancel
                </Button>
                <Button size="sm" disabled={!name || !!nameProblem || !filled || saving} onClick={() => void add()}>
                  {saving && <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />}
                  Save
                </Button>
              </div>
            </div>
          ) : (
            <Button size="sm" variant="outline" onClick={() => setAdding(true)}>
              <Plus className="mr-1 h-3.5 w-3.5" />
              Add secret
            </Button>
          )}
        </div>
      </PopoverContent>
    </Popover>
  );
}
