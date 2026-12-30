"use client";

import { useEffect, useRef, useState } from "react";
import { useSetAtom } from "jotai";
import { ArrowLeft, FileEdit, Loader2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { ComposeForm, PutAsideButton, type ComposeFormControls } from "@/components/mail/compose-form";
import { DiscardChangesDialog } from "@/components/mail/discard-changes-dialog";
import { useMessageQuote } from "@/hooks/use-mails";
import { fetchAttachmentFiles } from "@/lib/attachment-files";
import { inlineImageAttachments } from "@/lib/inline-images";
import { useIdentities } from "@/hooks/use-identities";
import { quotedTextOf, useTakeUp, useWaitingMails, type TakenUp } from "@/hooks/use-unsent-mail";
import { matchIdentity } from "@/lib/identities";
import { activeReplyDirtyForThreadIdAtom } from "@/lib/atoms";
import { formatMoment } from "@/lib/format";
import type { MessageDetail } from "@/types/api";

interface DraftEditorProps {
  mail: MessageDetail;
  onDone: () => void;
}

/** The files of the draft's inline images, once downloaded: undefined while
 * they load, an empty list for a draft without any. Held in state, never in
 * the query cache, which persists to storage and cannot hold a File. */
interface DraftInlineImages {
  images?: { contentId: string; file: File }[];
  error?: string;
}

function useDraftInlineImages(mail: MessageDetail, html: string | undefined): DraftInlineImages {
  const [state, setState] = useState<(DraftInlineImages & { key: string }) | null>(null);
  const key = html === undefined ? null : `${mail.id}:${html}`;
  useEffect(() => {
    if (key === null || html === undefined) return;
    let current = true;
    const wanted = inlineImageAttachments(html, mail.attachments);
    fetchAttachmentFiles(mail.id, wanted)
      .then((files) => {
        if (current) setState({ key, images: wanted.map((a, i) => ({ contentId: a.content_id!, file: files[i] })) });
      })
      .catch((err: unknown) => {
        if (current) setState({ key, error: err instanceof Error ? err.message : "An image could not be downloaded." });
      });
    return () => {
      current = false;
    };
    // `mail.attachments` belongs to `mail.id`, which `key` names.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  return state !== null && state.key === key ? state : {};
}

/**
 * Reopens a saved draft for editing, in place of the normal thread view.
 *
 * Save or Send both insert a new outbox row naming this draft's own
 * messages.id as replaces_message_id, so PostIMAP appends the replacement
 * and only then removes this one -- one edit, not an expunge plus a
 * separate create. The superseded message can still be visible in Drafts
 * for the width of that gap; rendering from this component's own state
 * (not by re-reading the mailbox) is what makes that invisible here.
 *
 * The draft's body is reopened through GET /api/messages/:id/quote rather
 * than mail.body_html directly -- that field is display-shaped (cid:
 * images rewritten to local attachment URLs), which means nothing to a
 * message being edited and resent. The quote endpoint's own outbound
 * sanitiser pass is exactly the "make this safe to send again" step a
 * reopened draft needs too, and it is idempotent over content that
 * already went through it once when this draft was first saved.
 *
 * ComposeForm's markdown export contributes nothing for an embedded quote
 * (see quoted-message-node.ts), so a fresh reply or forward supplies the
 * `> `-prefixed plain-text form separately, built from the message being
 * quoted. Reopening a draft has no such message to hand -- only this
 * draft's own already-combined body_text, which the quote wrapper's
 * attribution line marks the start of, since that is exactly the text
 * this same combination produced when the draft was first saved.
 */
export function DraftEditor({ mail, onDone }: DraftEditorProps) {
  const toAddrs = Array.isArray(mail.to_addrs) ? (mail.to_addrs as string[]) : [];
  const ccAddrs = Array.isArray(mail.cc_addrs) ? (mail.cc_addrs as string[]) : [];
  const bccAddrs = Array.isArray(mail.bcc_addrs) ? (mail.bcc_addrs as string[]) : [];

  // The draft's own inline images stay in its quote, and go back to the
  // editor as the files they were so a resend carries them again.
  const { data: quote, isLoading } = useMessageQuote(mail.id, { keepInlineImages: true });
  const inline = useDraftInlineImages(mail, quote?.html);
  const { data: identities } = useIdentities(mail.account_id);
  const defaultIdentityId = matchIdentity([mail.from_addr], identities);
  const quotedText = quote ? quotedTextOf(mail.body_text, quote.html) : "";

  const [isDirty, setIsDirty] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const controlsRef = useRef<ComposeFormControls | null>(null);

  const setActiveReplyDirtyForThreadId = useSetAtom(activeReplyDirtyForThreadIdAtom);

  useEffect(() => {
    setActiveReplyDirtyForThreadId(isDirty ? mail.thread_id : null);
    return () => setActiveReplyDirtyForThreadId(null);
  }, [isDirty, mail.thread_id, setActiveReplyDirtyForThreadId]);

  // Changes to this draft that were written here and never saved are newer
  // than what the server has: the editor opens with them, and says so.
  // Decided once, or a draft put aside would open itself again.
  const begun = useWaitingMails().find((m) => m.origin === "draft" && m.about === mail.id);
  const takeUp = useTakeUp();
  const [taken, setTaken] = useState<TakenUp | "none" | null>(begun ? null : "none");
  useEffect(() => {
    if (taken !== null || !begun) return;
    void takeUp(begun).then((opened) => setTaken(opened ?? "none"));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const unsent = taken === null || taken === "none" ? undefined : taken;

  const putAside = () => {
    controlsRef.current?.putAside();
    onDone();
  };

  return (
    <div className="flex h-full flex-col">
      <div className="flex items-center gap-2 border-b p-4">
        <Button variant="ghost" size="icon" className="h-8 w-8" onClick={() => (isDirty ? setConfirming(true) : putAside())} title="Back">
          <ArrowLeft className="h-4 w-4" />
        </Button>
        <FileEdit className="h-4 w-4 text-muted-foreground" />
        <h2 className="text-lg font-semibold leading-tight">Editing draft</h2>
        {unsent && (
          <span className="text-sm text-muted-foreground">
            with your changes from {formatMoment(new Date(unsent.mail.savedAt).toISOString())}, not saved yet
          </span>
        )}
        <PutAsideButton className="ml-auto" onClick={putAside} />
      </div>
      <div className="min-h-0 flex-1 overflow-auto p-4">
        {inline.error ? (
          <p role="alert" className="text-sm text-destructive">
            Could not open the draft: {inline.error}
          </p>
        ) : isLoading || !quote || !inline.images || taken === null ? (
          <div className="flex items-center gap-2 text-sm text-muted-foreground">
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
            Loading draft...
          </div>
        ) : (
          <ComposeForm
            accountId={mail.account_id}
            origin="draft"
            about={mail.id}
            unsent={unsent}
            defaultTo={toAddrs}
            defaultCc={ccAddrs}
            defaultBcc={bccAddrs}
            defaultSubject={mail.subject ?? ""}
            defaultIdentityId={defaultIdentityId}
            defaultBodyHtml={quote.html}
            initialInlineImages={inline.images}
            quotedText={quotedText}
            inReplyTo={mail.in_reply_to ?? undefined}
            references={mail.references ?? undefined}
            replacesMessageId={mail.id}
            onDone={onDone}
            onDirtyChange={setIsDirty}
            onControlsReady={(controls) => {
              controlsRef.current = controls;
            }}
          />
        )}
      </div>
      <DiscardChangesDialog
        open={confirming}
        onOpenChange={setConfirming}
        controls={controlsRef}
        onClose={onDone}
      />
    </div>
  );
}
