/**
 * The inline images of a reopened draft. The quote the draft is reopened
 * from keeps an image that names one of the draft's own attachments as
 * `<img src="cid:X">`; the attachment whose `content_id` is X is the file
 * to hand back to the editor, which uploads it again as inline on send.
 */

import type { AttachmentSummary } from "@/types/api";

const CID_SRC = /<img\b[^>]*?\ssrc="cid:([^"]+)"/gi;

/** The attachments an html's `cid:` images name, each once, in document order. */
export function inlineImageAttachments(
  html: string,
  attachments: readonly AttachmentSummary[],
): AttachmentSummary[] {
  const found: AttachmentSummary[] = [];
  for (const [, cid] of html.matchAll(CID_SRC)) {
    const attachment = attachments.find((a) => a.content_id === cid);
    if (attachment && !found.includes(attachment)) found.push(attachment);
  }
  return found;
}
