"use client";

/**
 * The person's own Assistant settings: this month's allowance, how the
 * assistant acts, and the notes it keeps about them, which they can read
 * and change like any text.
 */

import { useEffect, useRef, useState } from "react";
import { Gauge, Loader2, NotebookPen, ShieldCheck } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { CategoryHeader, FieldRow, SectionCard } from "@/components/settings/blocks";
import { AllowanceBar } from "@/components/assistant/allowance-bar";
import { useAssistantNotes, useAssistantState, useSaveAssistantNotes } from "@/hooks/use-assistant";
import { useAssistantUserSettings } from "@/hooks/use-assistant-settings";
import { formatRelativeAgo } from "@/lib/format";
import { userLocalStorage } from "@/lib/user-storage";
import { allowanceUsedWords, resetDay, unavailableWords } from "@/lib/assistant/words";

function Allowance() {
  const { data: state, isLoading } = useAssistantState();
  if (isLoading) return <p className="text-sm text-muted-foreground">Loading…</p>;
  if (!state) return <p className="text-sm text-muted-foreground">Could not load how much is used.</p>;
  if (!state.allowance.limited) return <p className="text-sm text-muted-foreground">There is no monthly limit for you.</p>;
  const { used_fraction, exhausted, resets_at } = state.allowance;
  return (
    <div className="flex flex-col gap-1.5">
      <AllowanceBar usedFraction={used_fraction} exhausted={exhausted} label="This month's allowance used" />
      <p className="text-sm text-muted-foreground">
        {allowanceUsedWords(exhausted ? 1 : used_fraction)} It starts again on {resetDay(resets_at)}.
        {exhausted && " Your administrator can raise it."}
      </p>
      <p className="text-xs text-muted-foreground">Setting up an account never counts against it.</p>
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
        help="On: every change waits for your yes. Off: changes that can be taken back happen at once and are listed in the chat. Sending, invitations, deleting, rule changes and steps that change many things always wait. The same switch sits at the top of every chat."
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

/** The notes as plain text. What is typed stays until saved or discarded;
 * if the assistant adds to them meanwhile, that is said rather than
 * written over the typing. */
const NOTES_DRAFT_KEY = "mailverdict:assistant-notes-draft";

function storedNotesDraft(): string | null {
  try {
    return userLocalStorage().getItem(NOTES_DRAFT_KEY);
  } catch {
    return null;
  }
}

function Notes() {
  const { data: notes, isLoading, error } = useAssistantNotes();
  const save = useSaveAssistantNotes();
  // Unsaved typing survives leaving the page: it is kept on this device
  // until saved or discarded.
  const [draft, setDraftState] = useState<string | null>(storedNotesDraft);
  const setDraft = (next: string | null) => {
    setDraftState(next);
    try {
      if (next === null) userLocalStorage().removeItem(NOTES_DRAFT_KEY);
      else userLocalStorage().setItem(NOTES_DRAFT_KEY, next);
    } catch {
      // Storage unavailable: the text stays in the field for now.
    }
  };
  const baseRef = useRef<string | null | undefined>(undefined);

  // The version the typing started from; for typing kept from an earlier
  // visit, the version found on arrival.
  useEffect(() => {
    if (!notes) return;
    if (draft === null || baseRef.current === undefined) baseRef.current = notes.updated_at ?? null;
  }, [draft, notes]);

  if (isLoading) return <p className="text-sm text-muted-foreground">Loading…</p>;
  if (error && !notes) return <p className="text-sm text-destructive">Could not load the notes: {error.message}</p>;

  const body = draft ?? notes?.body ?? "";
  const dirty = draft !== null && draft !== (notes?.body ?? "");
  const changedMeanwhile =
    draft !== null && baseRef.current !== undefined && (notes?.updated_at ?? null) !== baseRef.current;

  return (
    <div className="flex flex-col gap-2">
      <Textarea
        aria-label="Notes the assistant keeps about you"
        value={body}
        maxLength={20000}
        rows={10}
        className="min-h-48 font-mono text-sm"
        placeholder="Nothing yet. When you tell the assistant to remember something, it is written here."
        onChange={(e) => setDraft(e.target.value)}
      />
      {changedMeanwhile && (
        <p role="status" className="text-sm text-amber-700 dark:text-amber-400">
          The assistant changed these notes while you were editing. Saving keeps your version;{" "}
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
          disabled={!dirty || save.isPending}
          onClick={() => {
            if (draft === null) return;
            save.mutate(draft, { onSuccess: () => setDraft(null) });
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
        {notes?.updated_at && !dirty && (
          <span className="text-xs text-muted-foreground">Changed {formatRelativeAgo(notes.updated_at)}</span>
        )}
      </div>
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
      <SectionCard icon={ShieldCheck} title="How it acts">
        <Behaviour />
      </SectionCard>
      <SectionCard
        icon={NotebookPen}
        title="Notes the assistant keeps about you"
        description="It reads these at the start of every chat. Anything here it believes, so correct what is wrong."
      >
        <Notes />
      </SectionCard>
    </div>
  );
}
