"use client";

/**
 * The one kind of field a secret is typed into. Its value lives only in
 * the input element: no React state, no store, no storage holds it. It is
 * read from the element at the moment of the request and the element is
 * emptied once the server has taken it. Spell checking and autocorrect are
 * off, since a revealed value would otherwise be offered to the browser's
 * spelling service.
 */

import { useId, useRef, useState, type RefObject } from "react";
import { Eye, EyeOff, Loader2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

export function KeyInput({
  inputRef,
  label,
  id,
  autoFocus,
  onFilledChange,
  onEnter,
  placeholder,
  className,
}: {
  inputRef: RefObject<HTMLInputElement | null>;
  label: string;
  id?: string;
  autoFocus?: boolean;
  /** Whether the field holds anything -- never what. */
  onFilledChange?: (filled: boolean) => void;
  onEnter?: () => void;
  placeholder?: string;
  className?: string;
}) {
  const [revealed, setRevealed] = useState(false);
  const generated = useId();
  const fieldId = id ?? generated;
  return (
    <div className={cn("flex items-center gap-1 rounded-lg border border-input bg-transparent pr-1 focus-within:border-ring focus-within:ring-3 focus-within:ring-ring/50 dark:bg-input/30", className)}>
      <input
        ref={inputRef}
        id={fieldId}
        aria-label={label}
        type={revealed ? "text" : "password"}
        autoComplete="off"
        autoCorrect="off"
        autoCapitalize="off"
        spellCheck={false}
        data-1p-ignore
        data-lpignore="true"
        autoFocus={autoFocus}
        placeholder={placeholder}
        className="h-8 min-w-0 flex-1 bg-transparent px-2.5 text-base outline-none placeholder:text-muted-foreground md:text-sm"
        onInput={(e) => onFilledChange?.(e.currentTarget.value.length > 0)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && !e.nativeEvent.isComposing && onEnter) {
            e.preventDefault();
            onEnter();
          }
        }}
      />
      <button
        type="button"
        className="rounded p-1 text-muted-foreground hover:text-foreground"
        aria-label={revealed ? "Hide what is typed" : "Show what is typed"}
        title={revealed ? "Hide what is typed" : "Show what is typed, on this screen only"}
        aria-pressed={revealed}
        onClick={() => setRevealed((v) => !v)}
      >
        {revealed ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
      </button>
    </div>
  );
}

/** A key field's value at the moment of a request; null for an empty
 * field. */
export function readValue(inputRef: RefObject<HTMLInputElement | null>): string | null {
  const value = inputRef.current?.value ?? "";
  return value.length > 0 ? value : null;
}

export function clearValue(inputRef: RefObject<HTMLInputElement | null>): void {
  if (inputRef.current) inputRef.current.value = "";
}

/** A key field with its own Save: the value goes out in `save` and the
 * field is emptied when that succeeds. On a failure the value stays in the
 * field, so the person can try again without typing it twice. */
export function SaveKeyField({
  label,
  save,
  autoFocus,
  saveLabel = "Save",
  placeholder,
}: {
  label: string;
  save: (value: string) => Promise<void>;
  autoFocus?: boolean;
  saveLabel?: string;
  placeholder?: string;
}) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [filled, setFilled] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const busyRef = useRef(false);

  async function submit() {
    const value = inputRef.current?.value ?? "";
    if (!value || busyRef.current) return;
    busyRef.current = true;
    setSaving(true);
    setError(null);
    try {
      await save(value);
      clearValue(inputRef);
      setFilled(false);
    } catch (err) {
      setError(err instanceof Error && err.message ? `Not saved: ${err.message}` : "Not saved. Try again.");
    } finally {
      busyRef.current = false;
      setSaving(false);
    }
  }

  return (
    <div className="flex flex-col gap-1">
      <div className="flex items-center gap-2">
        <KeyInput
          inputRef={inputRef}
          label={label}
          autoFocus={autoFocus}
          placeholder={placeholder ?? label}
          onFilledChange={setFilled}
          onEnter={() => void submit()}
          className="min-w-0 flex-1"
        />
        <Button size="sm" disabled={!filled || saving} onClick={() => void submit()}>
          {saving && <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />}
          {saveLabel}
        </Button>
      </div>
      {error && (
        <p role="alert" className="text-xs text-destructive">
          {error}
        </p>
      )}
    </div>
  );
}
