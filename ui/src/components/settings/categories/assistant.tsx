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
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { CategoryHeader, FieldRow, SectionCard } from "@/components/settings/blocks";
import { AllowanceBar } from "@/components/assistant/allowance-bar";
import type { AssistantNotes } from "@/types/assistant";
import { useAssistantNotes, useAssistantState, useSaveAssistantNotes } from "@/hooks/use-assistant";
import { useAssistantUserSettings } from "@/hooks/use-assistant-settings";
import { formatRelativeAgo } from "@/lib/format";
import { userLocalStorage } from "@/lib/user-storage";
import { ALWAYS_WAITS, SETUP_IS_FREE, allowanceUsedWords, resetDay, unavailableWords } from "@/lib/assistant/words";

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
      <p className="text-xs text-muted-foreground">{SETUP_IS_FREE}</p>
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
            // The other part is sent as the server last had it; the
            // assistant's part is left alone when only the person's changes.
            const update = part.field === "body" ? { body: draft } : { body: notes.body, assistant_body: draft };
            save.mutate(update, { onSuccess: () => setDraft(null) });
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
