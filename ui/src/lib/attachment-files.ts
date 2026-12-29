/**
 * Downloads a message's attachments and hands them back as Files, ready to
 * attach to a new outbox row.
 */

import { fetchWithAccess } from "@/lib/unlock/access";
import { api } from "@/lib/api";
import type { AttachmentSummary } from "@/types/api";

export async function fetchAttachmentFiles(
  messageId: string,
  attachments: readonly AttachmentSummary[],
): Promise<File[]> {
  return Promise.all(
    attachments.map(async (att) => {
      const res = await fetchWithAccess(api.mails.attachmentUrl(messageId, att.id));
      if (!res.ok) throw new Error(`Could not download ${att.filename ?? "an attachment"}`);
      const blob = await res.blob();
      return new File([blob], att.filename ?? "attachment", {
        type: att.content_type ?? blob.type,
      });
    }),
  );
}
