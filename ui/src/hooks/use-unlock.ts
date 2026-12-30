/** TanStack Query hooks for the ways into the mailbox: this browser, the
 * person's other devices, the Mail Key and agent keys. */

import { useEffect, useRef, useSyncExternalStore } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { ApiError, api } from "@/lib/api";
import { closeWakeNotice } from "@/lib/live-notifications";
import { lookAfterAccess } from "@/lib/unlock/access";
import { allCompared, catchingUp, noteCaughtUp, subscribeCatchingUp, type CatchingUp } from "@/lib/unlock/catching-up";
import type { UnlockState } from "@/types/unlock";

export const unlockKeys = {
  all: ["unlock"] as const,
  state: ["unlock", "state"] as const,
  waiting: ["unlock", "waiting"] as const,
  devices: ["unlock", "devices"] as const,
  agentKeys: ["unlock", "agent-keys"] as const,
  history: ["unlock", "history"] as const,
  operatorView: ["unlock", "operator-view"] as const,
};

const NOT_CATCHING_UP: CatchingUp = { shown: false, since: null, isOpen: false };

export function useCatchingUp(): CatchingUp {
  return useSyncExternalStore(subscribeCatchingUp, catchingUp, () => NOT_CATCHING_UP);
}

/** Asks the mailboxes whether the mail of the gap is in, for as long as the
 * line about it shows. */
export function useNoteCaughtUp({ shown, since, isOpen }: CatchingUp): void {
  useEffect(() => {
    if (!shown || !isOpen || since === null) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    const ask = async () => {
      const compared = await api.accounts
        .list()
        .then((all) => Promise.all(all.filter((a) => a.is_active).map((a) => api.accounts.syncStatus(a.id))))
        .then((mailboxes) => allCompared(since, mailboxes))
        .catch(() => false);
      if (stopped) return;
      if (compared) noteCaughtUp();
      else timer = setTimeout(() => void ask(), 2000);
    };
    void ask();
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [shown, since, isOpen]);
}

/** Where this browser stands. Read again whenever the page comes back into
 * view, which is also when it unlocks a server that waits for a device. */
export function useUnlockState(): UnlockState {
  const { data } = useQuery({
    queryKey: unlockKeys.state,
    queryFn: async () => {
      const state = await lookAfterAccess();
      if (state === null) throw new ApiError(0, "unreachable");
      if (!state.locked) closeWakeNotice();
      return state;
    },
    staleTime: 15_000,
    refetchOnMount: false,
  });
  if (!data) throw new Error("useUnlockState was used outside the signed-in user's gate");
  return data;
}

/** What a browser that is in does by itself: takes back the notice that the
 * server waits for a device, and once a month proves that its way in still
 * opens, which also renews its cookies. The proof runs once per page; one that
 * fails is tried next time. */
export function useAccessUpkeep(): void {
  const { device } = useUnlockState();
  const qc = useQueryClient();
  const done = useRef(false);
  useEffect(closeWakeNotice, []);
  const isDue = device?.proof_due ?? false;
  useEffect(() => {
    if (!isDue || done.current) return;
    done.current = true;
    void api.unlock
      .drill()
      .then(() => qc.invalidateQueries({ queryKey: unlockKeys.state }))
      .catch(() => undefined);
  }, [isDue, qc]);
}

/** Devices waiting to be let in. */
export function useWaitingDevices() {
  return useQuery({
    queryKey: unlockKeys.waiting,
    queryFn: () => api.unlock.waiting(),
    staleTime: 0,
  });
}

export function useDevices() {
  return useQuery({
    queryKey: unlockKeys.devices,
    queryFn: () => api.unlock.devices(),
    staleTime: 15_000,
  });
}

export function useAgentKeys() {
  return useQuery({
    queryKey: unlockKeys.agentKeys,
    queryFn: () => api.unlock.agentKeys(),
    staleTime: 15_000,
  });
}

export function useUnlockHistory() {
  return useQuery({
    queryKey: unlockKeys.history,
    queryFn: () => api.unlock.history(),
    staleTime: 15_000,
  });
}

export function useOperatorView() {
  return useQuery({
    queryKey: unlockKeys.operatorView,
    queryFn: () => api.unlock.operatorView(),
    staleTime: 60_000,
  });
}

/** A change to the ways in, after which every list of them is read again. */
export function useWaysInChange<T>(change: (variables: T) => Promise<unknown>) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: change,
    onSettled: () => qc.invalidateQueries({ queryKey: unlockKeys.all }),
  });
}
