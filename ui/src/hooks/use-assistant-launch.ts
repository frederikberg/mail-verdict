"use client";

import { useCallback } from "react";
import { useRouter } from "next/navigation";
import { useSetAtom } from "jotai";

import { useIsWideScreen } from "@/hooks/use-mobile";
import { assistantDockOpenAtom, assistantDockViewAtom, launchTarget } from "@/lib/assistant/dock";
import type { DraftStarter } from "@/lib/assistant/starters";
import { assistantHref } from "@/lib/assistant/url";

/** Opens a chat from somewhere in the app: in the dock beside the page on
 * a wide screen, as the Assistant page on a phone. */
export function useAssistantLaunch(): (draft: DraftStarter) => void {
  const router = useRouter();
  const wide = useIsWideScreen();
  const setOpen = useSetAtom(assistantDockOpenAtom);
  const setView = useSetAtom(assistantDockViewAtom);
  return useCallback(
    (draft) => {
      const target = launchTarget(wide, draft);
      if (target.kind === "page") {
        router.push(assistantHref({ kind: "draft", draft }));
        return;
      }
      setView(target.view);
      setOpen(true);
    },
    [wide, router, setOpen, setView],
  );
}
