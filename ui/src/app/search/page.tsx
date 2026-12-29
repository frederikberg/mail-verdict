"use client";

import { SearchPage } from "@/components/search/search-page";
import { ClientOnly } from "@/components/client-only";

export default function SearchRoute() {
  return (
    <ClientOnly>
      <SearchPage />
    </ClientOnly>
  );
}
