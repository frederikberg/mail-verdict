"use client";

import { ArrowLeft, Contact as ContactIcon, Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { ContactList } from "@/components/contacts/contact-list";
import { ContactDetail } from "@/components/contacts/contact-detail";
import { ContactEditor } from "@/components/contacts/contact-editor";
import { useContactSelection } from "@/hooks/use-contacts";
import { useIsMobile } from "@/hooks/use-mobile";
import { cn } from "@/lib/utils";
import { useState } from "react";

export function ContactsPage() {
  const isMobile = useIsMobile();
  const { selectedId, selectContact } = useContactSelection();
  const [newOpen, setNewOpen] = useState(false);
  // Each new contact starts from an empty form, not from the one before.
  const [newCount, setNewCount] = useState(0);
  const openNew = () => {
    setNewCount((n) => n + 1);
    setNewOpen(true);
  };

  if (isMobile) {
    return (
      <div className="relative h-full overflow-hidden">
        {/* Stays laid out underneath an open contact, only made invisible, so
            going back finds it exactly where the reader left it. */}
        <div
          className={cn("flex h-full flex-col overflow-hidden", selectedId && "invisible")}
          aria-hidden={selectedId ? true : undefined}
        >
          <div className="flex items-center justify-end border-b px-2 py-1">
            <Button variant="ghost" size="sm" className="gap-1" onClick={openNew}>
              <Plus className="h-4 w-4" />
              New contact
            </Button>
          </div>
          <ContactList />
        </div>
        {selectedId && (
          <div className="absolute inset-0 z-20 flex flex-col overflow-hidden bg-background">
            <div className="flex items-center border-b px-2 py-1">
              <Button variant="ghost" size="sm" className="gap-1" onClick={() => selectContact(null)}>
                <ArrowLeft className="h-4 w-4" />
                Back
              </Button>
            </div>
            <ContactDetail contactId={selectedId} />
          </div>
        )}
        <ContactEditor key={newCount} open={newOpen} onOpenChange={setNewOpen} />
      </div>
    );
  }

  return (
    <div className="flex h-full">
      <div className="flex h-full w-[360px] min-w-[280px] max-w-[480px] flex-shrink-0 flex-col overflow-hidden border-r">
        <div className="flex items-center justify-between border-b px-3 py-1.5">
          <span className="text-sm font-medium">Contacts</span>
          <Button variant="ghost" size="icon-sm" aria-label="New contact" onClick={openNew}>
            <Plus className="h-4 w-4" />
          </Button>
        </div>
        <ContactList />
      </div>
      <div className="flex h-full min-w-0 flex-1 flex-col overflow-hidden">
        {selectedId ? (
          <ContactDetail contactId={selectedId} />
        ) : (
          <div className="flex flex-1 flex-col items-center justify-center gap-3 text-muted-foreground">
            <ContactIcon className="h-16 w-16 opacity-30" />
            <p className="text-sm">Select a contact</p>
          </div>
        )}
      </div>
      <ContactEditor key={newCount} open={newOpen} onOpenChange={setNewOpen} />
    </div>
  );
}
