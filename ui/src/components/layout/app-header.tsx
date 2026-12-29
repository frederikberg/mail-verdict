"use client";

/**
 * The one header row every page shares. A global search field lives here: its
 * shortcut (`/` by default) focuses it from anywhere, and Enter jumps to the
 * full search page with the query already applied, which stays the place for
 * scope, fields and semantic search rather than duplicating any of that
 * here. On that page both fields are one: what is typed in either shows in
 * the other.
 */

import { useEffect, useRef, useState } from "react";
import { usePathname, useRouter } from "next/navigation";
import { useAtom } from "jotai";
import { Search } from "lucide-react";
import { SidebarTrigger } from "@/components/ui/sidebar";
import { Input } from "@/components/ui/input";
import { AssistantDockToggle } from "@/components/assistant/assistant-dock";
import { ActionsIndicator } from "@/components/layout/actions-indicator";
import { ConnectionIndicator } from "@/components/layout/connection-indicator";
import { VisitIndicator } from "@/components/unlock/visit-indicator";
import { isEditableElement } from "@/lib/utils";
import { useShortcutBindings } from "@/lib/shortcut-bindings";
import { matchAction } from "@/lib/shortcuts";
import { searchQueryAtom } from "@/lib/search-prefs";

export function AppHeader() {
  const router = useRouter();
  const pathname = usePathname();
  const onSearchPage = pathname === "/search";
  const [searchQuery, setSearchQuery] = useAtom(searchQueryAtom);
  const [draft, setDraft] = useState("");
  const value = onSearchPage ? searchQuery : draft;
  const inputRef = useRef<HTMLInputElement>(null);
  const bindings = useShortcutBindings();

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (matchAction(e, bindings, "global") !== "focus_search") return;
      if (isEditableElement(e.target)) return;
      e.preventDefault();
      inputRef.current?.focus();
      inputRef.current?.select();
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [bindings]);

  const submit = () => {
    const q = draft.trim();
    if (onSearchPage || !q) return;
    // Handed over beside the address: what is searched for stands in none.
    setSearchQuery(q);
    setDraft("");
    router.push("/search");
  };

  return (
    <div className="flex items-center gap-2 border-b px-2 py-0.5">
      <SidebarTrigger />
      <div className="relative min-w-0 max-w-sm flex-1">
        <Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
        <Input
          ref={inputRef}
          value={value}
          onChange={(e) => (onSearchPage ? setSearchQuery : setDraft)(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault();
              submit();
            } else if (e.key === "Escape") {
              setDraft("");
              inputRef.current?.blur();
            }
          }}
          placeholder="Search mail…"
          aria-label="Search mail"
          className="h-7 pl-7 text-xs"
        />
      </div>
      <div className="ml-auto flex items-center gap-2">
        <ActionsIndicator />
        <AssistantDockToggle />
        <VisitIndicator />
        <ConnectionIndicator />
      </div>
    </div>
  );
}
