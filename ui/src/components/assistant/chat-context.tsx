"use client";

import { createContext, useContext } from "react";

import type { PreviewTarget } from "@/lib/assistant/chips";
import type { ChatSecret } from "@/types/assistant";

/** What every item of one open chat needs from around it. */
export interface ChatContextValue {
  /** Null while the chat is a draft that has no server side yet. */
  chatId: string | null;
  openPreview: (target: PreviewTarget) => void;
  secrets: readonly ChatSecret[];
  /** "Show technical details" is on. */
  technical: boolean;
}

const ChatContext = createContext<ChatContextValue>({
  chatId: null,
  openPreview: () => {},
  secrets: [],
  technical: false,
});

export const ChatContextProvider = ChatContext.Provider;

export function useChatContext(): ChatContextValue {
  return useContext(ChatContext);
}
