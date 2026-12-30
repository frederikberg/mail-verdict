/** The mails begun in this browser and not sent, for the lists that name them
 * and the composers that take them up again. */

import { useCallback, useSyncExternalStore } from "react";
import { useSetAtom } from "jotai";

import { learnRecipientName, recipientNames } from "@/components/contacts/recipient-field";
import { parseQuotedMessageAttrs } from "@/components/mail/editor/quoted-message-node";
import { useIdentities } from "@/hooks/use-identities";
import { useToast } from "@/hooks/use-toast";
import { ApiError, api } from "@/lib/api";
import { composeIntentAtom } from "@/lib/atoms";
import { requestProblem } from "@/lib/failure-words";
import { extractEmail } from "@/lib/format";
import { newIdempotencyKey } from "@/lib/idempotency-key";
import {
  filesOf,
  isOpenElsewhere,
  keepFiles,
  keepUnsent,
  lostFiles,
  removeUnsent,
  restoreUnsent,
  subscribeUnsent,
  unsentMails,
  unsentTitle,
  waitingMails,
  type UnsentFiles,
  type UnsentMail,
} from "@/lib/unsent-mail";
import type { Identity, PendingSendResponse, UnsentMessageResponse } from "@/types/api";

const NONE: readonly UnsentMail[] = [];

/** What a composer takes up again. */
export interface TakenUp {
  mail: UnsentMail;
  files: UnsentFiles;
  /** Files it should carry and nobody has any more. */
  lost: string[];
}

/** Every one that no composer has open. */
export function useWaitingMails(): readonly UnsentMail[] {
  return useSyncExternalStore(subscribeUnsent, waitingMails, () => NONE);
}

/** Reads a mail with its files, or says why it cannot be opened here. */
export function useTakeUp(): (mail: UnsentMail) => Promise<TakenUp | null> {
  const { push } = useToast();
  return useCallback(
    async (mail) => {
      if (await isOpenElsewhere(mail.id)) {
        push("This mail is open in another tab of this browser.", "info");
        return null;
      }
      for (const [email, name] of Object.entries(mail.names)) learnRecipientName(email, name);
      const files = await filesOf(mail);
      return { mail, files, lost: lostFiles(mail, files) };
    },
    [push],
  );
}

/** Opens one in the compose window, from any page. */
export function useContinueUnsent(): (mail: UnsentMail) => Promise<void> {
  const takeUp = useTakeUp();
  const setComposeIntent = useSetAtom(composeIntentAtom);
  return useCallback(
    async (mail) => {
      const taken = await takeUp(mail);
      if (taken) setComposeIntent({ unsent: taken });
    },
    [takeUp, setComposeIntent],
  );
}

/** Deletes one, with Undo in place of a question. */
export function useDeleteUnsent(): (mail: UnsentMail) => Promise<void> {
  const { push } = useToast();
  return useCallback(
    async (mail) => {
      if (await isOpenElsewhere(mail.id)) {
        push("This mail is open in another tab of this browser.", "info");
        return;
      }
      // Read before they go, so that Undo has them.
      const files = await filesOf(mail);
      removeUnsent(mail.id);
      push(`Deleted: ${unsentTitle(mail)}`, "info", 10_000, {
        label: "Undo",
        onClick: () => {
          restoreUnsent(mail);
          keepFiles(mail.id, files);
        },
      });
    },
    [push],
  );
}

function asHtml(text: string): string {
  const p = document.createElement("p");
  text.split("\n").forEach((line, i) => {
    if (i > 0) p.append(document.createElement("br"));
    p.append(line);
  });
  return p.outerHTML;
}

/** The plain form of the quote in `html`: the end of `text`, from the line
 * that names whom it quotes. */
export function quotedTextOf(text: string | null, html: string): string {
  const quote = parseQuotedMessageAttrs(html);
  if (!quote || !text) return "";
  const at = text.indexOf(`\n\n${quote.attribution}`);
  return at >= 0 ? text.slice(at) : "";
}

/** A message the server holds, as a mail of this browser's own. */
export function fromServer(
  row: PendingSendResponse | UnsentMessageResponse,
  identities: Identity[] | undefined,
): UnsentMail {
  const bodyHtml = row.body_html ?? (row.body_text ? asHtml(row.body_text) : "");
  const quotedText = row.body_html ? quotedTextOf(row.body_text, bodyHtml) : "";
  const written = row.body_text ?? "";
  return {
    id: newIdempotencyKey(),
    origin: row.replaces_message_id ? "draft" : row.in_reply_to ? "reply" : "new",
    about: row.replaces_message_id ?? row.in_reply_to ?? undefined,
    accountId: row.account_id,
    identityId: identities?.find(
      (i) =>
        i.account_id === row.account_id &&
        i.address.toLowerCase() === extractEmail(row.from_addr).toLowerCase(),
    )?.id,
    to: row.to,
    cc: row.cc ?? [],
    bcc: row.bcc ?? [],
    typed: {},
    names: recipientNames(row.to),
    subject: row.subject ?? "",
    bodyHtml,
    quotedText,
    preview: (quotedText ? written.slice(0, -quotedText.length) : written).replace(/\s+/g, " ").trim().slice(0, 120),
    inReplyTo: row.in_reply_to ?? undefined,
    references: row.references ?? undefined,
    replacesMessageId: row.replaces_message_id ?? undefined,
    fileNames: row.attachments.map((a) => a.filename ?? "attachment"),
    // Not the key it was sent with: under that one the server would answer
    // with the message that was taken back.
    sendKey: newIdempotencyKey(),
    savedAt: Date.now(),
  };
}

/** Its files, as far as they can be fetched: pasted images go back into the
 * text, the rest beside it. The mail goes on naming those that cannot. */
export async function fetchFiles(
  row: PendingSendResponse | UnsentMessageResponse,
  fetchOne: (attachmentId: string) => Promise<Blob>,
): Promise<UnsentFiles> {
  const files: UnsentFiles = { attachments: [], inlineImages: [] };
  const results = await Promise.allSettled(row.attachments.map((a) => fetchOne(a.id)));
  results.forEach((result, i) => {
    if (result.status === "rejected") return;
    const { filename, content_type, content_id } = row.attachments[i];
    const file = new File([result.value], filename ?? "attachment", {
      type: content_type ?? result.value.type,
    });
    if (content_id) files.inlineImages.push({ contentId: content_id, file });
    else files.attachments.push(file);
  });
  return files;
}

/** Opens a message the server could not send, or may have sent. */
export function useReopenFromOutbox(): (outboxId: string) => Promise<void> {
  const { data: identities } = useIdentities();
  const continueUnsent = useContinueUnsent();
  const { push } = useToast();
  return useCallback(
    async (outboxId) => {
      // Opened before and put aside: what was written since then counts.
      const begun = unsentMails().find((mail) => mail.outboxId === outboxId);
      if (begun) return continueUnsent(begun);
      try {
        const row = await api.outbox.unsent(outboxId);
        const mail: UnsentMail = {
          ...fromServer(row, identities), outboxId, mayHaveArrived: row.may_have_been_sent,
        };
        // Only a file the server no longer has may be missing: this copy is the
        // one that counts from now on.
        let unreachable: unknown;
        const files = await fetchFiles(row, (id) =>
          api.outbox.unsentAttachment(outboxId, id).catch((err: unknown) => {
            if (!(err instanceof ApiError && err.status === 404)) unreachable = err;
            throw err;
          }),
        );
        if (unreachable) throw unreachable;
        keepFiles(mail.id, files);
        keepUnsent(mail);
        await continueUnsent(mail);
      } catch (err) {
        push(
          err instanceof ApiError && err.status === 404
            ? "This message is not on the server any more."
            : `Could not open the message: ${requestProblem(err)}.`,
          "error",
        );
      }
    },
    [identities, continueUnsent, push],
  );
}
