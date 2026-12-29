"use client";

import { useState } from "react";
import { SearchPage } from "@/components/search/search-page";
import { ClientOnly } from "@/components/client-only";

export default function SearchRoute() {
  return (
    <ClientOnly>
      <SearchRouteInner />
    </ClientOnly>
  );
}

/** Reads the address on mount, which ClientOnly above keeps out of the
 * build's prerender pass. */
function SearchRouteInner() {
  const [initialQuery] = useState(() =>
    new URLSearchParams(window.location.hash.slice(1)).get("q"),
  );
  return <SearchPage initialQuery={initialQuery} />;
}
