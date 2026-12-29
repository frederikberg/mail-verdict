"use client";

/** The one list of the person's phones and browsers. Removing an entry ends
 * its way in and its sign-in together. */

import { useRef, useState, type FormEvent } from "react";
import { useAtom } from "jotai";
import { Hourglass, Laptop, Loader2, MoreVertical, Smartphone } from "lucide-react";

import { CategoryHeader } from "@/components/settings/blocks";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { laterAtom, waitingName } from "@/components/unlock/approval-sheet";
import { Problem } from "@/components/unlock/scene";
import { useAccessGate } from "@/components/user-gate";
import { useToast } from "@/hooks/use-toast";
import { useDevices, useWaitingDevices, useWaysInChange } from "@/hooks/use-unlock";
import { api } from "@/lib/api";
import { formatMoment, formatRelativeAgo } from "@/lib/format";
import { unlockProblem } from "@/lib/unlock/words";
import type { OwnDevice } from "@/types/unlock";

const NO_ANSWER = "The server does not answer right now. Try again in a moment.";

export function deviceName(device: Pick<OwnDevice, "kind" | "label">): string {
  return device.label ?? (device.kind === "phone" ? "Phone" : "Browser");
}

/** What the line under a device's name says. */
function deviceLine(device: OwnDevice): string {
  if (device.visit && device.expires_at) {
    return `Just this visit, until ${formatMoment(device.expires_at)}`;
  }
  const used = device.last_used_at ? `Last used ${formatRelativeAgo(device.last_used_at)}` : "Not used yet";
  if (!device.set_up) return `${used}. Signed in, not let in: it reads nothing`;
  return device.signed_in || device.current ? used : `${used}. Signed out`;
}

export function DeviceList() {
  const { data: devices, error } = useDevices();
  const { data: waiting } = useWaitingDevices();
  const [later, setLater] = useAtom(laterAtom);
  const [removing, setRemoving] = useState<OwnDevice | null>(null);
  const [renaming, setRenaming] = useState<OwnDevice | null>(null);

  return (
    <section className="flex flex-col gap-3">
      <CategoryHeader
        title="Devices"
        description="Each device that is let in opens your mailbox and unlocks the server after a restart. To add one, sign in there."
      />
      {!devices && !error && <Skeleton className="h-24 w-full" />}
      {!devices && error && <Problem>Your devices could not be loaded.</Problem>}
      {waiting?.map((device) => (
        <div
          key={device.id}
          data-testid="waiting-device"
          className="flex items-center gap-3 rounded-lg border border-primary bg-accent/50 px-3 py-2 text-sm"
        >
          <Hourglass className="h-4 w-4 shrink-0 text-muted-foreground" />
          <div className="min-w-0 flex-1">
            <div className="break-words">{waitingName(device)}</div>
            <div className="text-xs text-muted-foreground">Asks to be let in</div>
          </div>
          {/* While the sheet asks, it is the one to answer. */}
          {later.has(device.id) && (
            <Button
              size="sm"
              onClick={() => setLater(new Set([...later].filter((id) => id !== device.id)))}
            >
              Answer
            </Button>
          )}
        </div>
      ))}
      {devices && (
        <div className="flex flex-col gap-2">
          {devices.map((device) => {
            const Icon = device.kind === "phone" ? Smartphone : Laptop;
            const name = deviceName(device);
            return (
              <div
                key={device.id}
                data-testid="device"
                className="flex items-center gap-3 rounded-lg border px-3 py-2 text-sm"
              >
                <Icon className="h-4 w-4 shrink-0 text-muted-foreground" />
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                    <span className="break-words">{name}</span>
                    {device.current && <Badge variant="outline">this browser</Badge>}
                  </div>
                  <div className="text-xs text-muted-foreground">{deviceLine(device)}</div>
                </div>
                <DropdownMenu>
                  <DropdownMenuTrigger
                    render={<Button variant="ghost" size="icon-sm" aria-label={`Options for ${name}`} />}
                  >
                    <MoreVertical />
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="end" className="min-w-40">
                    {device.set_up && (
                      <DropdownMenuItem onClick={() => setRenaming(device)}>Rename…</DropdownMenuItem>
                    )}
                    <DropdownMenuItem variant="destructive" onClick={() => setRemoving(device)}>
                      Remove…
                    </DropdownMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
              </div>
            );
          })}
        </div>
      )}
      {removing && <RemoveDialog device={removing} onClose={() => setRemoving(null)} />}
      {renaming && <RenameDialog device={renaming} onClose={() => setRenaming(null)} />}
    </section>
  );
}

function RemoveDialog({ device, onClose }: { device: OwnDevice; onClose: () => void }) {
  const { push } = useToast();
  const { startAgain } = useAccessGate();
  const [problem, setProblem] = useState<string | null>(null);
  const remove = useWaysInChange((isLost: boolean) =>
    isLost ? api.unlock.changeAllLocks([device.id]) : api.unlock.removeDevice(device.id),
  );
  const name = deviceName(device);
  const cancel = useRef<HTMLButtonElement>(null);

  const run = (isLost: boolean) => {
    setProblem(null);
    remove.mutate(isLost, {
      onSuccess: () => {
        onClose();
        if (device.current) startAgain();
        else push(isLost ? `${name} is removed and all locks are changed` : `${name} is removed`, "success");
      },
      onError: (err) => setProblem(unlockProblem(err, NO_ANSWER)),
    });
  };

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent size="md" initialFocus={cancel}>
        <DialogHeader>
          <DialogTitle>Remove {name}?</DialogTitle>
        </DialogHeader>
        <p className="text-muted-foreground">
          {device.current
            ? "This is the browser you are using. It is out at once, and needs another device or your Mail Key to come back."
            : "It is out at once and signed out. To use it again, sign in there and let it in."}
        </p>
        {!device.current && device.set_up && (
          <p className="text-muted-foreground">
            If it is lost or stolen, change the locks too: what it knew then opens nothing here any
            more. Copies of the server made before still open with it.
          </p>
        )}
        {problem && <Problem>{problem}</Problem>}
        <div className="flex flex-col gap-2">
          <Button variant="destructive" disabled={remove.isPending} onClick={() => run(false)}>
            {remove.isPending && remove.variables === false && <Loader2 className="animate-spin" />}
            {device.current || !device.set_up ? "Remove" : "I still have it: remove"}
          </Button>
          {!device.current && device.set_up && (
            <Button variant="destructive" disabled={remove.isPending} onClick={() => run(true)}>
              {remove.isPending && remove.variables === true && <Loader2 className="animate-spin" />}
              Lost or stolen: remove and change all locks
            </Button>
          )}
          <Button ref={cancel} variant="outline" onClick={onClose}>
            Cancel
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

function RenameDialog({ device, onClose }: { device: OwnDevice; onClose: () => void }) {
  const [label, setLabel] = useState(deviceName(device));
  const [problem, setProblem] = useState<string | null>(null);
  const rename = useWaysInChange((name: string) => api.unlock.renameDevice(device.id, name));

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!label.trim() || rename.isPending) return;
    rename.mutate(label.trim(), {
      onSuccess: onClose,
      onError: (err) => setProblem(unlockProblem(err, NO_ANSWER)),
    });
  };

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent size="md">
        <DialogHeader>
          <DialogTitle>Rename device</DialogTitle>
        </DialogHeader>
        <form onSubmit={submit} className="flex flex-col gap-3">
          <Input
            aria-label="Name"
            maxLength={200}
            autoFocus
            value={label}
            onChange={(e) => setLabel(e.target.value)}
          />
          {problem && <Problem>{problem}</Problem>}
          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" disabled={!label.trim() || rename.isPending}>
              Rename
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}
