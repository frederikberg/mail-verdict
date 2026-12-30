"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { History, Trash2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { useToast } from "@/hooks/use-toast";
import { formatRelativeDate } from "@/lib/format";
import { newIdempotencyKey } from "@/lib/idempotency-key";
import { dropForm, keepForm, keptForms, type KeptForm } from "@/lib/kept-forms";

/**
 * Keeps what is typed into a form that is saved in one go, and offers what an
 * earlier opening of the same form left behind.
 */
export function useKeptForm<T>({
  form, noun, open, isDirty, title, values, onTake, onOpen,
}: {
  /** Which form this is, for the entries to be found again there. */
  form: string;
  /** "event" */
  noun: string;
  open: boolean;
  /** Whether the form holds more than what it opened with. */
  isDirty: boolean;
  title: string;
  values: T;
  /** Fills the form with what was kept. */
  onTake: (values: T) => void;
  /** Opens the form: one left behind is then named once when the page comes up. */
  onOpen?: () => void;
}): {
  /** Rendered at the top of the form. */
  offer: ReactNode;
  /** The form was saved, or thrown away on purpose. */
  done: () => void;
} {
  const { push } = useToast();
  const [offered, setOffered] = useState<KeptForm<T>[]>([]);
  const [id, setId] = useState<string | null>(null);
  const isDone = useRef(false);

  const latest = useRef({ form, isDirty, title, values, id });
  latest.current = { form, isDirty, title, values, id };
  const written = useRef<string | null>(null);
  // Of the last opening, also once it is closed.
  const mine = useRef<string | null>(null);

  const keep = useCallback(() => {
    const now = latest.current;
    if (now.id === null || isDone.current) return;
    if (!now.isDirty) {
      if (written.current !== null) dropForm(now.id);
      written.current = null;
      return;
    }
    const content = JSON.stringify([now.title, now.values]);
    if (content === written.current) return;
    written.current = content;
    keepForm({ id: now.id, form: now.form, title: now.title.trim(), values: now.values, savedAt: Date.now() });
  }, []);

  useLayoutEffect(() => {
    if (!open) return;
    const opening = newIdempotencyKey();
    mine.current = opening;
    latest.current.id = opening;
    isDone.current = false;
    written.current = null;
    setId(opening);
    setOffered(keptForms<T>(form));
    const timer = setInterval(keep, 1000);
    window.addEventListener("pagehide", keep);
    document.addEventListener("visibilitychange", keep);
    return () => {
      clearInterval(timer);
      window.removeEventListener("pagehide", keep);
      document.removeEventListener("visibilitychange", keep);
      keep();
      latest.current.id = null;
      setId(null);
    };
  }, [open, form, keep]);

  // Said once, when the page comes up again after it was left.
  const saidRef = useRef(false);
  useEffect(() => {
    if (saidRef.current || !onOpen) return;
    saidRef.current = true;
    const [last] = keptForms<T>(form);
    if (!last || Date.now() - last.savedAt > 12 * 3600_000) return;
    push(`Not saved, kept for you: ${last.title || `new ${noun}`}`, "info", 10_000, {
      label: "Open", onClick: onOpen,
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const without = (entry: KeptForm<T>) => setOffered((all) => all.filter((e) => e.id !== entry.id));

  return {
    done: () => {
      isDone.current = true;
      if (mine.current !== null) dropForm(mine.current);
    },
    offer: offered.length > 0 && (
      <ul aria-label={`Not saved: ${noun}`} className="flex flex-col gap-1 rounded-md border bg-muted/40 p-2 text-sm">
        {offered.map((entry) => (
          <li key={entry.id} className="flex min-w-0 items-center gap-2">
            <History className="h-4 w-4 shrink-0 text-muted-foreground" />
            <span className="min-w-0 flex-1 truncate">
              Not saved: <span className="font-medium">{entry.title || `new ${noun}`}</span>
              <span className="text-muted-foreground"> · {formatRelativeDate(new Date(entry.savedAt).toISOString())}</span>
            </span>
            <Button
              type="button"
              size="sm"
              className="h-7"
              onClick={() => {
                // What was typed into this opening meanwhile stays as an entry.
                if (isDirty) {
                  keepForm({
                    id: newIdempotencyKey(), form, title: title.trim(), values, savedAt: Date.now(),
                  });
                }
                onTake(entry.values);
                // Written under this opening's own name before the old goes.
                if (id !== null) keepForm({ ...entry, id });
                dropForm(entry.id);
                setOffered(keptForms<T>(form).filter((e) => e.id !== id));
              }}
            >
              Continue
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              title="Delete"
              aria-label={`Delete: ${entry.title || `new ${noun}`}`}
              onClick={() => {
                dropForm(entry.id);
                without(entry);
                push(`Deleted: ${entry.title || `new ${noun}`}`, "info", 10_000, {
                  label: "Undo",
                  onClick: () => {
                    keepForm(entry);
                    setOffered((all) => [entry, ...all]);
                  },
                });
              }}
            >
              <Trash2 className="h-3.5 w-3.5" />
            </Button>
          </li>
        ))}
      </ul>
    ),
  };
}
