"use client";

import { useEffect, useRef, useState } from "react";
import { useAtom, useSetAtom } from "jotai";
import { Forward, Loader2, Reply, ReplyAll } from "lucide-react";

import { Button } from "@/components/ui/button";
import { learnRecipientName } from "@/components/contacts/recipient-field";
import {
  ComposeCloseButtons,
  ComposeForm,
  type ComposeFormControls,
} from "@/components/mail/compose-form";
import { UnsentRows } from "@/components/mail/unsent-mails";
import { buildForward, buildReply } from "@/lib/reply";
import { matchIdentity } from "@/lib/identities";
import { useIdentities } from "@/hooks/use-identities";
import { useToast } from "@/hooks/use-toast";
import { useTakeUp, useWaitingMails, type TakenUp } from "@/hooks/use-unsent-mail";
import { api } from "@/lib/api";
import { fetchAttachmentFiles } from "@/lib/attachment-files";
import { activeReplyDirtyForThreadIdAtom, requestReplyModeAtom } from "@/lib/atoms";
import { requestProblem } from "@/lib/failure-words";
import { extractEmail, extractSenderName } from "@/lib/format";
import type { UnsentMail } from "@/lib/unsent-mail";
import { cn } from "@/lib/utils";
import type { MessageDetail } from "@/types/api";

interface ReplyBoxProps {
  /** The message being replied to — the reading pane's open message. */
  source: MessageDetail;
  ownEmail: string;
}

/** Collapsed reply/reply-all/forward buttons that expand into an inline compose form. */
export function ReplyBox({ source, ownEmail }: ReplyBoxProps) {
  const [mode, setMode] = useState<"reply" | "reply-all" | "forward" | null>(null);
  const [forwardAttachments, setForwardAttachments] = useState<File[] | null>(null);
  const [quoteHtml, setQuoteHtml] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [isDirty, setIsDirty] = useState(false);
  const [maximized, setMaximized] = useState(false);
  const controlsRef = useRef<ComposeFormControls | null>(null);
  const { push: pushToast } = useToast();
  const setActiveReplyDirtyForThreadId = useSetAtom(activeReplyDirtyForThreadIdAtom);

  // While something is being written here, an action that takes the open
  // conversation out of its folder from somewhere else (a row's hover control,
  // a shortcut) leaves it open: the text would be kept, but the person is in
  // the middle of it. Keyed by thread, since another message of the same
  // conversation leaving would close it too.
  useEffect(() => {
    setActiveReplyDirtyForThreadId(isDirty ? source.thread_id : null);
    return () => setActiveReplyDirtyForThreadId(null);
  }, [isDirty, source.thread_id, setActiveReplyDirtyForThreadId]);

  const { data: identities } = useIdentities(source.account_id);
  // A reply and a forward alike go out as whichever of the account's
  // identities the original was addressed to -- To before Cc, since that
  // is the order the header itself carries the message's recipients in.
  const defaultIdentityId = matchIdentity(
    [...(source.to_addrs ?? []), ...(source.cc_addrs ?? [])],
    identities,
  );

  // Answers to this mail that were begun and not sent, the last one first.
  const about = source.message_id ?? source.id;
  const begun = useWaitingMails().filter(
    (mail) => mail.about === about && ["reply", "reply-all", "forward"].includes(mail.origin),
  );
  const [taken, setTaken] = useState<TakenUp | null>(null);
  const takeUp = useTakeUp();

  const goOn = (mail: UnsentMail) => {
    void takeUp(mail).then((opened) => {
      if (!opened) return;
      setTaken(opened);
      setMode(mail.origin as "reply" | "reply-all" | "forward");
    });
  };

  const start = (next: "reply" | "reply-all" | "forward") => {
    // Pressed again on a mail that was half answered: it goes on there.
    const kept = begun.find((mail) => mail.origin === next);
    if (kept) return goOn(kept);
    learnRecipientName(extractEmail(source.from_addr), extractSenderName(source.from_addr));
    setMode(next);
    const attachmentsNeeded = next === "forward" && source.attachments.length > 0;
    setLoading(true);
    Promise.all([
      attachmentsNeeded ? fetchAttachmentFiles(source.id, source.attachments) : Promise.resolve([]),
      api.mails.quote(source.id),
    ])
      .then(([files, quote]) => {
        setForwardAttachments(files);
        setQuoteHtml(quote.html);
      })
      .catch((err: unknown) => {
        pushToast(`Could not prepare the reply: ${requestProblem(err)}.`, "error");
        setMode(null);
      })
      .finally(() => setLoading(false));
  };

  // The `a`/`f` keyboard shortcuts (use-keyboard-shortcuts.ts) start a
  // reply-all or forward on whatever this box represents -- the only
  // instance mounted while a message is open. Tracked by nonce so a
  // stale request already consumed by a previous message's box (still in
  // the atom when this one mounts) is never replayed, and a mode already
  // open is left alone rather than restarted underneath the reader.
  const [requestReplyMode, setRequestReplyMode] = useAtom(requestReplyModeAtom);
  const consumedReplyModeNonceRef = useRef(0);
  useEffect(() => {
    if (!requestReplyMode || requestReplyMode.nonce === consumedReplyModeNonceRef.current) return;
    consumedReplyModeNonceRef.current = requestReplyMode.nonce;
    // Cleared once consumed: a box mounted later starts its ref at 0 and
    // would otherwise replay this request on every message opened after it.
    setRequestReplyMode(null);
    if (mode === null) start(requestReplyMode.mode);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requestReplyMode]);

  const close = () => {
    setMode(null);
    setTaken(null);
    setForwardAttachments(null);
    setQuoteHtml(null);
    setIsDirty(false);
    setMaximized(false);
  };

  if (!mode) {
    return (
      <div className="border-t">
        {begun.length > 0 && <UnsentRows mails={begun} onContinue={goOn} />}
        <div className="flex flex-wrap gap-2 p-3">
        <Button variant="outline" size="sm" onClick={() => start("reply")}>
          <Reply className="mr-1 h-3.5 w-3.5" />
          Reply
        </Button>
        <Button variant="outline" size="sm" onClick={() => start("reply-all")}>
          <ReplyAll className="mr-1 h-3.5 w-3.5" />
          Reply all
        </Button>
        <Button variant="outline" size="sm" onClick={() => start("forward")}>
          <Forward className="mr-1 h-3.5 w-3.5" />
          Forward
        </Button>
        </div>
      </div>
    );
  }

  if (!taken && (loading || forwardAttachments === null || quoteHtml === null)) {
    return (
      <div
        data-slot="compose-preparing"
        className="flex items-center gap-2 border-t p-3 text-sm text-muted-foreground"
      >
        <Loader2 className="h-3.5 w-3.5 animate-spin" />
        Preparing...
      </div>
    );
  }

  const common = (
    to: string[],
    cc: string[],
    subject: string,
    quotedText: string,
    attribution: string,
    inReplyTo: string | undefined,
    references: string[] | undefined,
  ) => (
    <div
      className={cn(
        "border-t p-3",
        maximized && "fixed inset-0 z-50 flex flex-col overflow-y-auto bg-background",
      )}
    >
      <div className="mb-1 flex justify-end">
        <ComposeCloseButtons isDirty={isDirty} controls={controlsRef} onClose={close} />
      </div>
      <ComposeForm
        accountId={source.account_id}
        origin={mode}
        about={about}
        unsent={taken ?? undefined}
        defaultTo={to}
        defaultCc={cc}
        defaultSubject={subject}
        defaultIdentityId={defaultIdentityId}
        quote={{ html: quoteHtml ?? "", attribution }}
        quotedText={quotedText}
        inReplyTo={inReplyTo}
        references={references}
        initialAttachments={forwardAttachments ?? undefined}
        compact
        onDone={close}
        onDirtyChange={setIsDirty}
        onMaximizedChange={setMaximized}
        onControlsReady={(controls) => {
          controlsRef.current = controls;
        }}
      />
    </div>
  );

  if (mode === "forward") {
    const draft = buildForward(source);
    return common([], [], draft.subject, draft.quotedText, draft.attribution, undefined, undefined);
  }

  const ownAddresses = [ownEmail, ...(identities ?? []).map((i) => i.address)];
  const draft = buildReply(source, ownAddresses, mode);
  return common(
    draft.to,
    draft.cc,
    draft.subject,
    draft.quotedText,
    draft.attribution,
    draft.inReplyTo,
    draft.references,
  );
}
