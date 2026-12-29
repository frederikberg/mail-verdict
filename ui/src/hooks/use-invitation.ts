/** TanStack Query hooks for invitations: the card rendered inside a mail
 * message, and the calendar's list of what waits for an answer with its
 * count. */

import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { onceAPageLoad } from "@/lib/page-load";
import { invitationKeys as listKeys, invitationRefresh, type InvitationRefresh } from "@/lib/invitation-list";
import type { ImportInvitationRequest } from "@/types/api";

export const invitationKeys = {
  detail: (messageId: string) => ["invitation", messageId] as const,
  ...listKeys,
};

export function useInvitation(messageId: string | null) {
  return useQuery({
    queryKey: invitationKeys.detail(messageId ?? ""),
    queryFn: () => api.invitations.get(messageId!),
    enabled: !!messageId,
    staleTime: 30_000,
  });
}

/** Applies what a change means for the list and the count -- the one
 * place every cause (a live event, "Not now", an answer, an import) goes
 * through. */
export function applyInvitationRefresh(qc: QueryClient, refresh: InvitationRefresh): void {
  if (refresh.count !== null) qc.setQueryData(invitationKeys.count, { count: refresh.count });
  if (refresh.refetchCount) void qc.invalidateQueries({ queryKey: invitationKeys.count });
  if (refresh.refetchList) void qc.invalidateQueries({ queryKey: invitationKeys.list });
}

export function useImportInvitation() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      messageId,
      data,
    }: {
      messageId: string;
      data: ImportInvitationRequest;
    }) => api.invitations.import(messageId, data),
    onSuccess: (_result, { messageId }) => {
      qc.invalidateQueries({ queryKey: invitationKeys.detail(messageId) });
      qc.invalidateQueries({ queryKey: ["calendar-events"] });
      applyInvitationRefresh(qc, invitationRefresh("calendar.object"));
    },
  });
}

/** How many things wait for an answer: the badge where the calendar is
 * entered and on the list's button. Kept current by `calendar.invitations`
 * and `calendar.object` (use-sse.ts). */
export function useInvitationCount() {
  return useQuery({
    queryKey: invitationKeys.count,
    queryFn: () => api.invitations.count(),
    staleTime: 5 * 60_000,
    refetchOnMount: onceAPageLoad(true),
  });
}

/** The list itself, read only while it is open. */
export function useInvitationList(enabled: boolean) {
  return useQuery({
    queryKey: invitationKeys.list,
    queryFn: () => api.invitations.list(),
    enabled,
    staleTime: 30_000,
  });
}

/** "Not now", or putting an item back: stored on the server for the
 * person, on every device. */
export function useSetInvitationsAside() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ items, setAside }: { items: string[]; setAside: boolean }) =>
      api.invitations.setAside(items, setAside),
    onSuccess: (answer) => applyInvitationRefresh(qc, invitationRefresh("set-aside", answer)),
  });
}
