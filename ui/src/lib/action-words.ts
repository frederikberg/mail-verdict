/** What a taken mail action says, in the toast that offers to undo it. */

import type { IntentAction } from "./mail-intents.ts";

/** Where each action that moves mail sends it; a move names its folder itself. */
const DESTINATION: Partial<Record<IntentAction, string>> = {
  archive: "Archive", trash: "Trash", spam: "Junk", not_spam: "Inbox",
};

const STAYING: Partial<Record<IntentAction, string>> = {
  mark_read: "Marked as read", mark_unread: "Marked as unread",
  flag: "Starred", unflag: "Unstarred", expunge: "Deleted forever",
  spam: "Marked as spam", not_spam: "Marked as not spam",
};

export interface DoneInput {
  action: IntentAction;
  /** Rows acted on. */
  count: number;
  /** Whether each row stands for its whole conversation. */
  wholeConversations: boolean;
  /** Messages in the one mail's conversation, 1 when it stands alone. */
  conversationSize: number;
  /** The folder a "move" goes to. */
  folderName?: string;
  /** Whether the mail leaves its folder at all. */
  moves: boolean;
}

export function doneSentence(input: DoneInput): string {
  const { action, count, wholeConversations, conversationSize, moves } = input;
  const destination = action === "move" ? input.folderName ?? "another folder" : DESTINATION[action];
  if (!moves || destination === undefined) {
    const said = STAYING[action] ?? "Done";
    return count === 1 ? said : `${count} messages ${said[0].toLowerCase()}${said.slice(1)}`;
  }
  if (count > 1) return `${count} ${wholeConversations ? "conversations" : "messages"} moved to ${destination}`;
  if (conversationSize > 1) {
    return `${wholeConversations ? "Conversation" : "This mail"} moved to ${destination}`;
  }
  return `Moved to ${destination}`;
}
