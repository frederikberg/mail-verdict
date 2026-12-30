"use client";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { NotSpamIcon, SpamIcon } from "@/components/common/verdict-icons";
import {
  ENVELOPE_SENDER_HINT,
  distinctEnvelopeSender,
  extractEmail,
  extractSenderName,
  formatRelativeDate,
} from "@/lib/format";
import { useAccounts } from "@/hooks/use-accounts";
import type { SpamReviewItem } from "@/types/api";

interface SpamReviewRowProps {
  item: SpamReviewItem;
  onDecide: (item: SpamReviewItem, spam: boolean) => void;
  onOpen: (item: SpamReviewItem) => void;
  disabled: boolean;
}

/** One undecided spam verdict: the message, the reasoning that flagged
 * it, and the Not spam / Spam controls -- each rules the message and
 * (see use-spam-review.ts) files it to match. */
export function SpamReviewRow({ item, onDecide, onOpen, disabled }: SpamReviewRowProps) {
  const senderName = extractSenderName(item.from_addr);
  const senderEmail = extractEmail(item.from_addr);
  const envelopeSender = distinctEnvelopeSender(item.envelope_sender, item.from_addr);

  // This view spans every account with no folder in common (Junk in one,
  // the inbox in another) -- the account label is only worth showing at
  // all once more than one exists to tell apart, the same threshold
  // search-result-row.tsx uses for the same reason.
  const { data: accounts } = useAccounts();
  const accountName =
    (accounts?.length ?? 0) > 1
      ? (accounts?.find((a) => a.id === item.account_id)?.name ?? null)
      : null;

  return (
    <div className="flex flex-col gap-2 border-b px-4 py-3 sm:flex-row sm:items-start sm:gap-3">
      <div
        role="button"
        tabIndex={0}
        aria-label={`Open message: ${item.subject ?? "(no subject)"}`}
        data-testid="spam-review-open"
        onClick={() => onOpen(item)}
        onKeyDown={(e) => {
          if (e.key !== "Enter" && e.key !== " ") return;
          e.preventDefault();
          onOpen(item);
        }}
        className="min-w-0 flex-1 cursor-pointer rounded-sm"
      >
        <div className="flex flex-wrap items-center gap-x-2 sm:flex-nowrap">
          <span className="flex min-w-0 basis-full items-baseline gap-1 truncate sm:basis-auto">
            <span className="truncate text-sm font-medium text-foreground">{senderName}</span>
            {senderEmail && (
              <span
                data-testid="spam-review-sender-email"
                className="truncate text-xs text-muted-foreground"
              >
                &lt;{senderEmail}&gt;
              </span>
            )}
          </span>
          {item.is_junk && (
            <Badge variant="secondary" className="h-4 shrink-0 px-1 text-[10px]">
              Junk
            </Badge>
          )}
          {accountName && (
            <span className="shrink-0 truncate rounded-full border px-1.5 py-0 text-[10px] text-muted-foreground">
              {accountName}
            </span>
          )}
          <span className="ml-auto shrink-0 text-xs text-muted-foreground">
            {formatRelativeDate(item.received_at)}
          </span>
        </div>
        {envelopeSender && (
          <div
            data-testid="spam-review-envelope-sender"
            className="truncate text-xs text-muted-foreground"
            title={ENVELOPE_SENDER_HINT}
          >
            Envelope sender: {envelopeSender}
          </div>
        )}
        <div className="truncate text-sm text-muted-foreground">
          {item.subject ?? "(no subject)"}
        </div>
        {item.reasoning && (
          <p className="mt-1 line-clamp-2 text-xs text-muted-foreground italic">
            {item.reasoning}
          </p>
        )}
        {item.model_used && (
          <span className="text-[10px] text-muted-foreground">{item.model_used}</span>
        )}
      </div>
      <div className="flex shrink-0 items-center gap-1 self-end sm:self-auto">
        <Button
          variant="outline"
          size="sm"
          disabled={disabled}
          onClick={() => onDecide(item, false)}
          title="Not spam"
          aria-label="Not spam"
        >
          <NotSpamIcon className="h-4 w-4" />
        </Button>
        <Button
          variant="outline"
          size="sm"
          disabled={disabled}
          onClick={() => onDecide(item, true)}
          title="Spam"
          aria-label="Spam"
        >
          <SpamIcon className="h-4 w-4" />
        </Button>
      </div>
    </div>
  );
}
