"use client";

import { AlertTriangle, X } from "lucide-react";
import Link from "next/link";

import { Button } from "@/components/ui/button";
import { useAcknowledgeNotification, useAllAccountsNotifications } from "@/hooks/use-notifications";
import { cn } from "@/lib/utils";
import type { NotificationResponse } from "@/types/api";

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
  return `${named(n)} ${failed}${n.error ? `: ${n.error}` : "."}`;
}

/**
 * Says above every page that a message was not sent, or may have been. It is the
 * bell's own entry in a place nobody overlooks, whichever account is open: put away here or in the bell,
 * on whichever device, it is gone everywhere.
 */
export function OutboxDeadBanner() {
  const { notifications } = useAllAccountsNotifications();
  const sends = notifications.filter(
    (n) => (n.action === "send" || n.action === "draft") && n.outbox_id !== null,
  );
  const failed = sends.filter((n) => n.headline === null);
  const unsure = sends.filter((n) => n.headline !== null);

  return (
    <>
      {failed.length > 0 && (
        <Notice
          about={failed}
          className="bg-destructive/10 text-destructive"
          link={failed.some((n) => n.error_class !== ABOUT_THE_MESSAGE)}
        >
          {failed.length === 1
            ? whatHappened(failed[0])
            : `${failed.length} messages were not sent or saved. The bell lists them, with the reason.`}
        </Notice>
      )}
      {unsure.length > 0 && (
        <Notice about={unsure} className="bg-muted">
          {unsure.length === 1
            ? `${named(unsure[0])} may have been sent. Check with the recipient before sending it again.`
            : `${unsure.length} messages may have been sent. The bell lists them. Check with the recipients before sending them again.`}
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
  return (
    <div
      role="status"
      data-testid="unsent-notice"
      className={cn("flex items-center gap-2 border-b px-3 py-1.5 text-sm", className)}
    >
      <AlertTriangle className="h-4 w-4 shrink-0" />
      <span className="line-clamp-3 min-w-0 flex-1 break-words">{children}</span>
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
