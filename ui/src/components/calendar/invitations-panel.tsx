"use client";

/**
 * Everything that waits for the person's answer, in one list opened from
 * the calendar's toolbar: events to answer, changes and cancellations the
 * organizer sent by mail that are not applied yet, and invitations that
 * reached no calendar. Each row opens where it is answered -- the event's
 * own details for an answer (its answer control is there, so an answer
 * goes the way every other answer goes), the mail's invitation card for
 * the rest -- and "Not now" sets it aside on every device until the
 * organizer asks again. The server decides what waits
 * (GET /calendar/invitations); lib/invitation-list.ts places and words it.
 */

import { useState } from "react";
import { useAtom } from "jotai";
import { ChevronDown, ChevronRight, Loader2, MailQuestion } from "lucide-react";

import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { useOpenCalendarEvent } from "@/hooks/use-calendar-navigate";
import { useInvitationCount, useInvitationList, useSetInvitationsAside } from "@/hooks/use-invitation";
import { useOpenMessage } from "@/hooks/use-open-message";
import { useToast } from "@/hooks/use-toast";
import { invitationsOpenAtom } from "@/lib/atoms";
import {
  groupInvitations,
  invitationFrom,
  invitationLine,
  invitationTarget,
  overlapLine,
} from "@/lib/invitation-list";
import { describeRrule } from "@/lib/recurrence";
import type { InvitationItem } from "@/types/api";

const ACTION: Record<InvitationItem["kind"], string> = {
  needs_answer: "Answer…",
  pending_review: "Review…",
  unfiled: "Add to calendar…",
};

function InvitationRow({
  item,
  onOpen,
  onSetAside,
  busy,
}: {
  item: InvitationItem;
  onOpen: (item: InvitationItem) => void;
  onSetAside: (item: InvitationItem, setAside: boolean) => void;
  busy: boolean;
}) {
  const from = invitationFrom(item);
  const overlap = overlapLine(item);
  const repeats = item.rrule ? describeRrule(item.rrule, new Date(item.start)) : null;
  const target = invitationTarget(item);
  return (
    <li data-testid="invitation-item" className="flex flex-col gap-1 rounded-md border px-3 py-2">
      <p className="text-sm font-medium">{item.summary || "(no title)"}</p>
      <p className="text-xs text-muted-foreground">
        {invitationLine(item)}
        {repeats && ` · ${repeats}`}
      </p>
      {from && (
        <p className="text-xs text-muted-foreground">
          {item.kind === "pending_review" && item.from_addr && item.from_addr !== item.organizer?.email
            ? `From ${from}, sent by ${item.from_addr}`
            : `From ${from}`}
        </p>
      )}
      {overlap && <p className="text-xs text-amber-700 dark:text-amber-400">{overlap}</p>}
      {item.error && <p className="text-xs text-destructive">Could not be added: {item.error}</p>}
      <div className="flex items-center gap-2 pt-1">
        {target && (
          <Button size="sm" variant="outline" className="h-7" onClick={() => onOpen(item)}>
            {ACTION[item.kind]}
          </Button>
        )}
        {!item.from_spam && (
          <Button
            size="sm"
            variant="ghost"
            className="h-7"
            disabled={busy}
            onClick={() => onSetAside(item, !item.set_aside)}
          >
            {item.set_aside ? "Put back" : "Not now"}
          </Button>
        )}
      </div>
    </li>
  );
}

function Folded({
  title,
  items,
  children,
}: {
  title: string;
  items: InvitationItem[];
  children: (item: InvitationItem) => React.ReactNode;
}) {
  const [open, setOpen] = useState(false);
  if (items.length === 0) return null;
  const Icon = open ? ChevronDown : ChevronRight;
  return (
    <section className="flex flex-col gap-2">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="flex items-center gap-1 text-left text-xs font-medium text-muted-foreground hover:text-foreground"
      >
        <Icon className="h-3.5 w-3.5" />
        {title}, {items.length}
      </button>
      {open && <ul className="flex flex-col gap-2">{items.map(children)}</ul>}
    </section>
  );
}

export function InvitationsPanel({ compact }: { compact: boolean }) {
  const [open, setOpen] = useAtom(invitationsOpenAtom);
  const [confirmAll, setConfirmAll] = useState(false);
  const { data: countData } = useInvitationCount();
  const { data, isLoading, isError, error, refetch } = useInvitationList(open);
  const setAside = useSetInvitationsAside();
  const openEvent = useOpenCalendarEvent();
  const { openMessageById } = useOpenMessage();
  const { push: pushToast } = useToast();

  const count = countData?.count ?? 0;
  const groups = groupInvitations(data?.items ?? []);
  const waiting = groups.sections.flatMap((s) => s.items);

  const openItem = (item: InvitationItem) => {
    const target = invitationTarget(item);
    if (!target) return;
    setOpen(false);
    if (target.kind === "event") openEvent(target, { returnAfter: true });
    else void openMessageById(target.messageId);
  };

  const changeAside = (items: InvitationItem[], aside: boolean) =>
    setAside.mutate(
      { items: items.map((i) => i.item), setAside: aside },
      {
        onSuccess: () => setConfirmAll(false),
        onError: (err) => pushToast(`Could not save: ${err.message}`, "error"),
      },
    );

  const row = (item: InvitationItem) => (
    <InvitationRow
      key={item.item}
      item={item}
      onOpen={openItem}
      onSetAside={(i, aside) => changeAside([i], aside)}
      busy={setAside.isPending}
    />
  );

  const label = count > 0 ? `Invitations: ${count} waiting` : "Invitations";

  return (
    <>
      <Button
        variant="outline"
        size="sm"
        className="relative gap-1"
        aria-label={label}
        title={label}
        onClick={() => setOpen(true)}
      >
        <MailQuestion className="h-4 w-4" />
        {!compact && "Invitations"}
        {count > 0 && (
          <span className="rounded-full bg-amber-500 px-1.5 text-[11px] font-medium leading-4 text-white">
            {count}
          </span>
        )}
      </Button>

      <Sheet open={open} onOpenChange={setOpen}>
        <SheetContent side="right" className="w-full overflow-y-auto sm:max-w-md">
          <SheetHeader>
            <SheetTitle>Invitations</SheetTitle>
            <SheetDescription>
              {count === 0 ? "Nothing waits for your answer." : `${count} wait${count === 1 ? "s" : ""} for your answer.`}
            </SheetDescription>
          </SheetHeader>
          <div className="flex flex-col gap-4 px-4 pb-4">
            {isLoading ? (
              <div className="flex items-center gap-2 text-sm text-muted-foreground">
                <Loader2 className="h-4 w-4 animate-spin" />
                Loading…
              </div>
            ) : isError ? (
              <div className="flex flex-col items-start gap-2 text-sm">
                <p className="text-destructive">Could not load invitations: {error.message}</p>
                <Button size="sm" variant="outline" onClick={() => void refetch()}>
                  Retry
                </Button>
              </div>
            ) : (
              <>
                {groups.sections.length === 0 && (
                  <p className="text-sm text-muted-foreground">No open invitations</p>
                )}
                {groups.sections.map((section) => (
                  <section key={section.kind} className="flex flex-col gap-2">
                    <h3 className="text-xs font-medium text-muted-foreground">{section.title}</h3>
                    <ul className="flex flex-col gap-2">{section.items.map(row)}</ul>
                  </section>
                ))}
                <Folded title="Set aside" items={groups.setAside}>
                  {row}
                </Folded>
                <Folded title="From mail marked as spam" items={groups.fromSpam}>
                  {row}
                </Folded>
                {waiting.length > 1 && (
                  <Button
                    variant="ghost"
                    size="sm"
                    className="self-start text-xs"
                    onClick={() => setConfirmAll(true)}
                  >
                    Set all aside
                  </Button>
                )}
              </>
            )}
          </div>
        </SheetContent>
      </Sheet>

      <ConfirmDialog
        open={confirmAll}
        onOpenChange={setConfirmAll}
        title={`Set ${waiting.length} invitations aside?`}
        description="They stay in your calendar, unanswered, and move under 'Set aside' in this list."
        confirmLabel="Set aside"
        confirmVariant="default"
        isConfirming={setAside.isPending}
        onConfirm={() => changeAside(waiting, true)}
      />
    </>
  );
}
