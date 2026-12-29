"use client";

import { useEffect, useRef, useState } from "react";
import { Loader2, Paperclip, Send, Save, X, ChevronDown } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/badge";
import { Truncate } from "@/components/ui/truncate";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { RecipientField, type RecipientKind } from "@/components/contacts/recipient-field";
import { MailEditorLazy } from "@/components/mail/editor/mail-editor-lazy";
import { buildQuotedMessageHtml } from "@/components/mail/editor/quoted-message-node";
import { rewriteInlineImageSrcs } from "@/components/mail/editor/inline-image";
import type { MailEditorHandle } from "@/components/mail/editor/mail-editor";
import {
  ComposeResizeControlsBar,
  useComposeResize,
} from "@/components/mail/editor/resizable-panel";
import { DiscardChangesDialog } from "@/components/mail/discard-changes-dialog";
import { useCreateOutbox } from "@/hooks/use-outbox";
import { useIdentities } from "@/hooks/use-identities";
import { useToast } from "@/hooks/use-toast";
import {
  clearComposeRecovery,
  composeRecoveryKey,
  readComposeRecovery,
  writeComposeRecovery,
} from "@/lib/compose-recovery";
import { newIdempotencyKey } from "@/lib/idempotency-key";
import { cn } from "@/lib/utils";
import type { Identity, OutboxCreateRequest } from "@/types/api";

/** "Frederik Berg <frederik.berg@posteo.net>", or the bare address when
 * there's no display name. Several identities sharing one display name
 * are only told apart by the address, so the address is never dropped --
 * the whole point of showing this instead of the display name alone. */
export function formatIdentityLabel(identity: Identity): string {
  return identity.display_name
    ? `${identity.display_name} <${identity.address}>`
    : identity.address;
}

/** A message quoted or forwarded into the composer -- see reply-box.tsx,
 * which is what fetches messages/:id/quote and builds this. */
export interface ComposeQuote {
  html: string;
  attribution: string;
}

/** The subset of ComposeForm's submit machinery a host surface (the
 * dialog, the reply box, the draft editor) needs to drive its own close
 * button -- saving as a draft before actually closing. */
export interface ComposeFormControls {
  saveDraft: () => void;
  /** Drops this composer's local recovery buffer -- every host's own
   * discard path calls this alongside whatever it already does, since a
   * deliberate discard means there is nothing left to offer back. A
   * successful send or save clears it on its own. */
  clearRecovery: () => void;
}

interface ComposeFormProps {
  accountId: string;
  defaultTo?: string[];
  defaultCc?: string[];
  defaultBcc?: string[];
  defaultSubject?: string;
  /** Which identity to preselect -- a reply resolves this to whichever
   * of the account's identities the original message was addressed to;
   * a fresh compose leaves it unset and falls back to the account's
   * starred default, the same way the API itself does when no
   * identity_id is sent at all. */
  defaultIdentityId?: string;
  /** The host renders its own From control (grouped across every account,
   * for a fresh message that isn't tied to one account yet) and drives
   * this composer's identity purely through `defaultIdentityId` -- see
   * compose-dialog.tsx. Without this, a reply or forward's own From
   * control (one account's identities) renders as usual. */
  hideIdentityPicker?: boolean;
  /** A previously-saved draft's full HTML body, reopened as-is --
   * mutually exclusive with `quote` (a draft that itself quoted
   * something already has that quote embedded in this HTML). */
  defaultBodyHtml?: string;
  /** A reply or forward's quoted original, embedded as the editor's
   * initial content alongside an empty paragraph to type into. */
  quote?: ComposeQuote;
  /** The `> `-prefixed plain-text form of `quote`, appended to the
   * editor's own markdown export to build body_text. */
  quotedText?: string;
  inReplyTo?: string;
  references?: string[];
  /** The messages.id of a draft being edited or sent from -- both buttons
   * insert with this set, so PostIMAP replaces the draft in place instead
   * of leaving it behind as a duplicate. */
  replacesMessageId?: string;
  /** Pre-attached files, e.g. a forward carrying the original's attachments. */
  initialAttachments?: File[];
  /** Takes up what this composer held when it was last left, without asking. */
  continues?: boolean;
  /** Pasted images `defaultBodyHtml` references by content id -- see
   * MailEditor's own prop of the same name. */
  initialInlineImages?: ReadonlyArray<{ contentId: string; file: File }>;
  /** Attachments this composer should have carried and could not be given
   * back -- named in an alert so the composer never looks complete while
   * it is not. */
  unrestoredAttachments?: string[];
  /** Inline reply box styling instead of a standalone dialog form. */
  compact?: boolean;
  onDone: () => void;
  /** Whether there is anything here that would be lost by closing
   * without saving -- the host surface uses this to decide whether
   * closing needs to ask first. */
  onDirtyChange?: (dirty: boolean) => void;
  onControlsReady?: (controls: ComposeFormControls) => void;
  /** The resizable panel's maximize toggle, one level up -- "fill the
   * window" is a different CSS change for a modal dialog than for a
   * panel anchored at the bottom of the reading pane, so each host
   * decides what its own maximized layout looks like. */
  onMaximizedChange?: (maximized: boolean) => void;
}

/** Shared body for the new-mail dialog, the inline reply box, and the draft editor. */
export function ComposeForm({
  accountId,
  defaultTo = [],
  defaultCc = [],
  defaultBcc = [],
  defaultSubject = "",
  defaultIdentityId,
  hideIdentityPicker = false,
  defaultBodyHtml,
  quote,
  quotedText = "",
  inReplyTo,
  references,
  replacesMessageId,
  initialAttachments = [],
  continues = false,
  initialInlineImages,
  unrestoredAttachments = [],
  compact = false,
  onDone,
  onDirtyChange,
  onControlsReady,
  onMaximizedChange,
}: ComposeFormProps) {
  const resize = useComposeResize();
  useEffect(() => {
    onMaximizedChange?.(resize.isMaximized);
    // onMaximizedChange is expected stable, the same reasoning
    // onDirtyChange's own effect below gives -- only isMaximized itself
    // should re-trigger this.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [resize.isMaximized]);

  const [to, setTo] = useState<string[]>(defaultTo);
  const [cc, setCc] = useState<string[]>(defaultCc);
  const [bcc, setBcc] = useState<string[]>(defaultBcc);
  const [showCcBcc, setShowCcBcc] = useState(defaultCc.length > 0 || defaultBcc.length > 0);

  /** One address out of one recipient list and into another -- a chip
   * dragged between fields or moved from its menu. */
  const moveRecipient = (email: string, from: RecipientKind, to: RecipientKind) => {
    const setters = { to: setTo, cc: setCc, bcc: setBcc };
    setters[from]((list) => list.filter((e) => e !== email));
    setters[to]((list) => (list.includes(email) ? list : [...list, email]));
    if (to !== "to") setShowCcBcc(true);
  };
  const [subject, setSubject] = useState(defaultSubject);
  const [attachments, setAttachments] = useState<File[]>(initialAttachments);
  const [identityId, setIdentityId] = useState("");
  const [bodyDirty, setBodyDirty] = useState(false);
  // Set the moment a recovered snapshot is applied -- restoring only the
  // header fields could otherwise leave to/cc/bcc/subject identical to
  // this composer's own defaults (nothing but the body changed), which
  // isDirty's field comparison below would then read as clean even
  // though there is a recovered body that still has nowhere durable to
  // go until the reader acts on it again.
  const [justRestored, setJustRestored] = useState(false);
  const [recoveredBodyHtml, setRecoveredBodyHtml] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  // A ref, not the mutation's own isPending: that is react-query's state as
  // of the last render, so two submits reaching this handler in the same
  // tick (a fast double-click or double Enter, before React has re-rendered
  // the disabled button) would both read it as false and both fire. A ref
  // is read and written synchronously, with no render in between, so the
  // second one sees what the first just set.
  const submittingRef = useRef(false);
  const [isSubmitting, setIsSubmitting] = useState(false);
  // "sending" covers the form and shows only that the message is on its
  // way, so there is nothing left on screen to press twice. The form stays
  // mounted and laid out underneath -- invisible and inert rather than
  // removed, so the host does not shrink under the pointer and a second
  // click of a double click lands on the overlay instead of outside the
  // dialog (an outside press is a close request). Kept mounted is also
  // what brings it back exactly as it was if the send fails.
  const [phase, setPhase] = useState<"editing" | "sending">("editing");
  const [submitError, setSubmitError] = useState<string | null>(null);
  // Set once a submit succeeds and never cleared: what this composer held
  // has been sent or saved, so nothing in it is unsaved any more, and
  // submittingRef stays set so a later submit -- a host that has not
  // closed it yet, a stray Enter -- has nothing left to do.
  const [completed, setCompleted] = useState(false);
  // One per kind for this composer's lifetime: the server answers a repeat
  // of either with the row the first one created (outbox/submissions.py).
  // Per kind, since a draft save and a send are never the same request.
  const [idempotencyKeys] = useState(() => ({
    send: newIdempotencyKey(),
    draft: newIdempotencyKey(),
  }));

  const { data: identities } = useIdentities(accountId);
  const createOutbox = useCreateOutbox();
  const { push: pushToast } = useToast();

  // Never `undefined`, per the trap that costs the most hours in this
  // codebase: a Select whose value starts `undefined` decides on that
  // first render that it is uncontrolled, and never picks up a real
  // value set later once the identities query resolves.
  const effectiveIdentityId =
    identityId || defaultIdentityId || identities?.find((i) => i.is_default)?.id || "";

  const editorHandle = useRef<MailEditorHandle | null>(null);

  // A recovered body wins over the server-provided one -- it can only
  // exist if this exact composer was left dirty since, which is more
  // recent than whatever the server currently holds.
  const initialHtml =
    recoveredBodyHtml ?? defaultBodyHtml ?? (quote ? `<p></p>${buildQuotedMessageHtml(quote)}` : "");

  const initialSnapshot = useRef({
    to: defaultTo,
    cc: defaultCc,
    bcc: defaultBcc,
    subject: defaultSubject,
    attachmentNames: initialAttachments.map((f) => f.name),
  });

  const isDirty =
    !completed &&
    (bodyDirty ||
      justRestored ||
      JSON.stringify(to) !== JSON.stringify(initialSnapshot.current.to) ||
      JSON.stringify(cc) !== JSON.stringify(initialSnapshot.current.cc) ||
      JSON.stringify(bcc) !== JSON.stringify(initialSnapshot.current.bcc) ||
      subject !== initialSnapshot.current.subject ||
      JSON.stringify(attachments.map((f) => f.name)) !==
        JSON.stringify(initialSnapshot.current.attachmentNames));

  // Which local recovery slot this composer's own crash/reload/close-tab
  // buffer lives in -- see compose-recovery.ts. Not `to`/`cc`/`bcc`
  // themselves: those are exactly what a restore below would overwrite,
  // and recomputing this from them would make the key move under its own
  // feet the moment a recovery is applied.
  const recoveryKey = composeRecoveryKey(replacesMessageId, inReplyTo);

  useEffect(() => {
    const recovered = readComposeRecovery(recoveryKey);
    if (!recovered) return;
    const restore = () => {
      setTo(recovered.to);
      setCc(recovered.cc);
      setBcc(recovered.bcc);
      if (recovered.cc.length > 0 || recovered.bcc.length > 0) setShowCcBcc(true);
      setSubject(recovered.subject);
      setRecoveredBodyHtml(recovered.bodyHtml);
      setJustRestored(true);
    };
    if (continues) {
      restore();
      return;
    }
    pushToast("Recovered unsaved text from an earlier session.", "info", 0, {
      label: "Restore",
      onClick: restore,
    });
    // Deliberately mount-only -- recoveryKey does not change across this
    // component's lifetime (it is derived from props that identify which
    // composer this is, not from anything this effect itself writes).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Sampled on an interval rather than debounced off a keystroke: the
  // editor's own dirty flag flips true once and stays there, so nothing
  // re-fires an effect keyed on it for every later keystroke the way a
  // real debounce would need. Polling the live editor handle while dirty
  // is simpler and just as effective for what this is protecting against.
  useEffect(() => {
    if (!isDirty) return;
    const interval = setInterval(() => {
      writeComposeRecovery(recoveryKey, {
        to, cc, bcc, subject,
        bodyHtml: editorHandle.current?.getHTML() ?? "",
      });
    }, 1000);
    return () => clearInterval(interval);
  }, [isDirty, recoveryKey, to, cc, bcc, subject]);

  useEffect(() => {
    onDirtyChange?.(isDirty);
    // Deliberately every render rather than a narrower dependency list --
    // isDirty is a cheap derived value, not a reference the caller needs
    // held stable, and listing its inputs one by one here would just be
    // isDirty's own definition duplicated.
  });

  /** The request body plus the full attachment file list -- a pasted
   * image still referenced in the document (editorHandle's own
   * getInlineImages(), which already excludes one that was since deleted)
   * is appended after the picked-file attachments, in the same order its
   * content id is appended to inline_attachment_content_ids, so the two
   * lists line up positionally the way the API expects. */
  const buildRequest = (
    kind: "send" | "draft",
  ): { data: OutboxCreateRequest; files: File[] } => {
    const empty = editorHandle.current?.isEmpty() ?? true;
    const rawHtml = empty ? undefined : editorHandle.current?.getHTML();
    const inlineImages = empty ? [] : (editorHandle.current?.getInlineImages() ?? []);
    // The blob: src is only ever a display convenience for this browser
    // tab -- the recipient's client resolves cid: against the matching
    // inline attachment instead.
    const html = rawHtml ? rewriteInlineImageSrcs(rawHtml) : rawHtml;
    const markdown = empty ? "" : (editorHandle.current?.getMarkdown() ?? "");
    return {
      data: {
        account_id: accountId,
        kind,
        to,
        cc,
        bcc,
        subject,
        body_text: `${markdown}${quotedText}`,
        body_html: html,
        in_reply_to: inReplyTo,
        references,
        identity_id: effectiveIdentityId || undefined,
        replaces_message_id: replacesMessageId,
        inline_attachment_content_ids: [
          ...attachments.map(() => null),
          ...inlineImages.map((image) => image.contentId),
        ],
        idempotency_key: idempotencyKeys[kind],
      },
      files: [...attachments, ...inlineImages.map((image) => image.file)],
    };
  };

  const submit = (kind: "send" | "draft") => {
    // Checked and set before anything else so a second call reaching this
    // function while the first is still in flight -- whichever kind either
    // one is -- returns immediately rather than mutating a second time.
    if (submittingRef.current) return;
    const { data, files } = buildRequest(kind);
    if (kind === "send" && data.to.length === 0) {
      pushToast("Add at least one recipient", "warning");
      return;
    }
    submittingRef.current = true;
    setIsSubmitting(true);
    setSubmitError(null);
    if (kind === "send") setPhase("sending");
    createOutbox.mutate(
      { data, attachments: files },
      {
        onSuccess: (result) => {
          setCompleted(true);
          // A staged send (undo window above zero) is reported through
          // the undo banner instead of a toast -- the two would say the
          // same thing twice, and the banner is also where cancelling it
          // lives.
          if (!("send_after" in result)) {
            pushToast(
              kind === "send" ? "Message queued for sending" : "Draft saved",
              "success",
            );
          }
          clearComposeRecovery(recoveryKey);
          onDone();
        },
        onError: (err) => {
          submittingRef.current = false;
          setIsSubmitting(false);
          setPhase("editing");
          setSubmitError(`${kind === "send" ? "Not sent" : "Not saved"}: ${err.message}`);
        },
      },
    );
  };

  const submitRef = useRef(submit);
  submitRef.current = submit;

  useEffect(() => {
    onControlsReady?.({
      saveDraft: () => submitRef.current("draft"),
      clearRecovery: () => clearComposeRecovery(recoveryKey),
    });
    // onControlsReady is called once -- submitRef.current is always the
    // latest submit, so the host surface's close button never sends a
    // stale snapshot of the form even though this effect itself never
    // re-runs. recoveryKey does not change across this component's
    // lifetime either, for the same reason the offer effect above does
    // not depend on it changing.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const form = (
    <div
      inert={phase === "sending"}
      className={cn(
        "flex flex-col gap-2",
        resize.isMaximized && "h-full min-h-0 flex-1",
        phase === "sending" && "invisible",
      )}
    >
      {unrestoredAttachments.length > 0 && (
        <p role="alert" className="text-sm text-destructive">
          Not restored: {unrestoredAttachments.join(", ")}. Attach{" "}
          {unrestoredAttachments.length === 1 ? "it" : "them"} again before sending.
        </p>
      )}
      {!compact && (
        <RecipientField kind="to" value={to} onChange={setTo} onMove={moveRecipient} placeholder="To" />
      )}
      {compact && (
        <div className="grid grid-cols-[auto_1fr] items-center gap-2">
          <span className="text-xs text-muted-foreground">To</span>
          <RecipientField
            kind="to" value={to} onChange={setTo} onMove={moveRecipient} placeholder="Recipients"
          />
        </div>
      )}

      {!showCcBcc && (
        <button
          type="button"
          className="flex w-fit items-center gap-1 text-xs text-muted-foreground hover:text-foreground"
          onClick={() => setShowCcBcc(true)}
        >
          Cc/Bcc
          <ChevronDown className="h-3 w-3" />
        </button>
      )}
      {showCcBcc && (
        <>
          <RecipientField kind="cc" value={cc} onChange={setCc} onMove={moveRecipient} placeholder="Cc" />
          <RecipientField kind="bcc" value={bcc} onChange={setBcc} onMove={moveRecipient} placeholder="Bcc" />
        </>
      )}

      {!compact && (
        <Input
          value={subject}
          onChange={(e) => setSubject(e.target.value)}
          placeholder="Subject"
        />
      )}
      {compact && (
        <div className="grid grid-cols-[auto_1fr] items-center gap-2">
          <span className="text-xs text-muted-foreground">Subject</span>
          <Input
            value={subject}
            onChange={(e) => setSubject(e.target.value)}
            placeholder="Subject"
          />
        </div>
      )}

      {!hideIdentityPicker && identities && identities.length > 1 && (
        <div className="grid grid-cols-[auto_1fr] items-center gap-2">
          <span className="text-xs text-muted-foreground">From</span>
          <Select value={effectiveIdentityId} onValueChange={(v) => setIdentityId(v ?? "")}>
            <SelectTrigger className="h-8">
              <SelectValue placeholder="From address">
                {(v: string) => {
                  const found = identities.find((i) => i.id === v);
                  return found ? formatIdentityLabel(found) : "From address";
                }}
              </SelectValue>
            </SelectTrigger>
            <SelectContent>
              {identities.map((identity) => (
                <SelectItem key={identity.id} value={identity.id}>
                  {formatIdentityLabel(identity)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
      )}

      <ComposeResizeControlsBar controls={resize} />
      <MailEditorLazy
        key={initialHtml}
        initialHtml={initialHtml}
        initialInlineImages={initialInlineImages}
        autoFocus={compact}
        compact={compact}
        heightPx={resize.isMaximized ? undefined : resize.heightPx}
        fillHeight={resize.isMaximized}
        onDirtyChange={setBodyDirty}
        onReady={(handle) => {
          editorHandle.current = handle;
        }}
      />

      {attachments.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {attachments.map((file, i) => (
            <Badge key={`${file.name}-${i}`} variant="outline" className="max-w-56 min-w-0 gap-1">
              <Paperclip className="h-3 w-3 shrink-0" />
              <Truncate text={file.name} tail={8} />
              <button
                type="button"
                onClick={() =>
                  setAttachments((prev) => prev.filter((_, idx) => idx !== i))
                }
              >
                <X className="h-3 w-3" />
              </button>
            </Badge>
          ))}
        </div>
      )}

      {submitError && (
        <p role="alert" className="text-sm text-destructive">
          {submitError}
        </p>
      )}

      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1">
          <input
            ref={fileInputRef}
            type="file"
            multiple
            className="hidden"
            onChange={(e) => {
              const files = Array.from(e.target.files ?? []);
              setAttachments((prev) => [...prev, ...files]);
              e.target.value = "";
            }}
          />
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="h-8 w-8"
            onClick={() => fileInputRef.current?.click()}
            title="Attach files"
          >
            <Paperclip className="h-4 w-4" />
          </Button>
        </div>
        <div className="flex items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={isSubmitting}
            onClick={() => submit("draft")}
          >
            <Save className="mr-1 h-3.5 w-3.5" />
            Save draft
          </Button>
          <Button
            type="button"
            size="sm"
            disabled={isSubmitting}
            onClick={() => submit("send")}
          >
            {isSubmitting ? (
              <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
            ) : (
              <Send className="mr-1 h-3.5 w-3.5" />
            )}
            Send
          </Button>
        </div>
      </div>
    </div>
  );

  return (
    <div
      data-slot="compose-form"
      className={cn("relative flex flex-col", resize.isMaximized && "h-full min-h-0 flex-1")}
    >
      {form}
      {phase === "sending" && (
        <div
          data-testid="compose-sending"
          role="status"
          className="absolute inset-0 flex items-center justify-center gap-2 text-sm text-muted-foreground"
        >
          <Loader2 className="h-4 w-4 animate-spin" />
          Sending...
        </div>
      )}
    </div>
  );
}

interface ComposeCloseButtonProps {
  isDirty: boolean;
  onDiscard: () => void;
  saveDraft: (() => void) | null;
  isSaving?: boolean;
  className?: string;
}

/**
 * A close control that asks first when there is unsaved work -- shared by
 * the reply box (which had no close control at all) and the draft
 * editor's existing Back arrow, so both surfaces gain the same prompt
 * with one implementation. The compose dialog's own close button already
 * routes through Base UI's onOpenChange instead (see compose-dialog.tsx),
 * since that also has to cover Escape and an outside click.
 */
export function ComposeCloseButton({
  isDirty,
  onDiscard,
  saveDraft,
  isSaving = false,
  className,
}: ComposeCloseButtonProps) {
  const [confirming, setConfirming] = useState(false);
  return (
    <>
      <Button
        variant="ghost"
        size="icon-sm"
        className={className}
        title="Close"
        onClick={() => (isDirty ? setConfirming(true) : onDiscard())}
      >
        <X className="h-3.5 w-3.5" />
      </Button>
      <DiscardChangesDialog
        open={confirming}
        onOpenChange={setConfirming}
        onDiscard={() => {
          setConfirming(false);
          onDiscard();
        }}
        onSaveDraft={() => {
          setConfirming(false);
          saveDraft?.();
        }}
        isSaving={isSaving}
      />
    </>
  );
}
