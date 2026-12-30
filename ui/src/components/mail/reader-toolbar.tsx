"use client";

/**
 * The open message's actions. The frequent ones stand as icons, in the order
 * given; those the pane is too narrow for, and the rare ones, are in a menu
 * that names them. The row is as wide as the pane, never wider.
 */

import { useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { MoreHorizontal } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { cn } from "@/lib/utils";

export interface ReaderAction {
  key: string;
  label: string;
  icon: ReactNode;
  destructive?: boolean;
  onClick?: () => void;
  /** A download: the item is a link to it. */
  href?: string;
  download?: string;
  /** Draws the icon's own control in place of a plain button, for one that
   * opens something of its own. */
  render?: ReactNode;
}

/** An icon button and the gap after it, in px. */
const SLOT_PX = 36;

export function ReaderToolbar({ frequent, rare }: { frequent: ReaderAction[]; rare: ReaderAction[] }) {
  const ref = useRef<HTMLDivElement>(null);
  const [fits, setFits] = useState(frequent.length);

  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return;
    const measure = () => {
      if (element.clientWidth === 0) return;
      // One slot is the menu's own.
      // Never fewer than the first three: the third opens a picker of its own,
      // which the menu cannot hold.
      setFits(Math.max(3, Math.floor(element.clientWidth / SLOT_PX) - 1));
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  const shown = frequent.slice(0, fits);
  const folded = frequent.slice(fits);

  return (
    <div ref={ref} role="toolbar" aria-label="Message actions" className="flex w-full min-w-0 items-center gap-1">
      {shown.map((action) => action.render ? (
        <span key={action.key} className="contents">{action.render}</span>
      ) : (
        <Button
          key={action.key}
          variant="ghost"
          size="icon"
          className={cn("h-8 w-8 shrink-0", action.destructive && "text-destructive")}
          onClick={action.onClick}
          title={action.label}
          aria-label={action.label}
        >
          {action.icon}
        </Button>
      ))}
      <DropdownMenu>
        <DropdownMenuTrigger
          render={
            <Button
              variant="ghost" size="icon" className="h-8 w-8 shrink-0"
              title="More actions" aria-label="More actions"
            />
          }
        >
          <MoreHorizontal className="h-4 w-4" />
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="w-64">
          {folded.map((action) => <ActionItem key={action.key} action={action} />)}
          {folded.length > 0 && <DropdownMenuSeparator />}
          {rare.map((action) => <ActionItem key={action.key} action={action} />)}
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  );
}

function ActionItem({ action }: { action: ReaderAction }) {
  return (
    <DropdownMenuItem
      variant={action.destructive ? "destructive" : "default"}
      onClick={action.onClick}
      render={action.href ? <a href={action.href} download={action.download} /> : undefined}
    >
      {action.icon}
      <span>{action.label}</span>
    </DropdownMenuItem>
  );
}
