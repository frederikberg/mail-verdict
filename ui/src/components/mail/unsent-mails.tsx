"use client";

import { useEffect, useRef, useState } from "react";
import { usePathname } from "next/navigation";
import { useAtomValue } from "jotai";
import { PencilLine, Trash2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { useIsMobile } from "@/hooks/use-mobile";
import { useToast } from "@/hooks/use-toast";
import { useContinueUnsent, useDeleteUnsent, useWaitingMails } from "@/hooks/use-unsent-mail";
import { selectedMailIdAtom } from "@/lib/atoms";
import { formatRelativeDate } from "@/lib/format";
import { unsentDetail, unsentTitle, type UnsentMail } from "@/lib/unsent-mail";

/** So many are named before the rest folds up: as many as leave the list its room. */
const NAMED = { desktop: 2, phone: 1 };

/**
 * The mails that were begun here and not sent, above the list: where a person
 * starts their day, and not only in the mail one of them answers. Each stays
 * until it is sent, saved as a draft or deleted. On any other page a mail that
 * was just left is named once, in passing.
 */
export function UnsentMails() {
  const mails = useWaitingMails();
  const pathname = usePathname();
  const isMobile = useIsMobile();
  const isReading = useAtomValue(selectedMailIdAtom) !== null;
  const isListShown = pathname === "/" && !(isMobile && isReading);
  const { push } = useToast();
  const continueUnsent = useContinueUnsent();

  const named = useRef<Set<string> | null>(null);
  useEffect(() => {
    const before = named.current;
    named.current = new Set(mails.map((mail) => mail.id));
    // Those that were there when the page opened are news to nobody.
    if (before === null || isListShown) return;
    for (const mail of mails) {
      if (before.has(mail.id)) continue;
      push(`Not sent, kept for you: ${unsentTitle(mail)}`, "info", 8000, {
        label: "Continue", onClick: () => void continueUnsent(mail),
      });
    }
  }, [mails, isListShown, push, continueUnsent]);

  if (!isListShown || mails.length === 0) return null;
  return (
    <div className="border-b bg-muted/60" data-testid="unsent-mails">
      <UnsentRows mails={mails} />
    </div>
  );
}

export function UnsentRows({
  mails,
  onContinue,
}: {
  mails: readonly UnsentMail[];
  /** Takes one up in place of the compose window. */
  onContinue?: (mail: UnsentMail) => void;
}) {
  const [isUnfolded, setIsUnfolded] = useState(false);
  const continueUnsent = useContinueUnsent();
  const deleteUnsent = useDeleteUnsent();
  const most = useIsMobile() ? NAMED.phone : NAMED.desktop;
  const shown = isUnfolded || mails.length <= most + 1 ? mails : mails.slice(0, most);
  return (
    <ul aria-label="Mails not sent">
      {shown.map((mail) => (
        <li key={mail.id} className="flex min-w-0 items-center gap-2 px-3 py-1 text-sm">
          <PencilLine className="h-4 w-4 shrink-0 text-muted-foreground" />
          {/* One line where there is room; on a phone the name has a line of its own. */}
          <span className="flex min-w-0 flex-1 flex-col sm:flex-row sm:items-center sm:gap-2">
            <span className="max-w-full shrink-0 truncate">
              Not sent: <span className="font-medium">{unsentTitle(mail)}</span>
            </span>
            <span className="min-w-0 truncate text-xs text-muted-foreground sm:text-sm">
              {[formatRelativeDate(new Date(mail.savedAt).toISOString()), unsentDetail(mail)]
                .filter(Boolean)
                .join(" · ")}
            </span>
          </span>
          <Button
            size="sm"
            className="h-7 shrink-0"
            onClick={() => (onContinue ? onContinue(mail) : void continueUnsent(mail))}
          >
            Continue
          </Button>
          <Button
            variant="ghost"
            size="icon-sm"
            className="shrink-0"
            title="Delete"
            aria-label={`Delete: ${unsentTitle(mail)}`}
            onClick={() => void deleteUnsent(mail)}
          >
            <Trash2 className="h-3.5 w-3.5" />
          </Button>
        </li>
      ))}
      {shown.length < mails.length && (
        <li className="px-3 pb-1">
          <button
            type="button"
            className="text-xs text-muted-foreground underline underline-offset-2 hover:text-foreground"
            onClick={() => setIsUnfolded(true)}
          >
            {mails.length - shown.length} more not sent
          </button>
        </li>
      )}
    </ul>
  );
}
