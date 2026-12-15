"use client";

/**
 * The person's own Assistant settings: this month's allowance and what it
 * cost, their own Anthropic key, how the assistant acts, and the notes it
 * keeps about them, which they can read and change like any text.
 */

import { useEffect, useRef, useState } from "react";
import { Gauge, KeyRound, Loader2, NotebookPen, ShieldCheck } from "lucide-react";

import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { CategoryHeader, FieldRow, SectionCard } from "@/components/settings/blocks";
import { AllowanceBar } from "@/components/assistant/allowance-bar";
import type { AssistantNotes } from "@/types/assistant";
import { useAssistantNotes, useAssistantState, useOwnAssistantKey, useSaveAssistantNotes } from "@/hooks/use-assistant";
import { ApiError } from "@/lib/api";
import { useAssistantUserSettings } from "@/hooks/use-assistant-settings";
import { formatRelativeAgo } from "@/lib/format";
import { userLocalStorage } from "@/lib/user-storage";
import {
  ALWAYS_WAITS,
  SETUP_IS_FREE,
  allowanceUsedWords,
  euroAmount,
  resetDay,
  unavailableWords,
} from "@/lib/assistant/words";

/** "€0.42 used this month", or why the amount is not known. */
function CostLine({ eur, where }: { eur: number | null; where: string }) {
  if (eur === null) {
    return (
      <p className="text-sm text-muted-foreground">
        What this month cost {where} is unknown: a model used has no price on this server.
      </p>
    );
  }
  return (
    <p className="text-sm">
      <span className="font-medium tabular-nums">{euroAmount(eur)}</span>{" "}
      <span className="text-muted-foreground">used this month {where}, estimated from the tokens.</span>
    </p>
  );
}

function Allowance() {
  const { data: state, isLoading } = useAssistantState();
  if (isLoading) return <p className="text-sm text-muted-foreground">Loading…</p>;
  if (!state) return <p className="text-sm text-muted-foreground">Could not load how much is used.</p>;
  if (state.own_key.configured && state.own_key.applies) {
    return (
      <div className="flex flex-col gap-1.5">
        <p className="text-sm text-muted-foreground">Your own Anthropic key pays for your chats, so there is no monthly limit.</p>
        <CostLine eur={state.own_key.used_eur} where="on your key" />
      </div>
    );
  }
  const { limited, used_fraction, exhausted, resets_at, used_eur } = state.allowance;
  if (!limited) {
    return (
      <div className="flex flex-col gap-1.5">
        <p className="text-sm text-muted-foreground">There is no monthly limit for you.</p>
        <CostLine eur={used_eur} where="on this server" />
      </div>
    );
  }
  return (
    <div className="flex flex-col gap-1.5">
      <AllowanceBar usedFraction={used_fraction} exhausted={exhausted} label="This month's allowance used" />
      <p className="text-sm text-muted-foreground">
        {allowanceUsedWords(exhausted ? 1 : used_fraction)} It starts again on {resetDay(resets_at)}.
        {exhausted && " Your administrator can raise it, or you can use your own key below."}
      </p>
      <CostLine eur={used_eur} where="on this server" />
      <p className="text-xs text-muted-foreground">{SETUP_IS_FREE}</p>
    </div>
  );
}

/** Why a key was not stored, and that nothing changed. */
function keyRefusalWords(error: Error): string {
  if (error instanceof ApiError && error.message === "key_refused") {
    const said = (error.body as { provider_said?: string | null } | undefined)?.provider_said;
    return `Anthropic refused this key${said ? `: ${said}` : ""}. Nothing was stored.`;
  }
  if (error instanceof ApiError && error.message === "own_key_not_used") {
    return "This server's assistant does not run on Anthropic, so a key of your own is not used. Nothing was stored.";
  }
  if (error instanceof ApiError && error.message === "rate_limited") {
    return "Too many key checks just now. Wait a minute and try again. Nothing was stored.";
  }
  if (error instanceof ApiError && error.message === "no_encryption_key") {
    return "This server cannot store keys: it has no encryption key. Your administrator can set one.";
  }
  return `Not stored: ${error.message}`;
}

function OwnKey() {
  const { data: state } = useAssistantState();
  const { save, clear } = useOwnAssistantKey();
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState("");
  const [confirmClear, setConfirmClear] = useState(false);
  const status = state?.own_key;
  const configured = status?.configured === true;
  // On another provider than Anthropic a key is not used: none can be added,
  // and a stored one can only be removed.
  const applies = status?.applies !== false;

  const cancel = () => {
    setEditing(false);
    setValue("");
    save.reset();
  };

  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center gap-3">
        <span className="text-sm">
          {!status ? "…" : !configured ? "No key of your own" : status.hint ? `Your key ending …${status.hint}` : "Your key, which can no longer be read"}
        </span>
        <div className="ml-auto flex gap-2">
          {!editing && applies && (
            <Button variant="outline" size="sm" disabled={!status} onClick={() => setEditing(true)}>
              {configured ? "Replace key" : "Add key"}
            </Button>
          )}
          {configured && !editing && (
            <Button variant="ghost" size="sm" onClick={() => setConfirmClear(true)}>
              Remove
            </Button>
          )}
        </div>
      </div>
      {!applies && (
        <p className="text-sm text-muted-foreground">
          This server&apos;s assistant runs on {state?.provider ?? "another provider"}, not Anthropic, so a key of your own is not used
          {configured ? " while it does: your chats count against the monthly allowance." : "."}
        </p>
      )}
      {editing && applies && (
        <form
          className="flex flex-col gap-2 sm:flex-row"
          onSubmit={(e) => {
            e.preventDefault();
            if (value.trim() === "" || save.isPending) return;
            save.mutate(value.trim(), { onSuccess: cancel });
          }}
        >
          <Input
            autoFocus
            type="password"
            autoComplete="off"
            aria-label="Your Anthropic API key"
            placeholder="Paste key (sk-ant-…)"
            value={value}
            onChange={(e) => setValue(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape") cancel();
            }}
          />
          <div className="flex gap-2">
            <Button type="submit" size="sm" disabled={value.trim() === "" || save.isPending}>
              {save.isPending && <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />}
              {save.isPending ? "Checking" : "Save"}
            </Button>
            <Button type="button" variant="ghost" size="sm" onClick={cancel}>
              Cancel
            </Button>
          </div>
        </form>
      )}
      {save.error && (
        <p role="alert" className="text-sm text-destructive">
          {keyRefusalWords(save.error)}
        </p>
      )}
      {clear.error && (
        <p role="alert" className="text-sm text-destructive">
          Not removed: {clear.error.message}
        </p>
      )}
      <ConfirmDialog
        open={confirmClear}
        onOpenChange={setConfirmClear}
        title="Remove your key?"
        description="Your chats go back to this server's key, and your monthly allowance applies again. The key is deleted from this server."
        confirmLabel="Remove key"
        isConfirming={clear.isPending}
        onConfirm={() => clear.mutate(undefined, { onSuccess: () => setConfirmClear(false) })}
      />
    </div>
  );
}

function Behaviour() {
  const { askBeforeChanges, technical, loaded, set } = useAssistantUserSettings();
  return (
    <>
      <FieldRow
        inline
        label="Ask before changes"
        htmlFor="assistant-ask"
        help={`On: every change waits for your yes. Off: changes that can be taken back happen at once and are listed in the chat. ${ALWAYS_WAITS} The same switch sits at the top of every chat.`}
      >
        <Switch
          id="assistant-ask"
          checked={askBeforeChanges}
          disabled={!loaded}
          onCheckedChange={(checked: boolean) => void set("ask_before_changes", checked)}
        />
      </FieldRow>
      <FieldRow
        inline
        label="Show technical details"
        htmlFor="assistant-technical"
        help="Adds the calls behind each step, the model and the tokens used, and how full a chat is."
      >
        <Switch
          id="assistant-technical"
          checked={technical}
          disabled={!loaded}
          onCheckedChange={(checked: boolean) => void set("show_technical_details", checked)}
        />
      </FieldRow>
    </>
  );
}

/** One part of the notes as plain text. What is typed stays until saved or
 * discarded; if the assistant changes the notes meanwhile, that is said
 * rather than written over the typing. */
interface NotesPart {
  field: "body" | "assistant_body";
  label: string;
  placeholder: string;
  draftKey: string;
}

const PERSON_NOTES: NotesPart = {
  field: "body",
  label: "Notes you wrote for the assistant",
  placeholder: "Nothing yet. Write down what the assistant should always keep in mind.",
  draftKey: "mailverdict:assistant-notes-draft",
};

const ASSISTANT_NOTES: NotesPart = {
  field: "assistant_body",
  label: "What the assistant wrote down itself",
  placeholder: "Nothing yet. When the assistant notes something for next time, it is written here.",
  draftKey: "mailverdict:assistant-own-notes-draft",
};

function storedNotesDraft(key: string): string | null {
  try {
    return userLocalStorage().getItem(key);
  } catch {
    return null;
  }
}

function NotesField({ part, notes }: { part: NotesPart; notes: AssistantNotes | undefined }) {
  const save = useSaveAssistantNotes();
  // Unsaved typing survives leaving the page: it is kept on this device
  // until saved or discarded.
  const [draft, setDraftState] = useState<string | null>(() => storedNotesDraft(part.draftKey));
  const setDraft = (next: string | null) => {
    setDraftState(next);
    try {
      if (next === null) userLocalStorage().removeItem(part.draftKey);
      else userLocalStorage().setItem(part.draftKey, next);
    } catch {
      // Storage unavailable: the text stays in the field for now.
    }
  };
  const baseRef = useRef<string | undefined>(undefined);
  const saved = notes?.[part.field] ?? "";

  // The text the typing started from; for typing kept from an earlier
  // visit, the text found on arrival.
  useEffect(() => {
    if (!notes) return;
    if (draft === null || baseRef.current === undefined) baseRef.current = saved;
  }, [draft, notes, saved]);

  const body = draft ?? saved;
  const dirty = draft !== null && draft !== saved;
  const changedMeanwhile = draft !== null && baseRef.current !== undefined && saved !== baseRef.current;

  return (
    <div className="flex flex-col gap-2">
      <Label htmlFor={`assistant-notes-${part.field}`} className="font-medium">
        {part.label}
      </Label>
      <Textarea
        id={`assistant-notes-${part.field}`}
        value={body}
        maxLength={20000}
        className="min-h-32 font-mono text-sm"
        placeholder={part.placeholder}
        onChange={(e) => setDraft(e.target.value)}
      />
      {changedMeanwhile && (
        <p role="status" className="text-sm text-amber-700 dark:text-amber-400">
          These notes changed while you were editing. Saving keeps your version;{" "}
          <button type="button" className="underline" onClick={() => setDraft(null)}>
            show the new version
          </button>{" "}
          to discard your edits.
        </p>
      )}
      {save.error && <p role="alert" className="text-sm text-destructive">Not saved: {save.error.message}</p>}
      <div className="flex items-center gap-2">
        <Button
          size="sm"
          disabled={!dirty || save.isPending || !notes}
          onClick={() => {
            if (draft === null || !notes) return;
            // Only this part goes out; the server keeps the other as it is.
            save.mutate({ [part.field]: draft }, { onSuccess: () => setDraft(null) });
          }}
        >
          {save.isPending && <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />}
          Save
        </Button>
        {dirty && (
          <Button size="sm" variant="outline" disabled={save.isPending} onClick={() => setDraft(null)}>
            Discard
          </Button>
        )}
      </div>
    </div>
  );
}

function Notes() {
  const { data: notes, isLoading, error } = useAssistantNotes();
  if (isLoading) return <p className="text-sm text-muted-foreground">Loading…</p>;
  if (error && !notes) return <p className="text-sm text-destructive">Could not load the notes: {error.message}</p>;
  return (
    <div className="flex flex-col gap-4">
      <NotesField part={PERSON_NOTES} notes={notes} />
      <NotesField part={ASSISTANT_NOTES} notes={notes} />
      {notes?.updated_at && (
        <span className="text-xs text-muted-foreground">Changed {formatRelativeAgo(notes.updated_at)}</span>
      )}
    </div>
  );
}

export function AssistantSettings() {
  const { data: state } = useAssistantState();
  return (
    <div className="flex flex-col gap-4">
      <CategoryHeader
        title="Assistant"
        description={
          state?.provider
            ? `What you ask, and the mail the assistant reads to answer, is sent to ${state.provider} to produce the answer.`
            : undefined
        }
      />
      {state && !state.available && (
        <p className="rounded-md bg-muted px-3 py-2 text-sm text-muted-foreground">{unavailableWords(state.unavailable_reason)}</p>
      )}
      <SectionCard icon={Gauge} title="This month">
        <Allowance />
      </SectionCard>
      <SectionCard
        icon={KeyRound}
        title="Your own Anthropic key"
        description="With a key of your own, your chats are billed to your Anthropic account instead of this server's, and the monthly allowance does not apply. It is checked with Anthropic before it is stored, kept encrypted, and never shown again."
      >
        <OwnKey />
      </SectionCard>
      <SectionCard icon={ShieldCheck} title="How it acts">
        <Behaviour />
      </SectionCard>
      <SectionCard
        icon={NotebookPen}
        title="Notes the assistant keeps about you"
        description="It reads both parts at the start of every chat. It follows what you wrote; what it wrote itself it treats as its own observations, so correct what is wrong."
      >
        <Notes />
      </SectionCard>
    </div>
  );
}
