"use client";

import { Component, useEffect, useRef, type ReactNode } from "react";
import { ArrowDown, Loader2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { ItemView } from "@/components/assistant/items";
import { useTranscriptScroll } from "@/hooks/use-transcript-scroll";
import type { TranscriptWindow } from "@/lib/assistant/items";
import { cn } from "@/lib/utils";

/** An item whose shape this client cannot draw is drawn as its fallback
 * text instead of taking the chat down. A newer version of the item gets a
 * fresh try, without remounting an item that draws fine. */
class ItemBoundary extends Component<{ version: number; fallback: string; children: ReactNode }, { failedAt: number | null }> {
  state = { failedAt: null as number | null };

  static getDerivedStateFromError() {
    return { failedAt: -1 };
  }

  componentDidCatch() {
    this.setState({ failedAt: this.props.version });
  }

  componentDidUpdate(prev: { version: number }) {
    if (this.state.failedAt !== null && prev.version !== this.props.version) this.setState({ failedAt: null });
  }

  render() {
    if (this.state.failedAt !== null) {
      return <p className="whitespace-pre-wrap break-words text-sm text-muted-foreground">{this.props.fallback}</p>;
    }
    return this.props.children;
  }
}

/**
 * The chat's items, oldest at the top. Every loaded item is rendered --
 * a window starts at the newest hundred and grows only as the person pages
 * back -- so no row ever gets a height nobody measured. Mounted per chat:
 * a different chat is a new list and starts at its end.
 */
export function Transcript({
  window,
  loadOlder,
  empty,
  working,
  className,
}: {
  window: TranscriptWindow | undefined;
  loadOlder: () => void;
  /** Shown while the chat has no items yet. */
  empty?: React.ReactNode;
  /** The live line after the newest item while a run works. */
  working?: string | null;
  className?: string;
}) {
  const { setScroller, setContent, atEnd, jumpToEnd } = useTranscriptScroll(loadOlder);
  const scrollerRef = useRef<HTMLDivElement | null>(null);
  const items = window?.items ?? [];

  // A first page shorter than a couple of screens gives no scrolling to
  // page back with: load more while it is short.
  useEffect(() => {
    const el = scrollerRef.current;
    if (el && window?.hasOlder && el.scrollHeight < el.clientHeight * 2.5) loadOlder();
  }, [window, loadOlder]);

  return (
    <div className={cn("relative min-h-0 flex-1", className)}>
      <div
        ref={(el) => {
          scrollerRef.current = el;
          setScroller(el);
        }}
        data-testid="assistant-transcript"
        tabIndex={-1}
        className="relative h-full overflow-y-auto overscroll-contain px-4 py-3 outline-none [overflow-anchor:none] [scrollbar-gutter:stable_both-edges]"
      >
        {window?.hasOlder && (
          <div className="flex justify-center py-2 text-xs text-muted-foreground">
            <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
            Loading earlier messages
          </div>
        )}
        {items.length === 0 && empty}
        <div ref={setContent} className="relative mx-auto flex max-w-3xl flex-col gap-3">
          {items.map((item) => (
            <div key={item.id} data-item-id={item.id} data-kind={item.kind}>
              <ItemBoundary version={item.version} fallback={item.fallback_text}>
                <ItemView item={item} />
              </ItemBoundary>
            </div>
          ))}
          {working && (
            <p role="status" className="flex items-center gap-1.5 text-xs text-muted-foreground">
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
              {working}
            </p>
          )}
        </div>
      </div>
      {!atEnd && items.length > 0 && (
        <Button
          size="sm"
          variant="secondary"
          className="absolute bottom-3 right-4 shadow-md"
          onClick={jumpToEnd}
        >
          <ArrowDown className="mr-1 h-3.5 w-3.5" />
          Newest
        </Button>
      )}
    </div>
  );
}
