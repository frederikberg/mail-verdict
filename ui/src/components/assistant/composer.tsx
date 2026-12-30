"use client";

/**
 * The message field of a chat. What is typed is kept on this device per
 * chat until the server has taken the message, so leaving, reloading or a
 * refused send never loses it. Enter sends, Shift+Enter is a new line.
 */

import { forwardRef, useCallback, useEffect, useImperativeHandle, useRef, useState } from "react";
import { ArrowUp, FileText, Loader2, Paperclip, Square, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { api } from "@/lib/api";
import { userLocalStorage } from "@/lib/user-storage";
import { cn } from "@/lib/utils";
import type { AttachmentInfo } from "@/types/assistant";

const DRAFT_PREFIX = "mailverdict:assistant-draft:";

function readDraft(key: string): string {
  try {
    return userLocalStorage().getItem(DRAFT_PREFIX + key) ?? "";
  } catch {
    return "";
  }
}

function writeDraft(key: string, text: string): void {
  try {
    if (text) userLocalStorage().setItem(DRAFT_PREFIX + key, text);
    else userLocalStorage().removeItem(DRAFT_PREFIX + key);
  } catch {
    // Storage full or unavailable: the text stays in the field.
  }
}

export interface ComposerHandle {
  focus: () => void;
  /** Puts a starter line in an empty field, leaving typed text alone. */
  offer: (text: string) => void;
}

export interface ComposerProps {
  /** Where the unsent text is kept: the chat's id, or the draft's address. */
  draftKey: string;
  /** Null for a chat not created yet: its files go up with the message. */
  chatId: string | null;
  placeholder: string;
  /** Sends the message; resolves to an error sentence, or null once the
   * server has taken it. */
  onSend: (text: string, attachmentIds: string[], files: File[]) => Promise<string | null>;
  running: boolean;
  onStop: () => void;
  /** A line under the field, such as where passwords go. */
  hint?: string;
  /** Buttons beside the attach button (the key button of a setup chat). */
  tools?: React.ReactNode;
  limits?: { maxBytes: number; types: readonly string[] } | null;
  disabled?: boolean;
}

export const Composer = forwardRef<ComposerHandle, ComposerProps>(function Composer(
  { draftKey, chatId, placeholder, onSend, running, onStop, hint, tools, limits, disabled },
  ref,
) {
  const [text, setText] = useState(() => readDraft(draftKey));
  const [files, setFiles] = useState<AttachmentInfo[]>([]);
  // Chosen before the chat exists.
  const [held, setHeld] = useState<File[]>([]);
  const [uploading, setUploading] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const sendingRef = useRef(false);
  const fieldRef = useRef<HTMLTextAreaElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  useImperativeHandle(
    ref,
    () => ({
      focus: () => fieldRef.current?.focus(),
      offer: (line: string) => {
        setText((current) => (current.trim() ? current : line));
        fieldRef.current?.focus();
      },
    }),
    [],
  );

  // A chat's text kept on another device arrives here only on its own
  // device; this one keeps its own copy, written as it changes.
  useEffect(() => writeDraft(draftKey, text), [draftKey, text]);

  const submit = useCallback(async () => {
    const message = text.trim();
    if (!message || sendingRef.current || running || uploading > 0) return;
    sendingRef.current = true;
    setSending(true);
    setError(null);
    try {
      const refusal = await onSend(message, files.flatMap((f) => (f.id ? [f.id] : [])), held);
      if (refusal) {
        setError(refusal);
        return;
      }
      setText("");
      setFiles([]);
      setHeld([]);
      writeDraft(draftKey, "");
    } finally {
      sendingRef.current = false;
      setSending(false);
    }
  }, [text, running, uploading, onSend, files, held, draftKey]);

  const attach = async (list: FileList | null) => {
    if (!list) return;
    for (const file of Array.from(list)) {
      if (limits && limits.types.length > 0 && !limits.types.includes(file.type)) {
        setError(`${file.name} cannot be attached: only images and PDFs can.`);
        continue;
      }
      if (limits && file.size > limits.maxBytes) {
        setError(`${file.name} is too large to attach (at most ${Math.round(limits.maxBytes / 1_000_000)} MB).`);
        continue;
      }
      if (!chatId) {
        setHeld((prev) => [...prev, file]);
        continue;
      }
      setUploading((n) => n + 1);
      try {
        const info = await api.assistant.upload(chatId, file);
        setFiles((prev) => [...prev, info]);
      } catch (err) {
        setError(`${file.name} could not be attached: ${err instanceof Error ? err.message : "unknown error"}`);
      } finally {
        setUploading((n) => n - 1);
      }
    }
  };

  return (
    <div className="border-t bg-background px-4 pb-3 pt-2">
      <div className="mx-auto flex max-w-3xl flex-col gap-1.5">
        {error && (
          <p role="alert" className="text-xs text-destructive">
            {error}
          </p>
        )}
        {files.length + held.length > 0 && (
          <div className="flex flex-wrap gap-1">
            {[
              ...files.map((file) => ({
                name: file.filename, leaveOut: () => setFiles((prev) => prev.filter((f) => f !== file)),
              })),
              ...held.map((file) => ({
                name: file.name, leaveOut: () => setHeld((prev) => prev.filter((f) => f !== file)),
              })),
            ].map(({ name, leaveOut }, i) => (
              <span key={i} className="inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-xs">
                <FileText className="h-3 w-3" />
                {name}
                <button
                  type="button"
                  aria-label={`Leave out ${name}`}
                  className="text-muted-foreground hover:text-foreground"
                  onClick={leaveOut}
                >
                  <X className="h-3 w-3" />
                </button>
              </span>
            ))}
          </div>
        )}
        <div className="flex items-end gap-1 rounded-xl border bg-background p-1 focus-within:border-ring focus-within:ring-3 focus-within:ring-ring/50">
          <input
            ref={fileRef}
            type="file"
            multiple
            className="hidden"
            accept={limits?.types.join(",") || "image/*,application/pdf"}
            onChange={(e) => {
              void attach(e.target.files);
              e.target.value = "";
            }}
          />
          <Button
            variant="ghost"
            size="icon"
            className="h-8 w-8 shrink-0"
            aria-label="Attach an image or PDF"
            title="Attach an image or PDF"
            onClick={() => fileRef.current?.click()}
          >
            {uploading > 0 ? <Loader2 className="h-4 w-4 animate-spin" /> : <Paperclip className="h-4 w-4" />}
          </Button>
          {tools}
          <Textarea
            ref={fieldRef}
            value={text}
            disabled={disabled}
            rows={1}
            maxLength={20000}
            placeholder={placeholder}
            aria-label="Message"
            className="max-h-48 min-h-8 flex-1 resize-none overflow-y-auto border-0 bg-transparent px-1.5 py-1.5 shadow-none focus-visible:ring-0 dark:bg-transparent"
            onChange={(e) => {
              const value = e.target.value;
              setText(value);
            }}
            onKeyDown={(e) => {
              if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing) return;
              e.preventDefault();
              void submit();
            }}
          />
          {running ? (
            <Button
              size="icon"
              variant="outline"
              className="h-8 w-8 shrink-0"
              aria-label="Stop the assistant"
              title="Stop: what it already changed stays"
              onClick={onStop}
            >
              <Square className="h-3.5 w-3.5 fill-current" />
            </Button>
          ) : (
            <Button
              size="icon"
              className={cn("h-8 w-8 shrink-0")}
              aria-label="Send"
              disabled={!text.trim() || sending || uploading > 0 || disabled}
              onClick={() => void submit()}
            >
              {sending ? <Loader2 className="h-4 w-4 animate-spin" /> : <ArrowUp className="h-4 w-4" />}
            </Button>
          )}
        </div>
        {hint && <p className="text-center text-xs text-muted-foreground">{hint}</p>}
      </div>
    </div>
  );
});
