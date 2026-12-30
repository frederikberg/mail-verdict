"use client";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import type { ComposeFormControls } from "@/components/mail/compose-form";

interface DiscardChangesDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  controls: { readonly current: ComposeFormControls | null };
  /** Closes the composer. Not called for a draft, which closes it once saved. */
  onClose: () => void;
}

/**
 * What to do with a mail whose composer is closed: save it as a draft, keep it
 * here, delete it, or go on writing. Shared by the compose dialog, the reply
 * box and the draft editor.
 */
export function DiscardChangesDialog({ open, onOpenChange, controls, onClose }: DiscardChangesDialogProps) {
  const leave = (how: "putAside" | "discard") => {
    onOpenChange(false);
    controls.current?.[how]();
    onClose();
  };
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="md">
        <DialogHeader>
          <DialogTitle>Save this message?</DialogTitle>
        </DialogHeader>
        <p className="text-sm text-muted-foreground">
          Save it as a draft, or keep it in this browser, where it waits above your list.
        </p>
        <div className="flex flex-wrap justify-end gap-2">
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          <Button variant="destructive" onClick={() => leave("discard")}>
            Discard
          </Button>
          <Button variant="outline" onClick={() => leave("putAside")}>
            Keep for later
          </Button>
          <Button
            onClick={() => {
              onOpenChange(false);
              controls.current?.saveDraft();
            }}
          >
            Save draft
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
