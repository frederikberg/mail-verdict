"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { useAtomValue, useSetAtom } from "jotai";
import { Forward, Loader2, PencilLine, Reply, ReplyAll } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  ComposeCloseButton,
  ComposeForm,
  type ComposeFormControls,
} from "@/components/mail/compose-form";
import { DiscardChangesDialog } from "@/components/mail/discard-changes-dialog";
import { composeRecoveryKey, readComposeRecovery } from "@/lib/compose-recovery";
import { buildForward, buildReply } from "@/lib/reply";
import { matchIdentity } from "@/lib/identities";
import { useIdentities } from "@/hooks/use-identities";
import { useToast } from "@/hooks/use-toast";
import { api } from "@/lib/api";
import { fetchAttachmentFiles } from "@/lib/attachment-files";
import {
  activeReplyDirtyForThreadIdAtom,
  blockedMailSelectionAtom,
  requestReplyModeAtom,
  selectedMailIdAtom,
} from "@/lib/atoms";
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
  // Set by requestSelectMailAtom (lib/atoms.ts) when this box's own dirty
  // flag blocked a navigation elsewhere -- the dialog below resolves it,
  // and `undefined` (not `null`) is "nothing pending", since the blocked
  // navigation can itself target `null` (closing the reading pane).
  const blockedMailSelection = useAtomValue(blockedMailSelectionAtom);
  const setBlockedMailSelection = useSetAtom(blockedMailSelectionAtom);
  const setSelectedMailId = useSetAtom(selectedMailIdAtom);

  // Read by useMailAction and useBulkAction: while this is dirty, a
  // "leaves folder" action taken on any message in this same thread from
  // somewhere else (a row's own hover control, a keyboard shortcut, a
  // bulk selection covering it) must not clear the open selection --
  // that would leave the reading pane pointed at nothing once whatever
  // unmounted this box goes away again. Keyed by thread rather than by
  // source.id: trashing another message of the same thread must not
  // discard a reply against the open one either.
  //
  // Deliberately no cleanup clearing this on unmount: checking a second
  // row replaces the reading pane with the bulk panel, unmounting this
  // box well before any bulk action runs, and a cleanup here would clear
  // the flag before useBulkAction ever got to read it. isDirty flipping
  // back to false -- reset()'s own doing, on save/discard/send -- is what
  // actually resolves this, via the effect re-running with isDirty=false;
  // a freshly mounted box's own first run (isDirty starting false) is
  // what clears a stale value once the reading pane comes back.
  //
  // The same "isDirty going false" moment also clears blockedMailSelection.
  // A box that unmounts while dirty (navigating to Calendar, Contacts,
  // Settings) leaves activeReplyDirtyForThreadId stale with no box mounted
  // to resolve a block against it -- so a later requestSelectMail call from
  // elsewhere (a folder switch, the account picker) sets
  // blockedMailSelection with nothing to clear it back to undefined. reset()
  // already clears it explicitly on an actual discard/save/send; this covers
  // the box that never got the chance to, the next time any box mounts (or
  // finishes) not dirty.
  useEffect(() => {
    setActiveReplyDirtyForThreadId(isDirty ? source.thread_id : null);
    if (!isDirty) {
      setBlockedMailSelection(undefined);
    }
  }, [isDirty, source.thread_id, setActiveReplyDirtyForThreadId, setBlockedMailSelection]);

  const { data: identities } = useIdentities(source.account_id);
  // A reply and a forward alike go out as whichever of the account's
  // identities the original was addressed to -- To before Cc, since that
  // is the order the header itself carries the message's recipients in.
  const defaultIdentityId = matchIdentity(
    [...(source.to_addrs ?? []), ...(source.cc_addrs ?? [])],
    identities,
  );

  // Text of a reply that was left without sending: a reload, a closed tab.
  // Said here, or it would only turn up by pressing Reply again.
  const kept = useMemo(
    () => mode === null && !!source.message_id &&
      readComposeRecovery(composeRecoveryKey(undefined, source.message_id)) !== null,
    [mode, source.message_id],
  );
  const [continues, setContinues] = useState(false);

  const start = (next: "reply" | "reply-all" | "forward") => {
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
        pushToast(err instanceof Error ? err.message : "Could not prepare the reply", "error");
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
  const requestReplyMode = useAtomValue(requestReplyModeAtom);
  const setRequestReplyMode = useSetAtom(requestReplyModeAtom);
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

  const reset = () => {
    setMode(null);
    setContinues(false);
    setForwardAttachments(null);
    setQuoteHtml(null);
    setIsDirty(false);
    setMaximized(false);
    // A submit already clears its own recovery buffer -- this is what
    // makes an explicit discard clear the one case it does not cover.
    controlsRef.current?.clearRecovery();
    // A discard or a successful save/send resolves whatever navigation
    // this box's own dirty flag was holding up -- advancing to it here,
    // not leaving the application stuck on a selection nothing moves.
    if (blockedMailSelection !== undefined) {
      setSelectedMailId(blockedMailSelection);
      setBlockedMailSelection(undefined);
    }
  };

  if (!mode) {
    return (
      <div className="flex flex-wrap gap-2 border-t p-3">
        {kept && (
          <Button
            size="sm"
            onClick={() => {
              setContinues(true);
              start("reply");
            }}
          >
            <PencilLine className="mr-1 h-3.5 w-3.5" />
            Continue your unsent reply
          </Button>
        )}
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
    );
  }

  if (loading || forwardAttachments === null || quoteHtml === null) {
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
        <ComposeCloseButton
          isDirty={isDirty}
          onDiscard={reset}
          saveDraft={() => controlsRef.current?.saveDraft()}
        />
      </div>
      <ComposeForm
        accountId={source.account_id}
        defaultTo={to}
        defaultCc={cc}
        defaultSubject={subject}
        defaultIdentityId={defaultIdentityId}
        quote={{ html: quoteHtml, attribution }}
        quotedText={quotedText}
        inReplyTo={inReplyTo}
        references={references}
        initialAttachments={forwardAttachments}
        continues={continues}
        compact
        onDone={reset}
        onDirtyChange={setIsDirty}
        onMaximizedChange={setMaximized}
        onControlsReady={(controls) => {
          controlsRef.current = controls;
        }}
      />
      <DiscardChangesDialog
        open={isDirty && blockedMailSelection !== undefined}
        onOpenChange={(open) => {
          if (!open) setBlockedMailSelection(undefined);
        }}
        onDiscard={reset}
        onSaveDraft={() => controlsRef.current?.saveDraft()}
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
