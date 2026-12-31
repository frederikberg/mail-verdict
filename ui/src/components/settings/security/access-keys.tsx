"use client";

/**
 * The person's access keys, each with the agent key it needs beside it. What
 * an access key may do is an administrator's to change; its agent key is the
 * person's own, and shown once.
 */

import { useState } from "react";
import { Check, Copy, MoreVertical } from "lucide-react";

import { AccessKeyList } from "@/components/settings/access-key-list";
import { CategoryHeader } from "@/components/settings/blocks";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Skeleton } from "@/components/ui/skeleton";
import { Problem } from "@/components/unlock/scene";
import { useOwnAccessKeys, useRevokeOwnSignIn } from "@/hooks/use-sign-ins";
import { useToast } from "@/hooks/use-toast";
import { useAgentKeys, useWaysInChange } from "@/hooks/use-unlock";
import { keyName, keyState } from "@/lib/access-keys";
import { api } from "@/lib/api";
import { formatRelativeAgo } from "@/lib/format";
import { unlockProblem } from "@/lib/unlock/words";
import type { AccessKey } from "@/types/api";
import type { AgentKey } from "@/types/unlock";

type Asking =
  | { about: "sign-out"; key: AccessKey }
  | { about: "replace"; key: AccessKey }
  | { about: "remove"; key: AccessKey; agentKey: AgentKey }
  | { about: "remove-left"; key: AgentKey };

const QUESTIONS = {
  "sign-out": {
    title: (name: string) => `Sign out ${name}?`,
    description:
      "This access key stops working for good. A replacement is attached again by an administrator.",
    confirm: "Sign out",
  },
  replace: {
    title: (name: string) => `Make a new agent key for ${name}?`,
    description: "The one it uses now stops working. The agent needs the new one to go on.",
    confirm: "Make a new one",
  },
  remove: {
    title: (name: string) => `Remove the agent key of ${name}?`,
    description: "The agent reads nothing any more until it gets a new one.",
    confirm: "Remove",
  },
  "remove-left": {
    title: (name: string) => `Remove the agent key of ${name}?`,
    description: "Its access key is gone, so it opens nothing already. This takes away what is left of it.",
    confirm: "Remove",
  },
};

export function AccessKeys() {
  const { data: keys, error } = useOwnAccessKeys();
  const { data: agentKeys } = useAgentKeys();
  const { push } = useToast();
  const [asking, setAsking] = useState<Asking | null>(null);
  const [made, setMade] = useState<{ name: string; text: string } | null>(null);
  const signOut = useRevokeOwnSignIn();
  const make = useWaysInChange((subject: string) => api.unlock.newAgentKey(subject));
  const remove = useWaysInChange((id: string) => api.unlock.removeAgentKey(id));
  const busy = signOut.isPending || make.isPending || remove.isPending;

  const agentKeyOf = (key: AccessKey) => agentKeys?.find((k) => k.subject === key.subject);
  const left = agentKeys?.filter(
    (agentKey) => !keys?.some((key) => key.subject === agentKey.subject && keyState(key) !== "signed-out"),
  );
  const failed = (err: unknown) =>
    push(unlockProblem(err, "That did not work. Try again in a moment."), "error");

  const makeFor = async (key: AccessKey) => {
    const answer = (await make.mutateAsync(key.subject)) as { agent_key: string };
    setMade({ name: keyName(key), text: answer.agent_key });
  };
  const confirm = async (what: Asking) => {
    if (what.about === "replace") await makeFor(what.key);
    else if (what.about === "remove") await remove.mutateAsync(what.agentKey.id);
    else if (what.about === "remove-left") await remove.mutateAsync(what.key.id);
    else if (what.key.sign_in_id) await signOut.mutateAsync(what.key.sign_in_id);
  };

  return (
    <section className="flex flex-col gap-3">
      <CategoryHeader
        title="Access keys"
        description="Agents, scripts and other clients that act as you, and what each may do. An administrator changes what a key may do. Each also needs an agent key, which you make here."
      />
      {!keys && !error && <Skeleton className="h-16 w-full" />}
      {!keys && error && <Problem>Your access keys could not be loaded.</Problem>}
      {keys && (
        <AccessKeyList
          keys={keys}
          empty="No access key acts as you."
          note={(key) => {
            if (!agentKeys || keyState(key) === "signed-out") return null;
            const agentKey = agentKeyOf(key);
            return (
              <p className="mt-1 text-xs">
                {agentKey
                  ? `Agent key: ${agentKey.can_unlock ? "can unlock the server" : "waits while the server is locked"}, ${
                      agentKey.last_used_at
                        ? `last used ${formatRelativeAgo(agentKey.last_used_at)}`
                        : "not used yet"
                    }`
                  : "No agent key yet: it is turned away until it sends one."}
              </p>
            );
          }}
          actions={(key) => {
            if (!agentKeys || keyState(key) === "signed-out") return null;
            const agentKey = agentKeyOf(key);
            const name = keyName(key);
            return (
              <>
                {!agentKey && (
                  <Button size="sm" disabled={busy} onClick={() => void makeFor(key).catch(failed)}>
                    Make agent key
                  </Button>
                )}
                {(agentKey || keyState(key) === "active") && (
                  <DropdownMenu>
                    <DropdownMenuTrigger
                      render={<Button variant="ghost" size="icon-sm" aria-label={`Options for ${name}`} />}
                    >
                      <MoreVertical />
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end" className="min-w-48">
                      {agentKey && (
                        <>
                          <DropdownMenuItem onClick={() => setAsking({ about: "replace", key })}>
                            Make a new agent key…
                          </DropdownMenuItem>
                          <DropdownMenuItem
                            variant="destructive"
                            onClick={() => setAsking({ about: "remove", key, agentKey })}
                          >
                            Remove agent key…
                          </DropdownMenuItem>
                        </>
                      )}
                      {keyState(key) === "active" && (
                        <DropdownMenuItem
                          variant="destructive"
                          onClick={() => setAsking({ about: "sign-out", key })}
                        >
                          Sign out…
                        </DropdownMenuItem>
                      )}
                    </DropdownMenuContent>
                  </DropdownMenu>
                )}
              </>
            );
          }}
        />
      )}
      {keys &&
        left?.map((agentKey) => (
          <div
            key={agentKey.id}
            data-testid="agent-key-left"
            className="flex flex-wrap items-center gap-3 rounded-lg border px-3 py-2 text-sm"
          >
            <div className="min-w-0 flex-1">
              <p className="break-all">{keyName(agentKey)}</p>
              <p className="mt-1 text-xs">An agent key that belongs to no access key any more. It opens nothing.</p>
            </div>
            <Button
              size="sm"
              variant="outline"
              disabled={busy}
              onClick={() => setAsking({ about: "remove-left", key: agentKey })}
            >
              Remove…
            </Button>
          </div>
        ))}
      {asking && (
        <ConfirmDialog
          open
          onOpenChange={(open) => !open && setAsking(null)}
          title={QUESTIONS[asking.about].title(keyName(asking.key))}
          description={QUESTIONS[asking.about].description}
          confirmLabel={QUESTIONS[asking.about].confirm}
          confirmVariant={asking.about === "replace" ? "default" : "destructive"}
          isConfirming={busy}
          onConfirm={() =>
            void confirm(asking)
              .catch(failed)
              .finally(() => setAsking(null))
          }
        />
      )}
      {made && <NewAgentKey name={made.name} text={made.text} onClose={() => setMade(null)} />}
    </section>
  );
}

function NewAgentKey({ name, text, onClose }: { name: string; text: string; onClose: () => void }) {
  const [copied, setCopied] = useState(false);
  return (
    // Shown once, so a press beside it does not close it.
    <Dialog open onOpenChange={(open, details) => !open && details.reason !== "outside-press" && onClose()}>
      <DialogContent size="lg">
        <DialogHeader>
          <DialogTitle>Agent key for {name}</DialogTitle>
        </DialogHeader>
        <p className="text-muted-foreground">
          It is shown only now. Keep it where the agent keeps its secrets; it sends it with every
          request as <code className="font-mono">X-Agent-Key</code>.
        </p>
        <p data-testid="agent-key" className="rounded-lg bg-muted p-3 font-mono text-xs break-all select-all">
          {text}
        </p>
        <div className="flex justify-end gap-2">
          <Button
            variant="outline"
            onClick={() => void navigator.clipboard?.writeText(text).then(() => setCopied(true))}
          >
            {copied ? <Check /> : <Copy />} {copied ? "Copied" : "Copy"}
          </Button>
          <Button onClick={onClose}>Done</Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
