"use client";

/**
 * The one question before a change to an event that needs one: which
 * events of a series it applies to, whether the guests are told by mail,
 * or both. A change that is neither part of a series nor mails anyone
 * asks nothing, and never comes here.
 *
 * Saving or deleting with guests offers the same change without mail, and
 * the confirming button repeats the outcome. A first invitation (a new
 * event with guests, or the first guests of one) is asked as "Send
 * invitations?" with Save and send / Save without sending. A series with
 * nobody to mail keeps its two direct choices, the frequent case at one
 * click. "This and following" needs a series split the API does not yet
 * support (`scope: "following"`), so only the two scopes that work are
 * offered.
 */

import { useEffect, useState } from "react";
import { Loader2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { plannedRecipients, type MailPlan } from "@/lib/event-mail";
import type { RecurrenceScope } from "@/types/api";

export type EventChangeAction = "save" | "move" | "delete";

interface EventChangeDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  action: EventChangeAction;
  /** The event's title, so that a delete says what it destroys. */
  eventName?: string;
  /** Set when the change may apply to one occurrence or the whole series:
   * the occurrence's day, as "Only this event, <day>" names it. */
  occurrenceDay?: string;
  /** Set when the change applies to the whole series without a choice
   * (a new repeat rule, a changed guest list), as the sentence saying so. */
  wholeSeriesNote?: string;
  /** Who would be mailed what; absent when nobody would be. */
  mail?: MailPlan;
  /** The address the mail goes out from, when known. */
  from?: string;
  isConfirming?: boolean;
  onConfirm: (scope: RecurrenceScope | undefined, notify: boolean) => void;
}

function names(list: string[]): string {
  if (list.length <= 3) return list.join(", ");
  return `${list.length} guests`;
}

function guests(n: number): string {
  return `${n} guest${n === 1 ? "" : "s"}`;
}

/** One line per kind of mail, only the kinds that apply. */
function mailLines(plan: MailPlan, action: EventChangeAction): string[] {
  if (action === "delete") {
    const all = [...plan.update, ...plan.cancel];
    return [`${names(all)} ${all.length === 1 ? "gets" : "get"} a cancellation`];
  }
  const lines: string[] = [];
  if (plan.invite.length) lines.push(`${names(plan.invite)} ${plan.invite.length === 1 ? "gets" : "get"} an invitation`);
  if (plan.cancel.length) lines.push(`${names(plan.cancel)} ${plan.cancel.length === 1 ? "gets" : "get"} a cancellation`);
  if (plan.update.length) {
    const who = plan.update.length <= 3 ? names(plan.update) : guests(plan.update.length);
    lines.push(`${who} ${plan.update.length === 1 ? "gets" : "get"} an update`);
  }
  return lines;
}

const VERB: Record<EventChangeAction, string> = { save: "Save", move: "Move", delete: "Delete" };

export function EventChangeDialog({
  open,
  onOpenChange,
  action,
  eventName,
  occurrenceDay,
  wholeSeriesNote,
  mail,
  from,
  isConfirming = false,
  onConfirm,
}: EventChangeDialogProps) {
  const [scope, setScope] = useState<RecurrenceScope>("this");
  const [notify, setNotify] = useState(true);

  useEffect(() => {
    if (!open) return;
    setScope("this");
    setNotify(true);
  }, [open]);

  const series = occurrenceDay !== undefined;
  const recipients = mail ? plannedRecipients(mail) : 0;
  const invitationOnly = mail !== undefined && action === "save" && recipients === mail.invite.length && recipients > 0;
  const chosenScope = series ? scope : wholeSeriesNote ? "all" : undefined;
  const verb = VERB[action];
  const destructive = action === "delete";

  const named = eventName ? ` “${eventName}”` : "";
  const title = invitationOnly
    ? "Send invitations?"
    : action === "delete"
      ? series ? `Delete recurring event${named}` : `Delete ${eventName ? `“${eventName}”` : "this event"}?`
      : series || wholeSeriesNote
        ? "Change recurring event"
        : action === "move" ? "Move this event?" : "Save this change?";

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="md" data-testid="event-change-dialog">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
        </DialogHeader>

        {wholeSeriesNote && <p className="text-sm text-muted-foreground">{wholeSeriesNote}</p>}

        {series && !mail ? (
          // Nothing to mail: the two scopes are the answer, one click each.
          <>
            <div className="flex flex-col gap-2">
              <Button
                variant="outline"
                className="justify-start"
                autoFocus
                disabled={isConfirming}
                onClick={() => onConfirm("this", false)}
              >
                Only this event, {occurrenceDay}
              </Button>
              <Button
                variant="outline"
                className="justify-start"
                disabled={isConfirming}
                onClick={() => onConfirm("all", false)}
              >
                All events of the series
              </Button>
            </div>
            {destructive && <p className="text-xs text-muted-foreground">This cannot be undone.</p>}
            <Button variant="ghost" size="sm" onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
          </>
        ) : (
          <div className="flex flex-col gap-3">
            {series && (
              <fieldset className="flex flex-col gap-1.5 text-sm">
                <legend className="sr-only">Which events</legend>
                {(["this", "all"] as const).map((value) => (
                  <label key={value} className="flex items-center gap-2">
                    <input
                      type="radio"
                      name="event-change-scope"
                      value={value}
                      checked={scope === value}
                      onChange={() => setScope(value)}
                    />
                    {value === "this" ? `Only this event, ${occurrenceDay}` : "All events of the series"}
                  </label>
                ))}
              </fieldset>
            )}

            {mail && (
              <div className="flex flex-col gap-1 text-sm">
                {mailLines(mail, action).map((line) => (
                  <p key={line}>{line}</p>
                ))}
                {from && <p className="text-xs text-muted-foreground">From {from}</p>}
              </div>
            )}

            {mail && !invitationOnly && (
              <div className="flex items-center justify-between gap-2">
                <Label htmlFor="event-change-notify">
                  {mailLines(mail, action).length > 1 ? "Tell them by mail" : `Tell ${recipients === 1 ? "the guest" : `the ${guests(recipients)}`} by mail`}
                </Label>
                <Switch id="event-change-notify" checked={notify} onCheckedChange={setNotify} />
              </div>
            )}

            {destructive && <p className="text-xs text-muted-foreground">This cannot be undone.</p>}

            <div className="flex flex-wrap justify-end gap-2">
              <Button variant="outline" onClick={() => onOpenChange(false)}>
                Cancel
              </Button>
              {invitationOnly ? (
                <>
                  <Button variant="outline" disabled={isConfirming} onClick={() => onConfirm(chosenScope, false)}>
                    Save without sending
                  </Button>
                  <Button disabled={isConfirming} onClick={() => onConfirm(chosenScope, true)}>
                    {isConfirming && <Loader2 className="mr-1 h-3 w-3 animate-spin" />}
                    Save and send
                  </Button>
                </>
              ) : (
                <Button
                  variant={destructive ? "destructive" : "default"}
                  disabled={isConfirming}
                  onClick={() => onConfirm(chosenScope, mail !== undefined && notify)}
                >
                  {isConfirming && <Loader2 className="mr-1 h-3 w-3 animate-spin" />}
                  {!mail
                    ? verb
                    : notify
                      ? `${verb} and mail ${guests(recipients)}`
                      : `${verb} without mailing`}
                </Button>
              )}
            </div>
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}
