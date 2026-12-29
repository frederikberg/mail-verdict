"use client";

/**
 * "Let a device in?", wherever the person is.
 *
 * It lies over everything, an open composer included, and leaves what is
 * under it alone: it is no dialog, so nothing closes behind it, and it takes
 * the caret only when nobody is typing.
 */

import { useEffect, useRef, useState, type FormEvent } from "react";
import { createPortal } from "react-dom";
import { atom, useAtom } from "jotai";
import { Laptop, Loader2, Smartphone } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Problem } from "@/components/unlock/scene";
import { useWaitingDevices, useWaysInChange } from "@/hooks/use-unlock";
import { useToast } from "@/hooks/use-toast";
import { ApiError, api } from "@/lib/api";
import { unlockProblem } from "@/lib/unlock/words";
import { isEditableElement } from "@/lib/utils";
import type { WaitingDevice } from "@/types/unlock";

const NO_ANSWER = "The server does not answer right now. Try again in a moment.";

/** The requests put off with "Later": they stay in the list of devices. */
export const laterAtom = atom<ReadonlySet<string>>(new Set<string>());

export function ApprovalSheet() {
  const { data } = useWaitingDevices();
  const [later, setLater] = useAtom(laterAtom);
  const device = data?.find((waiting) => !later.has(waiting.id));
  if (!device) return null;
  return createPortal(
    <Sheet key={device.id} device={device} onLater={() => setLater(new Set(later).add(device.id))} />,
    document.body,
  );
}

export function waitingName(device: Pick<WaitingDevice, "kind" | "label">): string {
  return device.label ?? (device.kind === "phone" ? "A phone" : "A browser");
}

function Sheet({ device, onLater }: { device: WaitingDevice; onLater: () => void }) {
  const { push } = useToast();
  const [digits, setDigits] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const input = useRef<HTMLInputElement>(null);
  const answer = useWaysInChange((typed: string | null) =>
    typed === null ? api.unlock.refuse(device.id) : api.unlock.approve(device.id, typed),
  );
  const name = waitingName(device);
  const Icon = device.kind === "phone" ? Smartphone : Laptop;

  useEffect(() => {
    if (!isEditableElement(document.activeElement)) input.current?.focus();
  }, []);

  const letIn = (e: FormEvent) => {
    e.preventDefault();
    if (digits.length !== 2 || answer.isPending) return;
    setProblem(null);
    answer.mutate(digits, {
      onSuccess: () => push(`${name} is let in`, "success"),
      onError: (err) => {
        const left = err instanceof ApiError && (err.body as { left?: number } | undefined)?.left;
        if (left === 0) {
          push("That was the third wrong entry. Ask again on the other device; the digits change.", "warning");
        }
        setProblem(unlockProblem(err, NO_ANSWER));
        setDigits("");
        input.current?.focus();
      },
    });
  };

  return (
    <form
      role="dialog"
      aria-label="Let a device in?"
      data-slot="approval-sheet"
      onSubmit={letIn}
      // What lies under it must not take a press in here for one outside
      // itself, nor a key for one of its shortcuts.
      onKeyDown={(e) => e.stopPropagation()}
      className="pointer-events-auto fixed top-3 left-1/2 z-[90] flex w-[calc(100%-1.5rem)] max-w-sm -translate-x-1/2 flex-col gap-3 rounded-xl bg-popover p-4 text-sm text-popover-foreground shadow-xl ring-1 ring-foreground/15"
    >
      <h2 className="text-base font-semibold">Let a device in?</h2>
      <p className="flex items-center gap-2">
        <Icon className="h-4 w-4 shrink-0 text-muted-foreground" />
        <span className="flex min-w-0 flex-col">
          <span className="font-medium break-words">{name}</span>
          {device.visit && (
            <span className="text-muted-foreground">Just this visit, 12 hours at most</span>
          )}
        </span>
      </p>
      <p className="text-muted-foreground">
        It will read and send your mail. Only let in a device you have in front of you.
      </p>
      <label className="flex items-center gap-3">
        <span className="flex-1">The two digits it shows</span>
        <Input
          ref={input}
          inputMode="numeric"
          autoComplete="off"
          maxLength={2}
          aria-label="The two digits it shows"
          value={digits}
          onChange={(e) => {
            setDigits(e.target.value.replace(/\D/g, "").slice(0, 2));
            setProblem(null);
          }}
          className="h-12 w-20 text-center text-2xl font-semibold tracking-widest tabular-nums md:text-2xl"
        />
      </label>
      {problem && <Problem>{problem}</Problem>}
      <div className="flex flex-wrap justify-end gap-2">
        <Button type="button" variant="ghost" className="mr-auto" onClick={onLater}>
          Later
        </Button>
        <Button
          type="button"
          variant="destructive"
          disabled={answer.isPending}
          onClick={() =>
            answer.mutate(null, {
              onSuccess: () => push("It was not let in", "info"),
              onError: (err) => setProblem(unlockProblem(err, NO_ANSWER)),
            })
          }
        >
          No, that is not mine
        </Button>
        <Button type="submit" disabled={digits.length !== 2 || answer.isPending}>
          {answer.isPending && <Loader2 className="animate-spin" />}
          Let it in
        </Button>
      </div>
    </form>
  );
}
