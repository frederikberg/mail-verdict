"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";

import { ConfirmDialog } from "@/components/ui/confirm-dialog";

/**
 * For an editor whose text is kept nowhere until it is saved: closing it by
 * accident (Escape, a click beside it, Cancel) asks first once something was
 * typed. Saving closes through `onOpenChange` itself and asks nothing.
 */
export function useKeepTyped(
  open: boolean,
  onOpenChange: (open: boolean) => void,
  /** "Discard this rule?" */
  question: string,
  /** The person said yes. */
  onDiscard?: () => void,
): {
  /** Whether a field was typed in since the editor opened. */
  isTyped: () => boolean;
  /** For the editor's content: a field in it was typed in. */
  onInput: () => void;
  /** Takes the place of `onOpenChange` wherever a person closes the editor. */
  requestOpenChange: (open: boolean) => void;
  /** Rendered beside the editor. */
  dialog: ReactNode;
} {
  const typed = useRef(false);
  const [asking, setAsking] = useState(false);
  useEffect(() => {
    typed.current = false;
  }, [open]);
  return {
    isTyped: () => typed.current,
    onInput: () => {
      typed.current = true;
    },
    requestOpenChange: (next) => {
      if (!next && typed.current) {
        setAsking(true);
        return;
      }
      onOpenChange(next);
    },
    dialog: (
      <ConfirmDialog
        open={asking}
        onOpenChange={setAsking}
        title={question}
        description="What you typed is not saved yet and will be lost."
        confirmLabel="Discard"
        onConfirm={() => {
          setAsking(false);
          onDiscard?.();
          onOpenChange(false);
        }}
      />
    ),
  };
}
