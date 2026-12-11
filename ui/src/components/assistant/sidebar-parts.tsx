"use client";

/** The assistant's two places in the app sidebar: its entry beside Mail,
 * and the chat list where Mail shows its folders. */

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Sparkles } from "lucide-react";

import { SidebarGroup, SidebarGroupContent, SidebarMenuButton, SidebarMenuItem, useSidebar } from "@/components/ui/sidebar";
import { ChatList } from "@/components/assistant/chat-list";
import { useAssistantState } from "@/hooks/use-assistant";
import { showAssistantView } from "@/lib/assistant/navigation";
import { parseAssistantView } from "@/lib/assistant/url";

export function AssistantNavItem({ active }: { active: boolean }) {
  const { data: state } = useAssistantState();
  const waiting = state?.waiting_chats ?? 0;
  return (
    <SidebarMenuItem>
      <SidebarMenuButton
        render={<Link href="/assistant" prefetch={false} />}
        isActive={active}
        tooltip={waiting > 0 ? `Assistant: ${waiting} waiting for you` : "Assistant"}
      >
        <span className="relative">
          <Sparkles className="h-4 w-4" />
          {waiting > 0 && (
            // Only on the collapsed rail, where the words beside it are hidden.
            <span
              aria-hidden
              className="absolute -right-0.5 -top-0.5 hidden h-2 w-2 rounded-full bg-amber-500 ring-2 ring-sidebar group-data-[collapsible=icon]:block"
            />
          )}
        </span>
        <span>Assistant</span>
        {waiting > 0 && (
          <span className="ml-auto text-xs font-medium text-amber-700 dark:text-amber-400">
            {waiting} waiting
          </span>
        )}
      </SidebarMenuButton>
    </SidebarMenuItem>
  );
}

export function AssistantSidebarChats() {
  const params = useSearchParams();
  const view = parseAssistantView(new URLSearchParams(params.toString()));
  const { isMobile, setOpenMobile } = useSidebar();
  const close = () => {
    if (isMobile) setOpenMobile(false);
  };
  return (
    <SidebarGroup>
      <SidebarGroupContent>
        <ChatList
          activeChatId={view.kind === "chat" ? view.chatId : null}
          onOpen={(chatId) => {
            showAssistantView({ kind: "chat", chatId });
            close();
          }}
          onNew={() => {
            showAssistantView({ kind: "draft", draft: { kind: "blank" } });
            close();
          }}
        />
      </SidebarGroupContent>
    </SidebarGroup>
  );
}
