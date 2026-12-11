import { Suspense } from "react";
import { ClientOnly } from "@/components/client-only";
import { AssistantPage } from "@/components/assistant/assistant-page";

export default function AssistantRoute() {
  return (
    <ClientOnly>
      <Suspense fallback={null}>
        <AssistantPage />
      </Suspense>
    </ClientOnly>
  );
}
