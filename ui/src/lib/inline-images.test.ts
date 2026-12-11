import { test } from "node:test";
import assert from "node:assert/strict";

import { inlineImageAttachments } from "./inline-images.ts";
import type { AttachmentSummary } from "../types/api.ts";

const attachment = (id: string, contentId: string | null): AttachmentSummary => ({
  id,
  filename: `${id}.png`,
  content_type: "image/png",
  size_bytes: 10,
  content_id: contentId,
});

test("only attachments whose content id a cid image names come back, once each", () => {
  const files = [attachment("a", "logo"), attachment("b", "photo"), attachment("c", null), attachment("d", "unused")];
  const html =
    '<p>Hi</p><img src="cid:photo" width="40"><img alt="x" src="cid:logo"><img src="cid:photo"><img src="cid:foreign">' +
    '<img src="https://example.org/a.png">';
  assert.deepEqual(
    inlineImageAttachments(html, files).map((f) => f.id),
    ["b", "a"],
  );
});
