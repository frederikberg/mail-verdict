"use client";

import { useCallback, useRef, useState } from "react";
import { VList, type VListHandle } from "virtua";
import { Loader2, ShieldCheck } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { NotSpamIcon, SpamIcon } from "@/components/common/verdict-icons";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { LoadFailed } from "@/components/common/load-failed";
import { SpamReviewRow } from "@/components/mail/spam-review-row";
import { useOpenMessage } from "@/hooks/use-open-message";
import { useSpamReviewDecision, useSpamReviewList } from "@/hooks/use-spam-review";
import { useToast } from "@/hooks/use-toast";
import type { SpamReviewItem } from "@/types/api";

/** How near the bottom, in px, triggers the next page -- same threshold
 * the mail list and search page use for their own VList. */
const LOAD_MORE_MARGIN = 200;

type BulkKind = "spam" | "not_spam";

/**
 * Everything the classifier currently calls spam with no ruling on it yet,
 * across every account and folder including Junk -- a view over verdicts,
 * not a folder. Nothing here moves a message except a rejected verdict on
 * one already sitting in Junk (see use-spam-review.ts).
 */
export function SpamReviewPage() {
  const review = useSpamReviewList();
  const { items, isLoading, isFetchingNextPage, hasNextPage, fetchNextPage } = review;
  const { decide } = useSpamReviewDecision();
  const { openMessageById } = useOpenMessage();
  const { push: pushToast } = useToast();
  const vlistRef = useRef<VListHandle>(null);
  const [pendingBulk, setPendingBulk] = useState<BulkKind | null>(null);

  const handleScroll = useCallback(
    (offset: number) => {
      if (!vlistRef.current) return;
      const { scrollSize, viewportSize } = vlistRef.current;
      if (
        scrollSize - offset - viewportSize < LOAD_MORE_MARGIN &&
        hasNextPage &&
        !isFetchingNextPage
      ) {
        fetchNextPage();
      }
    },
    [hasNextPage, isFetchingNextPage, fetchNextPage],
  );

  // "Everything currently listed" -- the loaded batch, not the whole
  // matching set, the same scope a folder-wide predicate explicitly is
  // not needed for here: verdicts are corrected one at a time server-side
  // and there is nothing like a bulk-action scope for this query.
  const runBulk = useCallback(
    (kind: BulkKind) => {
      const batch: SpamReviewItem[] = items;
      decide(batch, kind === "spam");
      pushToast(
        `${batch.length} message${batch.length === 1 ? "" : "s"} marked as ${kind === "spam" ? "spam" : "not spam"}`,
        "success",
      );
    },
    [items, decide, pushToast],
  );

  const openOne = useCallback(
    (item: SpamReviewItem) => void openMessageById(item.message_id),
    [openMessageById],
  );

  const decideOne = useCallback(
    (item: SpamReviewItem, spam: boolean) => decide([item], spam),
    [decide],
  );

  return (
    <div className="flex h-full flex-col gap-3 p-4">
      <div className="flex items-center gap-3">
        <h1 className="text-xl font-semibold">Spam review</h1>
        {!isLoading && !review.isError && (
          <Badge variant="secondary">
            {items.length}{hasNextPage ? "+" : ""} to review
          </Badge>
        )}
        <div className="ml-auto flex gap-2">
          <Button
            variant="outline"
            size="sm"
            disabled={items.length === 0}
            onClick={() => setPendingBulk("not_spam")}
          >
            <NotSpamIcon className="h-4 w-4" />
            All good
          </Button>
          <Button
            variant="outline"
            size="sm"
            disabled={items.length === 0}
            onClick={() => setPendingBulk("spam")}
          >
            <SpamIcon className="h-4 w-4" />
            All spam
          </Button>
        </div>
      </div>

      <div className="flex-1 overflow-hidden rounded-lg border">
        {isLoading && (
          <div className="flex flex-col gap-3 p-4">
            {Array.from({ length: 6 }).map((_, i) => (
              <Skeleton key={i} className="h-16 w-full" />
            ))}
          </div>
        )}

        {review.isError && items.length === 0 && (
          <LoadFailed what="The list could not be loaded." query={review} />
        )}

        {!isLoading && !review.isError && items.length === 0 && (
          <div className="flex h-full flex-col items-center justify-center gap-3 p-8 text-muted-foreground">
            <ShieldCheck className="h-12 w-12 opacity-50" />
            <p>Nothing to review</p>
          </div>
        )}

        {!isLoading && items.length > 0 && (
          <VList ref={vlistRef} className="h-full" itemSize={96} onScroll={handleScroll}>
            {items.map((item) => (
              <SpamReviewRow
                key={item.message_id}
                item={item}
                onDecide={decideOne}
                onOpen={openOne}
                disabled={false}
              />
            ))}
          </VList>
        )}

        {isFetchingNextPage && (
          <div className="flex items-center justify-center py-3">
            <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />
          </div>
        )}
      </div>

      <ConfirmDialog
        open={pendingBulk !== null}
        onOpenChange={(open) => {
          if (!open) setPendingBulk(null);
        }}
        title={
          `Mark ${items.length} message${items.length === 1 ? "" : "s"} as ${pendingBulk === "spam" ? "spam" : "not spam"}?`
        }
        description={
          pendingBulk === "spam"
            ? "Rules every message currently listed spam and moves it to Junk."
            : "Rules every message currently listed not spam, and moves any of them sitting in Junk back to the inbox."
        }
        confirmLabel={pendingBulk === "spam" ? "All spam" : "All good"}
        confirmVariant="default"
        onConfirm={() => {
          const kind = pendingBulk;
          setPendingBulk(null);
          if (kind) runBulk(kind);
        }}
      />
    </div>
  );
}
