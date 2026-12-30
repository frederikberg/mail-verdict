"use client";

import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { Loader2, Minus, Paperclip, Send, Save, X, ChevronDown } from "lucide-react";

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
import {
  RecipientField,
  recipientNames,
  type RecipientKind,
} from "@/components/contacts/recipient-field";
import { MailEditorLazy } from "@/components/mail/editor/mail-editor-lazy";
import { buildQuotedMessageHtml } from "@/components/mail/editor/quoted-message-node";
import { rewriteInlineImageSrcs } from "@/components/mail/editor/inline-image";
import type { MailEditorHandle } from "@/components/mail/editor/mail-editor";
import {
  ComposeResizeControlsBar,
  useComposeResize,
} from "@/components/mail/editor/resizable-panel";
import { DiscardChangesDialog } from "@/components/mail/discard-changes-dialog";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { useCreateOutbox } from "@/hooks/use-outbox";
import { useIdentities } from "@/hooks/use-identities";
import { useAcknowledgeOutbox } from "@/hooks/use-notifications";
import { useToast } from "@/hooks/use-toast";
import type { TakenUp } from "@/hooks/use-unsent-mail";
import { ApiError } from "@/lib/api";
import { mailServerProblem, requestProblem } from "@/lib/failure-words";
import { newIdempotencyKey } from "@/lib/idempotency-key";
import { outcomeOf, type Attempted } from "@/lib/repeated-send";
import {
  holdUnsent,
  isWorthKeeping,
  keepFiles,
  keepUnsent,
  removeUnsent,
  restoreUnsent,
  unsentTitle,
  type TypedRecipients,
  type UnsentMail,
  type UnsentOrigin,
} from "@/lib/unsent-mail";
import { cn } from "@/lib/utils";
import type { Identity, OutboxCreateRequest, OutboxCreateResult } from "@/types/api";

/** A list of addresses is as wide as they are, not as the field above it. */
export const ADDRESS_LIST = "w-auto min-w-(--anchor-width) max-w-[calc(100vw-2rem)]";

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

/** What a host surface (the dialog, the reply box, the draft editor) does with
 * the mail when it closes: it leaves a composer by one of these three. */
export interface ComposeFormControls {
  saveDraft: () => void;
  /** Keeps what was written among the unsent mails; the host closes after it. */
  putAside: () => void;
  /** Deletes it on purpose, with Undo; the host closes after it. */
  discard: () => void;
}

/** A field with its name in front, so that a filled one says what it is. */
function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="grid grid-cols-[3rem_1fr] items-center gap-2">
      <span className="text-xs text-muted-foreground">{label}</span>
      {children}
    </div>
  );
}

interface ComposeFormProps {
  accountId: string;
  /** What this mail is begun from, and which one: it is offered again there. */
  origin: UnsentOrigin;
  about?: string;
  /** An unsent mail taken up again. It wins over every default. */
  unsent?: TakenUp;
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
  /** Pasted images `defaultBodyHtml` references by content id -- see
   * MailEditor's own prop of the same name. */
  initialInlineImages?: ReadonlyArray<{ contentId: string; file: File }>;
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
  origin,
  about,
  unsent,
  defaultIdentityId,
  hideIdentityPicker = false,
  compact = false,
  onDone,
  onDirtyChange,
  onControlsReady,
  onMaximizedChange,
  ...defaults
}: ComposeFormProps) {
  // Where this composer starts: the mail taken up again, or what its host
  // prefilled. Fixed for its lifetime -- a host that wants another mail
  // mounts another composer.
  const [begun] = useState(() => {
    const kept = unsent?.mail;
    return {
      id: kept?.id ?? newIdempotencyKey(),
      origin: kept?.origin ?? origin,
      about: kept?.about ?? about,
      to: kept?.to ?? defaults.defaultTo ?? [],
      cc: kept?.cc ?? defaults.defaultCc ?? [],
      bcc: kept?.bcc ?? defaults.defaultBcc ?? [],
      typed: kept?.typed ?? {},
      subject: kept?.subject ?? defaults.defaultSubject ?? "",
      html: kept?.bodyHtml ?? defaults.defaultBodyHtml ??
        (defaults.quote ? `<p></p>${buildQuotedMessageHtml(defaults.quote)}` : ""),
      preview: kept?.preview ?? "",
      quotedText: kept ? kept.quotedText : (defaults.quotedText ?? ""),
      inReplyTo: kept ? kept.inReplyTo : defaults.inReplyTo,
      references: kept ? kept.references : defaults.references,
      replacesMessageId: kept ? kept.replacesMessageId : defaults.replacesMessageId,
      attachments: unsent?.files.attachments ?? defaults.initialAttachments ?? [],
      inlineImages: unsent?.files.inlineImages ?? defaults.initialInlineImages,
      sendKey: kept?.sendKey ?? newIdempotencyKey(),
    };
  });
  const resize = useComposeResize();
  useEffect(() => {
    onMaximizedChange?.(resize.isMaximized);
    // onMaximizedChange is expected stable, the same reasoning
    // onDirtyChange's own effect below gives -- only isMaximized itself
    // should re-trigger this.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [resize.isMaximized]);

  const [to, setTo] = useState<string[]>(begun.to);
  const [cc, setCc] = useState<string[]>(begun.cc);
  const [bcc, setBcc] = useState<string[]>(begun.bcc);
  const [showCcBcc, setShowCcBcc] = useState(
    () => begun.cc.length + begun.bcc.length > 0 || !!begun.typed.cc || !!begun.typed.bcc,
  );
  // Text in a recipient field that is no recipient yet.
  const [typed, setTyped] = useState<TypedRecipients>(begun.typed);

  /** One address out of one recipient list and into another -- a chip
   * dragged between fields or moved from its menu. */
  const moveRecipient = (email: string, from: RecipientKind, to: RecipientKind) => {
    const setters = { to: setTo, cc: setCc, bcc: setBcc };
    setters[from]((list) => list.filter((e) => e !== email));
    setters[to]((list) => (list.includes(email) ? list : [...list, email]));
    if (to !== "to") setShowCcBcc(true);
  };
  const [subject, setSubject] = useState(begun.subject);
  const [attachments, setAttachments] = useState<File[]>(begun.attachments);
  const [identityId, setIdentityId] = useState("");
  const [bodyDirty, setBodyDirty] = useState(false);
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
  const idempotencyKeys = useRef({ send: begun.sendKey, draft: newIdempotencyKey() });
  // The message on the server that this mail is another attempt at.
  const [attempted, setAttempted] = useState<Attempted>(() => ({
    outboxId: unsent?.mail.outboxId, mayHaveArrived: unsent?.mail.mayHaveArrived,
    earlierSent: unsent?.mail.earlierSent,
  }));
  // Asked once before a mail that may have arrived already goes out again.
  const [asksAgain, setAsksAgain] = useState(false);
  // The browser had no room for the text.
  const [isNotKept, setIsNotKept] = useState(false);

  const { data: identities } = useIdentities(accountId);
  const createOutbox = useCreateOutbox();
  const acknowledgeOutbox = useAcknowledgeOutbox();
  const { push: pushToast } = useToast();

  // Never `undefined`, per the trap that costs the most hours in this
  // codebase: a Select whose value starts `undefined` decides on that
  // first render that it is uncontrolled, and never picks up a real
  // value set later once the identities query resolves.
  const effectiveIdentityId =
    identityId || defaultIdentityId || unsent?.mail.identityId || identities?.find((i) => i.is_default)?.id || "";

  const editorHandle = useRef<MailEditorHandle | null>(null);

  const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);
  const names = (list: readonly File[]) => list.map((f) => f.name);
  /** Whether anything was changed since this composer opened. */
  const isDirty =
    !completed &&
    (bodyDirty ||
      !same(to, begun.to) || !same(cc, begun.cc) || !same(bcc, begun.bcc) ||
      (["to", "cc", "bcc"] as const).some((kind) => (typed[kind] ?? "").trim() !== (begun.typed[kind] ?? "").trim()) ||
      subject !== begun.subject || !same(names(attachments), names(begun.attachments)));

  // Files this mail had when it was left and that did not come back with it;
  // one attached again under its name is there.
  const stillLost = (unsent?.lost ?? []).filter((name) => !names(attachments).includes(name));

  /** The mail as it stands, for the unsent ones. */
  const asUnsent = (): { mail: UnsentMail; files: { attachments: File[]; inlineImages: { contentId: string; file: File }[] } } => {
    const editor = editorHandle.current;
    const inlineImages = (editor ? editor.getInlineImages() : (begun.inlineImages ?? [])).map(
      ({ contentId, file }) => ({ contentId, file }),
    );
    return {
      mail: {
        id: begun.id, origin: begun.origin, about: begun.about, accountId,
        identityId: effectiveIdentityId || undefined,
        to, cc, bcc, typed, names: recipientNames(to), subject,
        bodyHtml: editor ? rewriteInlineImageSrcs(editor.getHTML()) : begun.html,
        quotedText: begun.quotedText,
        preview: editor
          ? editor.getMarkdown().replace(/&nbsp;|\s+/g, " ").trim().slice(0, 120)
          : begun.preview,
        inReplyTo: begun.inReplyTo, references: begun.references,
        replacesMessageId: begun.replacesMessageId,
        fileNames: [...names(attachments), ...inlineImages.map((i) => i.file.name), ...stillLost],
        sendKey: idempotencyKeys.current.send, ...attempted, savedAt: Date.now(),
      },
      files: { attachments, inlineImages },
    };
  };

  // Set once the mail is no longer this composer's to write down.
  const leftRef = useRef(false);
  const releaseRef = useRef<() => void>(() => {});
  /** Which content and files were last written down, null before the first time. */
  const keptRef = useRef<{ mail: string; files: string } | null>(null);

  /** Writes the mail down if it changed since the last time. */
  const keep = (always = false) => {
    if (leftRef.current || completed) return;
    if (!isDirty && !always) {
      if (keptRef.current === null) return;
      if (!unsent) {
        // Everything typed was taken back: there is no mail.
        keptRef.current = null;
        removeUnsent(begun.id);
        return;
      }
    }
    const { mail, files } = asUnsent();
    if (!isWorthKeeping(mail)) {
      if (keptRef.current !== null || unsent) removeUnsent(begun.id);
      keptRef.current = null;
      return;
    }
    const content = JSON.stringify({ ...mail, savedAt: 0 });
    const held = JSON.stringify(
      [...files.attachments, ...files.inlineImages.map((i) => i.file)].map((f) => [f.name, f.size, f.lastModified]),
    );
    const before = keptRef.current;
    if (before?.files !== held && (before !== null || unsent || held !== "[]")) keepFiles(begun.id, files);
    if (before?.mail !== content) setIsNotKept(!keepUnsent(mail));
    keptRef.current = { mail: content, files: held };
  };

  /** Leaves the mail among the unsent ones, or with the server while its
   * answer is awaited. */
  const putAside = () => {
    if (leftRef.current) return;
    if (!submittingRef.current) keep();
    leftRef.current = true;
    if (!submittingRef.current) releaseRef.current();
  };

  const discard = () => {
    const { mail, files } = asUnsent();
    leftRef.current = true;
    removeUnsent(begun.id);
    releaseRef.current();
    if (!isWorthKeeping(mail) || (!isDirty && !unsent)) return;
    pushToast(`Deleted: ${unsentTitle(mail)}`, "info", 10_000, {
      label: "Undo",
      onClick: () => {
        restoreUnsent(mail);
        keepFiles(mail.id, files);
      },
    });
  };

  const latest = useRef({ keep, putAside, discard });
  latest.current = { keep, putAside, discard };

  // Once a second rather than on every key: the editor says only that it was
  // changed, not when. What is typed in the last moment is written down when
  // the page is hidden or closed and when this composer goes. In a layout
  // effect, since the editor inside is still there when those are undone.
  useLayoutEffect(() => {
    releaseRef.current = holdUnsent(begun.id);
    leftRef.current = false;
    const now = () => latest.current.keep();
    const timer = setInterval(now, 1000);
    window.addEventListener("pagehide", now);
    document.addEventListener("visibilitychange", now);
    return () => {
      clearInterval(timer);
      window.removeEventListener("pagehide", now);
      document.removeEventListener("visibilitychange", now);
      latest.current.putAside();
    };
  }, [begun.id]);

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
        body_text: `${markdown}${begun.quotedText}`,
        body_html: html,
        in_reply_to: begun.inReplyTo,
        references: begun.references,
        identity_id: effectiveIdentityId || undefined,
        replaces_message_id: begun.replacesMessageId,
        inline_attachment_content_ids: [
          ...attachments.map(() => null),
          ...inlineImages.map((image) => image.contentId),
        ],
        idempotency_key: idempotencyKeys.current[kind],
      },
      files: [...attachments, ...inlineImages.map((image) => image.file)],
    };
  };

  const submit = (kind: "send" | "draft", isSure = false) => {
    // Checked and set before anything else so a second call reaching this
    // function while the first is still in flight -- whichever kind either
    // one is -- returns immediately rather than mutating a second time.
    if (submittingRef.current) return;
    const { data, files } = buildRequest(kind);
    const unread = Object.values(typed).find((text) => text?.trim());
    if (kind === "send" && unread) {
      pushToast(`“${unread.trim()}” is no email address yet. Complete it or remove it.`, "warning");
      return;
    }
    if (kind === "send" && data.to.length === 0) {
      pushToast("Add at least one recipient", "warning");
      return;
    }
    if (kind === "send" && (attempted.mayHaveArrived || attempted.earlierSent) && !isSure) {
      setAsksAgain(true);
      return;
    }
    // Written down before it leaves: until the server has answered, this is
    // the copy that survives whatever happens to the page.
    keep(true);
    const written = asUnsent().mail;
    submittingRef.current = true;
    setIsSubmitting(true);
    setSubmitError(null);
    if (kind === "send") setPhase("sending");
    const send = (request: OutboxCreateRequest): Promise<OutboxCreateResult> =>
      createOutbox.mutateAsync({ data: request, attachments: files }).catch((err: unknown) => {
        // The draft this one replaces was replaced or deleted elsewhere
        // meanwhile: it goes out as a mail of its own.
        const isGone = err instanceof ApiError && err.status === 404 && request.replaces_message_id;
        if (!isGone) throw err;
        return send({ ...request, replaces_message_id: undefined });
      });
    const problemWith = (reason: string) =>
      `${kind === "send" ? "Not sent" : "Not saved"}: ${reason.replace(/\.$/, "")}. Your text is kept.`;
    const fail = (problem: string) => {
      submittingRef.current = false;
      if (leftRef.current) {
        releaseRef.current();
        pushToast(problem, "error", 0);
        return;
      }
      setIsSubmitting(false);
      setPhase("editing");
      setSubmitError(problem);
    };
    // The promise, not the mutation's callbacks: those are dropped when the
    // composer is gone by the time the answer comes.
    send(data).then(
      (result) => {
        const outcome = outcomeOf(result, kind);
        if (!outcome.isAccepted) {
          // The answer to an earlier attempt that never came here: this text
          // is not what the server has, or nobody got it. The next press is a
          // request of its own.
          const earlier = { ...attempted, ...outcome.attempted };
          idempotencyKeys.current[kind] = newIdempotencyKey();
          setAttempted(earlier);
          keepUnsent({ ...written, ...earlier, sendKey: idempotencyKeys.current.send });
          const { failure } = outcome;
          fail(
            outcome.says ??
              problemWith(
                mailServerProblem(failure?.errorClass ?? null, failure?.error ?? null) ??
                  "the mail server gave no reason",
              ),
          );
          return;
        }
        setCompleted(true);
        removeUnsent(begun.id);
        releaseRef.current();
        if (attempted.outboxId) acknowledgeOutbox(attempted.outboxId);
        // A staged send (undo window above zero) is reported through
        // the undo banner instead of a toast -- the two would say the
        // same thing twice, and the banner is also where cancelling it
        // lives.
        if (!("send_after" in result)) {
          pushToast(kind === "send" ? "Message queued for sending" : "Draft saved", "success");
        }
        if (!leftRef.current) onDone();
      },
      (err: Error) => fail(problemWith(requestProblem(err))),
    );
  };

  const submitRef = useRef(submit);
  submitRef.current = submit;

  useEffect(() => {
    onControlsReady?.({
      saveDraft: () => submitRef.current("draft"),
      putAside: () => latest.current.putAside(),
      discard: () => latest.current.discard(),
    });
    // Called once: what it hands out always reaches the latest render's
    // functions, so a host never acts on an older state of the form.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /** Sends from the keyboard. Leaving the field first turns an address that
   * was just typed into a recipient. */
  const sendByKey = () => {
    (document.activeElement as HTMLElement | null)?.blur();
    setTimeout(() => submitRef.current("send"));
  };

  const recipients = (kind: RecipientKind, value: string[], onChange: (emails: string[]) => void) => (
    <Row label={{ to: "To", cc: "Cc", bcc: "Bcc" }[kind]}>
      <RecipientField
        kind={kind}
        value={value}
        onChange={onChange}
        onMove={moveRecipient}
        placeholder={kind === "to" ? "Name or address" : undefined}
        initialText={begun.typed[kind]}
        onTextChange={(text) => setTyped((now) => ({ ...now, [kind]: text }))}
      />
    </Row>
  );

  const form = (
    <div
      inert={phase === "sending"}
      className={cn(
        "flex flex-col gap-2",
        resize.isMaximized && "h-full min-h-0 flex-1",
        phase === "sending" && "invisible",
      )}
    >
      {stillLost.length > 0 && (
        <p role="alert" className="text-sm text-destructive">
          Not restored: {stillLost.join(", ")}. Attach {stillLost.length === 1 ? "it" : "them"} again
          before sending.
        </p>
      )}
      {attempted.mayHaveArrived && (
        <p role="note" className="text-sm text-muted-foreground">
          This message may have been sent already. Check with the recipient before sending it again.
        </p>
      )}
      {attempted.earlierSent && (
        <p role="note" className="text-sm text-muted-foreground">
          An earlier version of this message went out without your latest changes. Sending this one
          sends a second message.
        </p>
      )}
      {recipients("to", to, setTo)}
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
      {showCcBcc && recipients("cc", cc, setCc)}
      {showCcBcc && recipients("bcc", bcc, setBcc)}
      <Row label="Subject">
        <Input
          value={subject}
          onChange={(e) => setSubject(e.target.value)}
          placeholder="Subject"
          aria-label="Subject"
        />
      </Row>

      {!hideIdentityPicker && identities && identities.length > 1 && (
        <Row label="From">
          <Select value={effectiveIdentityId} onValueChange={(v) => setIdentityId(v ?? "")}>
            <SelectTrigger className="h-8">
              <SelectValue placeholder="From address">
                {(v: string) => {
                  const found = identities.find((i) => i.id === v);
                  return found ? formatIdentityLabel(found) : "From address";
                }}
              </SelectValue>
            </SelectTrigger>
            <SelectContent className={ADDRESS_LIST}>
              {identities.map((identity) => (
                <SelectItem key={identity.id} value={identity.id}>
                  {formatIdentityLabel(identity)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </Row>
      )}

      <ComposeResizeControlsBar controls={resize} />
      <MailEditorLazy
        initialHtml={begun.html}
        initialInlineImages={begun.inlineImages}
        // An empty new mail starts at its first empty field, which the host
        // focuses; every other one where the writing goes on.
        autoFocus={compact || !!unsent || begun.origin === "draft"}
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

      {isNotKept && (
        <p role="alert" className="text-sm text-destructive">
          This browser has no room left to keep your text. Save it as a draft before you close it.
        </p>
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
            title="Send (Ctrl+Enter)"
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
      className={cn("relative flex min-w-0 flex-col", resize.isMaximized && "h-full min-h-0 flex-1")}
      // Before the editor, which would make a line break of it.
      onKeyDownCapture={(e) => {
        if (e.key !== "Enter" || !(e.ctrlKey || e.metaKey) || e.shiftKey || e.altKey) return;
        e.preventDefault();
        e.stopPropagation();
        sendByKey();
      }}
    >
      {form}
      <ConfirmDialog
        open={asksAgain}
        onOpenChange={setAsksAgain}
        title={attempted.earlierSent ? "Send a second message?" : "Send it again?"}
        description={
          attempted.earlierSent
            ? "An earlier version of this message went out already. This one is sent as a second message."
            : "It is not certain that this message did not arrive. If it did, the recipient gets it twice."
        }
        confirmLabel={attempted.earlierSent ? "Send second message" : "Send again"}
        confirmVariant="default"
        onConfirm={() => {
          setAsksAgain(false);
          submit("send", true);
        }}
      />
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

interface ComposeCloseButtonsProps {
  isDirty: boolean;
  controls: { readonly current: ComposeFormControls | null };
  /** Closes the surface, after the mail was put aside or deleted. */
  onClose: () => void;
}

/**
 * How a composer inside the reading pane is left: put aside without a question,
 * or closed, which asks when something was written. The compose dialog has the
 * same two; its close button is the dialog's own, since Escape and a click
 * beside it are the same request there.
 */
export function ComposeCloseButtons({ isDirty, controls, onClose }: ComposeCloseButtonsProps) {
  const [confirming, setConfirming] = useState(false);
  const putAside = () => {
    controls.current?.putAside();
    onClose();
  };
  return (
    <>
      <PutAsideButton onClick={putAside} />
      <Button
        variant="ghost"
        size="icon-sm"
        title="Close"
        aria-label="Close"
        onClick={() => (isDirty ? setConfirming(true) : putAside())}
      >
        <X className="h-3.5 w-3.5" />
      </Button>
      <DiscardChangesDialog
        open={confirming}
        onOpenChange={setConfirming}
        controls={controls}
        onClose={onClose}
      />
    </>
  );
}

/** Closes a composer to look something up; the mail waits in the list. */
export function PutAsideButton({ onClick, className }: { onClick: () => void; className?: string }) {
  return (
    <Button
      variant="ghost"
      size="icon-sm"
      className={className}
      title="Keep for later: the mail waits above your list"
      aria-label="Keep for later"
      onClick={onClick}
    >
      <Minus className="h-3.5 w-3.5" />
    </Button>
  );
}
