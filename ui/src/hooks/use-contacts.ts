/** TanStack Query hooks for contacts and address books. */

import {
  keepPreviousData,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";
import { useAtom } from "jotai";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import { onceAPageLoad } from "@/lib/page-load";
import { selectedContactIdAtom } from "@/lib/atoms";
import type { ContactCreateRequest, ContactSearchHit, ContactUpdateRequest } from "@/types/api";

export const contactKeys = {
  list: (addressbookId?: string, q?: string, group?: string) =>
    ["contacts", addressbookId ?? "all", q ?? "", group ?? ""] as const,
  detail: (id: string) => ["contact", id] as const,
};

export function useAddressbooks() {
  return useQuery({
    queryKey: ["addressbooks"],
    queryFn: () => api.addressbooks.list(),
    staleTime: 60_000,
  });
}

export function useContacts(addressbookId?: string, q?: string, group?: string) {
  return useInfiniteQuery({
    queryKey: contactKeys.list(addressbookId, q, group),
    queryFn: ({ pageParam }) =>
      api.contacts.list({
        addressbook_id: addressbookId,
        q: q || undefined,
        group: group || undefined,
        cursor: pageParam ?? undefined,
        limit: 100,
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (lastPage) => (lastPage.has_more ? lastPage.next_cursor : undefined),
    staleTime: 60_000,
    placeholderData: keepPreviousData,
  });
}

/** After contacts changed here or on another device: every screen that shows
 * one, the groups they are in and the pictures beside mail included. */
export function refreshContacts(qc: QueryClient): void {
  for (const shown of [
    "contacts", "contact", "contact-groups", "contact-by-email", "contact-photo-index",
  ]) {
    void qc.invalidateQueries({ queryKey: [shown] });
  }
}

/** Every group the currently selected address book's contacts are
 * actually in -- what the groups filter chips render. Re-fetches when
 * `addressbookId` changes since a group card and most categories belong
 * to one address book. */
export function useContactGroups(addressbookId?: string) {
  return useQuery({
    queryKey: ["contact-groups", addressbookId ?? "all"],
    queryFn: () => api.contacts.groups(addressbookId),
    staleTime: 60_000,
  });
}

/** The open contact lives in the URL (`?id=...`), the way an open message
 * does -- linkable and survives the back button. The URL is the source of
 * truth: this hook mirrors it into `selectedContactIdAtom` on every
 * navigation (including back/forward), and `selectContact` is the one way
 * to change it. A caller must not write the atom directly, or the two
 * fall out of sync the next time the URL changes. Needs a Suspense
 * boundary above it (see app/contacts/page.tsx) -- `useSearchParams()`
 * requires one under this app's static export. */
export function useContactSelection() {
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const [selectedId, setSelectedId] = useAtom(selectedContactIdAtom);

  useEffect(() => {
    setSelectedId(searchParams.get("id"));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchParams]);

  const selectContact = useCallback(
    (id: string | null) => {
      const params = new URLSearchParams(searchParams.toString());
      if (id) params.set("id", id);
      else params.delete("id");
      const qs = params.toString();
      router.push(`${pathname}${qs ? `?${qs}` : ""}`, { scroll: false });
    },
    [router, pathname, searchParams],
  );

  return { selectedId, selectContact };
}

export function useContact(id: string | null) {
  return useQuery({
    queryKey: contactKeys.detail(id ?? ""),
    queryFn: () => api.contacts.get(id!),
    enabled: !!id,
    staleTime: 60_000,
  });
}

/** The contact matching a sender's address, for the avatar next to their
 * mail -- `null` while there is no match, which is the ordinary case. Its
 * own query key rather than reusing `contactKeys.detail`, since this is
 * keyed by address rather than contact id and a contact's addresses are
 * not looked up from its id anywhere else. */
export function useContactByEmail(email: string | null) {
  return useQuery({
    queryKey: ["contact-by-email", email ?? ""],
    queryFn: () => api.contacts.resolveByEmail(email!),
    enabled: !!email,
    staleTime: 60_000,
  });
}

/** The whole address book's sender-avatar photos, for a mail or search
 * list row to read synchronously as it renders -- one request per
 * distinct account rendered (TanStack Query dedupes identical keys
 * across however many rows call this with the same `accountId`), never
 * one per row and never re-fetched as rows scroll into view. A long
 * staleTime matters more here than for the rest of this file: a list can
 * hold thousands of rows across a session, and none of them should pay
 * for a background refetch just by staying mounted.
 *
 * `onceAPageLoad(false)` overrides this app's global "always" default
 * (providers.tsx) specifically for this query -- with that default left
 * in place, virtualization defeats the dedup above entirely: every row
 * that scrolls into view mounts a fresh `useQuery` call, and "always"
 * means each one refetches regardless of the identical key already
 * holding fresh data. A scroll through a large mailbox reissued this
 * request dozens of times before this override, one per batch of rows
 * mounting -- exactly the per-viewport-entry request this hook exists to
 * not have. */
export function useContactPhotoIndex(accountId: string | null) {
  return useQuery({
    queryKey: ["contact-photo-index", accountId ?? "none"],
    queryFn: () => api.contacts.photoIndex(accountId),
    staleTime: 5 * 60_000,
    refetchOnMount: onceAPageLoad(false),
  });
}

/** Debounced, abortable search for the compose recipient autocomplete. The
 * server does the filtering (`filter={null}` on the combobox); this hook
 * only owns the debounce and cancellation of the in-flight request. */
export function useContactSearch(query: string, debounceMs = 200) {
  const [results, setResults] = useState<ContactSearchHit[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const controllerRef = useRef<AbortController | null>(null);

  useEffect(() => {
    if (!query.trim()) {
      setResults([]);
      setIsLoading(false);
      return;
    }
    setIsLoading(true);
    const timer = setTimeout(() => {
      controllerRef.current?.abort();
      const controller = new AbortController();
      controllerRef.current = controller;
      api
        .contacts.search(query)
        .then((hits) => {
          if (!controller.signal.aborted) setResults(hits);
        })
        .catch(() => {
          if (!controller.signal.aborted) setResults([]);
        })
        .finally(() => {
          if (!controller.signal.aborted) setIsLoading(false);
        });
    }, debounceMs);
    return () => {
      clearTimeout(timer);
      controllerRef.current?.abort();
    };
  }, [query, debounceMs]);

  return { results, isLoading };
}

export function useCreateContact() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (data: ContactCreateRequest) => api.contacts.create(data),
    onSuccess: () => refreshContacts(qc),
  });
}

export function useUpdateContact() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, data }: { id: string; data: ContactUpdateRequest }) =>
      api.contacts.update(id, data),
    onSuccess: () => refreshContacts(qc),
  });
}

export function useDeleteContact() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.contacts.delete(id),
    onSuccess: () => refreshContacts(qc),
  });
}
