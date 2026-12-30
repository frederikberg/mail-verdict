"use client";

/**
 * The compose recipient autocomplete: chips for selected addresses, backed
 * by the server-filtered contact search (`filter={null}`, the server does
 * the matching), and creatable -- a typed address matching nothing becomes
 * a chip on Enter, comma, Tab or blur.
 *
 * A chip is a thing of its own: dragged onto another recipient field it
 * moves there, a right click (or a long press) offers copy, cut, edit,
 * moving to another field and removing, and once clicked or reached with
 * the arrow keys Ctrl+C copies its address and Ctrl+X cuts it. Double-click
 * or Enter puts the address back into the text field for editing.
 */

import { useEffect, useRef, useState } from "react";
import {
  Combobox,
  ComboboxChip,
  ComboboxChipRemove,
  ComboboxChips,
  ComboboxContent,
  ComboboxInput,
  ComboboxItem,
} from "@/components/ui/combobox";
import { ContextMenu, ContextMenuContent, ContextMenuTrigger } from "@/components/ui/context-menu";
import { DropdownMenuItem, DropdownMenuSeparator } from "@/components/ui/dropdown-menu";
import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { Truncate } from "@/components/ui/truncate";
import { useContactSearch } from "@/hooks/use-contacts";
import { useToast } from "@/hooks/use-toast";
import { formatRelativeDate, getInitials, isValidEmail, parseAddressList } from "@/lib/format";
import { cn } from "@/lib/utils";

export type RecipientKind = "to" | "cc" | "bcc";

const KIND_LABEL: Record<RecipientKind, string> = { to: "To", cc: "Cc", bcc: "Bcc" };

/** What a dragged chip carries between fields of the same composer. Any
 * other drag (an address dragged in as text) arrives as `text/plain`. */
const CHIP_MIME = "application/x-mailverdict-recipient";

/** Names learned from search hits, by address -- a chip outlives the search
 * that found it (and can move to another field), so its name is kept here
 * rather than looked up in the current results. */
const knownNames = new Map<string, string>();

/** A name learned elsewhere: whoever the mail being answered is from. */
export function learnRecipientName(email: string, name: string): void {
  if (name && name !== email) knownNames.set(email, name);
}

/** The names of these recipients, as far as they are known. */
export function recipientNames(emails: readonly string[]): Record<string, string> {
  return Object.fromEntries(
    emails.flatMap((email) => {
      const name = knownNames.get(email);
      return name ? [[email, name]] : [];
    }),
  );
}

interface RecipientFieldProps {
  value: string[];
  onChange: (emails: string[]) => void;
  placeholder?: string;
  /** Which field this is, so a chip dragged out of it, or moved by its
   * menu, says where it came from. */
  kind: RecipientKind;
  /** Moves one address from one field to another; the composer owns all
   * three lists, so the move is one change there. */
  onMove: (email: string, from: RecipientKind, to: RecipientKind) => void;
  /** Text standing in the field that is no recipient yet, as it was left. */
  initialText?: string;
  onTextChange?: (text: string) => void;
}

export function RecipientField({
  value, onChange, placeholder, kind, onMove, initialText = "", onTextChange,
}: RecipientFieldProps) {
  const [query, setQueryOnly] = useState(initialText);
  const setQuery = (text: string) => {
    setQueryOnly(text);
    onTextChange?.(text);
  };
  // Enter was pressed on a name before its suggestions were there.
  const [awaited, setAwaited] = useState<string | null>(null);
  // Which suggestion, if any, the list is currently highlighting -- while
  // one is, Enter belongs to the combobox itself (commit that suggestion),
  // not to the free-text path below.
  const [highlighted, setHighlighted] = useState<string | undefined>(undefined);
  // Whether the combobox wants its list up. It only actually goes up when
  // there is a contact to pick: a list carrying nothing but a hint still
  // covers the field below this one, still swallows a click aimed at that
  // field, and -- like any popup -- still takes the rest of the form out
  // of the accessibility tree for as long as it is open.
  const [listRequested, setListRequested] = useState(false);
  const [dropTarget, setDropTarget] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const { results, isLoading } = useContactSearch(query);
  const { push: pushToast } = useToast();

  useEffect(() => {
    for (const hit of results) if (hit.name) knownNames.set(hit.email, hit.name);
  }, [results]);

  const items = results.map((r) => r.email);

  const take = (email: string) => {
    onChange(Array.from(new Set([...value, email])));
    setQuery("");
  };

  useEffect(() => {
    if (awaited === null) return;
    const decide = (first: string | undefined) => {
      setAwaited(null);
      if (awaited !== query) return;
      if (first) take(first);
      else setQuery(addAddresses(query));
    };
    if (!isLoading) {
      decide(results[0]?.email);
      return;
    }
    // A name alone reaches nobody, so a slow answer is waited for before
    // saying so; typing on ends the wait.
    const timer = setTimeout(() => decide(undefined), 8000);
    return () => clearTimeout(timer);
    // Decided once the search for what was typed has answered.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [awaited, isLoading, results]);

  /** Returns whatever it could not turn into a chip, so the caller can
   * leave it in the field instead of discarding it. Neither silently
   * accepted nor silently dropped: named in a toast either way. */
  const addAddresses = (raw: string, base: string[] = value): string => {
    const parsed = parseAddressList(raw);
    const valid = parsed.filter(isValidEmail);
    const invalid = parsed.filter((a) => !isValidEmail(a));
    if (valid.length > 0 || base !== value) {
      onChange(Array.from(new Set([...base, ...valid])));
    }
    if (parsed.length === 0) return "";
    if (invalid.length > 0) {
      pushToast(
        `Not a valid email address: ${invalid.join(", ")}`,
        "warning",
      );
    }
    return invalid.join(", ");
  };

  // Focus goes to the text field before a chip leaves: a focused element
  // that is removed hands focus to the dialog around the composer, and the
  // field's blur would then turn whatever it holds back into a chip.
  const remove = (email: string) => {
    inputRef.current?.focus();
    onChange(value.filter((v) => v !== email));
  };

  const copy = (email: string, then?: () => void) => {
    const written = navigator.clipboard?.writeText(email) ?? Promise.reject();
    written.then(
      () => {
        then?.();
        pushToast(then ? `Cut ${email}` : `Copied ${email}`, "info", 2000);
      },
      () => pushToast("Could not copy to the clipboard", "error"),
    );
  };

  /** The chip goes back to being text in the field, with the caret after
   * it; whatever was typed there already becomes a chip first. */
  const edit = (email: string) => {
    inputRef.current?.focus();
    const leftover = addAddresses(query, value.filter((v) => v !== email));
    setQuery(leftover ? `${leftover}, ${email}` : email);
  };

  return (
    <Combobox
      multiple
      items={items}
      value={value}
      onValueChange={(next) => {
        const emails = next as string[];
        // Picking a suggestion consumes whatever was typed to find it.
        // Both the click and the Enter path arrive here, so this is the
        // only place that needs to know it.
        if (emails.length > value.length) setQuery("");
        onChange(emails);
      }}
      inputValue={query}
      onInputValueChange={(next, details) => {
        // The combobox clears its own input whenever its list unmounts --
        // a convenience for a list it opens and closes itself. This list
        // is closed by us the instant the contact search matches nothing,
        // which is mid-address, so that clear would erase a half-typed
        // recipient.
        if (details.reason === "input-clear") return;
        setQuery(next);
      }}
      onItemHighlighted={(v) => setHighlighted(v as string | undefined)}
      open={listRequested && items.length > 0}
      onOpenChange={setListRequested}
      filter={null}
    >
      <ComboboxChips
        data-recipient-field={kind}
        className={cn(dropTarget && "border-ring ring-3 ring-ring/50")}
        onDragOver={(e) => {
          const types = e.dataTransfer.types;
          if (!types.includes(CHIP_MIME) && !types.includes("text/plain")) return;
          e.preventDefault();
          e.dataTransfer.dropEffect = types.includes(CHIP_MIME) ? "move" : "copy";
          setDropTarget(true);
        }}
        onDragLeave={(e) => {
          if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDropTarget(false);
        }}
        onDrop={(e) => {
          setDropTarget(false);
          const chip = e.dataTransfer.getData(CHIP_MIME);
          e.preventDefault();
          if (chip) {
            const { email, from } = JSON.parse(chip) as { email: string; from: RecipientKind };
            if (from !== kind) onMove(email, from, kind);
            return;
          }
          const leftover = addAddresses(e.dataTransfer.getData("text/plain"));
          if (leftover) setQuery(leftover);
        }}
      >
        {value.map((email) => {
          const name = knownNames.get(email);
          const others = (["to", "cc", "bcc"] as const).filter((k) => k !== kind);
          return (
            <ContextMenu key={email}>
              <ContextMenuTrigger
                render={
                  <ComboboxChip
                    draggable
                    data-recipient-chip={email}
                    title={name ? `${name} <${email}>` : email}
                    aria-label={name ? `${name} <${email}>` : email}
                    className="cursor-grab outline-none focus-visible:ring-2 focus-visible:ring-ring focus:ring-2 focus:ring-ring"
                    onDragStart={(e) => {
                      e.dataTransfer.setData(CHIP_MIME, JSON.stringify({ email, from: kind }));
                      e.dataTransfer.setData("text/plain", email);
                      e.dataTransfer.effectAllowed = "copyMove";
                    }}
                    // The chips container turns any press into focusing the
                    // text field, and so cancels the press -- which would
                    // also cancel every drag. A chip takes its own presses:
                    // it is focused, so the copy keys reach it.
                    onMouseDown={(e) => e.stopPropagation()}
                    onDoubleClick={() => edit(email)}
                    onKeyDown={(e) => {
                      const mod = e.ctrlKey || e.metaKey;
                      if (mod && e.key.toLowerCase() === "c") {
                        e.preventDefault();
                        copy(email);
                      } else if (mod && e.key.toLowerCase() === "x") {
                        e.preventDefault();
                        copy(email, () => remove(email));
                      } else if (e.key === "Enter" || e.key === "F2") {
                        e.preventDefault();
                        edit(email);
                      }
                    }}
                  />
                }
              >
                <Truncate text={name || email} tail={name ? 0 : 12} />
                <ComboboxChipRemove aria-label={`Remove ${email}`} onClick={() => remove(email)} />
              </ContextMenuTrigger>
              <ContextMenuContent>
                <DropdownMenuItem onClick={() => copy(email)}>Copy address</DropdownMenuItem>
                <DropdownMenuItem onClick={() => copy(email, () => remove(email))}>Cut</DropdownMenuItem>
                <DropdownMenuItem onClick={() => edit(email)}>Edit</DropdownMenuItem>
                <DropdownMenuSeparator />
                {others.map((target) => (
                  <DropdownMenuItem key={target} onClick={() => onMove(email, kind, target)}>
                    Move to {KIND_LABEL[target]}
                  </DropdownMenuItem>
                ))}
                <DropdownMenuSeparator />
                <DropdownMenuItem variant="destructive" onClick={() => remove(email)}>
                  Remove
                </DropdownMenuItem>
              </ContextMenuContent>
            </ContextMenu>
          );
        })}
        <ComboboxInput
          ref={inputRef}
          // The visible placeholder is only shown while there are no chips
          // yet (a chip beside it would read oddly) -- but the input's
          // accessible name has to survive that, or a screen reader (and
          // any test locating by role+name) finds an unnamed textbox the
          // moment the first recipient is added.
          aria-label={KIND_LABEL[kind]}
          placeholder={value.length === 0 ? placeholder : undefined}
          onKeyDown={(e) => {
            // A highlighted suggestion owns Enter/Tab/comma -- let the
            // combobox's own selection commit it rather than racing it
            // with the raw text underneath; onValueChange above clears
            // the query once that commit lands.
            if (highlighted) return;
            if (e.key === "Enter" || e.key === "," || e.key === "Tab") {
              if (!query.trim()) return;
              e.preventDefault();
              // Whoever stands first in the list is who was meant, unless what
              // was typed is an address already.
              const isName = e.key !== "," && !parseAddressList(query).some(isValidEmail);
              if (isName && isLoading) setAwaited(query);
              else if (isName && results.length > 0) take(results[0].email);
              else setQuery(addAddresses(query));
            }
          }}
          onBlur={() => setQuery(addAddresses(query))}
          onPaste={(e) => {
            const text = e.clipboardData.getData("text");
            if (text.includes(",") || text.includes(";")) {
              e.preventDefault();
              addAddresses(text);
            }
          }}
        />
      </ComboboxChips>
      <ComboboxContent>
        {results.map((hit, index) => (
          // Enter committing the highlighted suggestion clicks the DOM node
          // it finds at this index in the combobox's own registry, and that
          // registry is only populated for an item that names its index --
          // without it, the item still highlights (aria-activedescendant,
          // arrow-key navigation) but Enter finds nothing there and silently
          // does nothing.
          <ComboboxItem
            key={hit.email}
            value={hit.email}
            index={index}
            // What Enter takes while no arrow key has moved to another one.
            className={cn(index === 0 && !highlighted && !isValidEmail(query.trim()) && "bg-accent/60")}
          >
            <Avatar size="sm">
              <AvatarFallback>{getInitials(hit.name || hit.email)}</AvatarFallback>
            </Avatar>
            <div className="flex min-w-0 flex-col">
              <Truncate text={hit.name || hit.email} tail={hit.name ? 0 : 12} />
              {hit.name && (
                <Truncate text={hit.email} tail={12} className="text-xs text-muted-foreground" />
              )}
              {hit.source === "recent" && (
                <span className="text-xs text-muted-foreground">
                  Not in contacts
                  {hit.last_exchanged_at && ` · last mail ${formatRelativeDate(hit.last_exchanged_at)}`}
                </span>
              )}
            </div>
          </ComboboxItem>
        ))}
      </ComboboxContent>
    </Combobox>
  );
}
