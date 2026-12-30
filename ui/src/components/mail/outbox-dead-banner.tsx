"use client";

import { useSyncExternalStore } from "react";
import { AlertTriangle, X } from "lucide-react";
import Link from "next/link";

import { Button } from "@/components/ui/button";
import { useAcknowledgeNotification, useAllAccountsNotifications } from "@/hooks/use-notifications";
import { useReopenFromOutbox } from "@/hooks/use-unsent-mail";
import { subscribeUnsent, unsentMails, type UnsentMail } from "@/lib/unsent-mail";
import { mailServerProblem } from "@/lib/failure-words";
import { cn } from "@/lib/utils";
import type { NotificationResponse } from "@/types/api";

const NONE: readonly UnsentMail[] = [];

/** Failures the account's settings have nothing to do with: the server looked
 * at this one message and refused it. */
const ABOUT_THE_MESSAGE = "server_refused";

/** `“Lunch” to anna@example.org`, or "A message" where neither is known. */
function named(n: NotificationResponse): string {
  const { subject, to } = n.detail ?? {};
  const titled = typeof subject === "string" && subject ? `“${subject}”` : null;
  if (n.action === "draft") return titled ? `The draft ${titled}` : "A draft";
  const what = titled ?? "A message";
  return Array.isArray(to) && to.length > 0 ? `${what} to ${to.join(", ")}` : what;
}

function whatHappened(n: NotificationResponse): string {
  const failed = n.action === "draft" ? "was not saved" : "was not sent";
  const why = mailServerProblem(n.error_class, n.error);
  return `${named(n)} ${failed}${why ? `: ${why}` : "."}`;
}

/** Whether a notification is about a message to send or a draft to save that
 * the server still holds as it was written. */
export function isUnsentMail(n: NotificationResponse): boolean {
  return (n.action === "send" || n.action === "draft") && n.outbox_id !== null;
}

/** So many are named one by one. */
const NAMED = 3;

/**
 * Says above every page that a message was not sent, or may have been. It is the
 * bell's own entry in a place nobody overlooks, whichever account is open: put away here or in the bell,
 * on whichever device, it is gone everywhere. One opened again here is among
 * this browser's unsent mails instead, until it is sent or saved.
 */
export function OutboxDeadBanner() {
  const { notifications } = useAllAccountsNotifications();
  const begun = useSyncExternalStore(subscribeUnsent, unsentMails, () => NONE);
  const sends = notifications.filter(
    (n) => isUnsentMail(n) && !begun.some((mail) => mail.outboxId === n.outbox_id),
  );
  const failed = sends.filter((n) => n.headline === null);
  const unsure = sends.filter((n) => n.headline !== null);
  const mayBeSettings = (n: NotificationResponse) => n.error_class !== ABOUT_THE_MESSAGE;

  return (
    <>
      {failed.length <= NAMED ? (
        failed.map((n) => (
          <Notice key={n.id} about={[n]} className="bg-destructive/10 text-destructive" link={mayBeSettings(n)}>
            {whatHappened(n)}
          </Notice>
        ))
      ) : (
        <Notice about={failed} className="bg-destructive/10 text-destructive" link={failed.some(mayBeSettings)}>
          {`${failed.length} messages were not sent or saved. The bell lists them, with the reason.`}
        </Notice>
      )}
      {unsure.length <= NAMED ? (
        unsure.map((n) => (
          <Notice key={n.id} about={[n]} className="bg-muted">
            {`${named(n)} may have been sent. Check with the recipient before sending it again.`}
          </Notice>
        ))
      ) : (
        <Notice about={unsure} className="bg-muted">
          {`${unsure.length} messages may have been sent. The bell lists them. Check with the recipients before sending them again.`}
        </Notice>
      )}
    </>
  );
}

function Notice({
  about,
  className,
  link = false,
  children,
}: {
  about: NotificationResponse[];
  className: string;
  /** Whether the account's settings may be what is wrong. */
  link?: boolean;
  children: string;
}) {
  const acknowledge = useAcknowledgeNotification();
  const reopen = useReopenFromOutbox();
  return (
    <div
      role="status"
      data-testid="unsent-notice"
      className={cn("flex flex-wrap items-center gap-x-2 gap-y-1 border-b px-3 py-1.5 text-sm", className)}
    >
      <AlertTriangle className="h-4 w-4 shrink-0" />
      <span className="line-clamp-3 min-w-40 flex-1 break-words">{children}</span>
      {about.length === 1 && (
        <Button
          variant="outline"
          size="sm"
          className="h-7 shrink-0 text-foreground"
          onClick={() => void reopen(about[0].outbox_id!)}
        >
          Open
        </Button>
      )}
      {link && (
        <Link href="/settings/accounts" className="shrink-0 underline">
          Open account settings
        </Link>
      )}
      <Button
        variant="ghost"
        size="icon-sm"
        className="shrink-0"
        aria-label="Put away"
        title="Put away, on every device"
        disabled={acknowledge.isPending}
        onClick={() => {
          for (const n of about) {
            acknowledge.mutate({ accountId: n.account_id, notificationId: n.id });
          }
        }}
      >
        <X className="h-4 w-4" />
      </Button>
    </div>
  );
}
