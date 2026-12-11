"""
Which changes the assistant makes at once and which wait for a yes.

Every tool that changes something names the kind of change it makes (an
ActionKind). The table below says, per kind, whether a call of it waits:

- "always": it waits whatever the person's "Ask before changes" switch
  says -- what reaches another person, what cannot be taken back, what goes
  on acting later by itself.
- "switch": it waits only while the switch is on.
- "never": it never waits.

Two things sit on top of the table: the calls of one run that together
change more things of one kind than
`assistant.bulk_confirm_threshold` wait regardless of their kind, and an
"always" kind never shares a confirmation with another change
(EXCLUSIVE_KINDS).

The decision is taken here from the kind of the call the model made. No
text the model reads or writes takes part in it.
"""

from __future__ import annotations

from typing import Literal, get_args

ConfirmMode = Literal["always", "switch", "never"]
CardKind = Literal["confirmation", "send_preview", "rule_proposal"]

ActionKind = Literal[
    "mail.send",
    "mail.draft",
    "mail.move",
    "mail.flag",
    "mail.tag",
    "mail.spam_ruling",
    "folder.create",
    "view.change",
    "view.delete",
    "event.create",
    "event.update",
    "event.delete",
    "event.scheduling",
    "event.respond",
    "calendar.prefs",
    "contact.create",
    "contact.update",
    "contact.emails",
    "contact.delete",
    "order.update",
    "order.rewrite",
    "order.delete",
    "rules.change",
    "settings.retention",
    "notes.remember",
    "account.create",
    "account.foreign_server",
    "account.credentials",
]
ACTION_KINDS: tuple[str, ...] = get_args(ActionKind)

CONFIRM_POLICY: dict[ActionKind, ConfirmMode] = {
    # Reaches another person.
    "mail.send": "always",
    "event.scheduling": "always",  # creating, changing or deleting an event with guests
    "event.respond": "always",
    # Gone for good.
    "event.delete": "always",
    "contact.delete": "always",
    "order.delete": "always",
    "view.delete": "always",
    "order.rewrite": "always",  # the title and summary it replaces cannot be had back
    # Goes on acting by itself.
    "rules.change": "always",
    "settings.retention": "always",
    "contact.emails": "always",  # a contact's addresses decide where later mail to them goes
    # Sends a typed password to a server the model named that is not known
    # for the address (assistant/setup/providers.py); a failed sign-in has
    # delivered it all the same.
    "account.foreign_server": "always",
    # Can be taken back.
    "mail.draft": "switch",
    "mail.move": "switch",
    "mail.flag": "switch",
    "mail.tag": "switch",
    "mail.spam_ruling": "switch",
    "folder.create": "switch",
    "view.change": "switch",
    "event.create": "switch",
    "event.update": "switch",
    "calendar.prefs": "switch",
    "contact.create": "switch",
    "contact.update": "switch",
    "order.update": "switch",
    # The assistant's own notes open every later chat, kept apart from the
    # person's and read as its own (tools/notes.py); each line has Undo.
    "notes.remember": "switch",
    # What a setup chat was opened for, with the secrets typed for it.
    "account.create": "never",
    "account.credentials": "never",
}

# Kinds that get a card of their own: every kind that always asks, so a yes
# given to several changes at once never covers one of them.
EXCLUSIVE_KINDS: frozenset[ActionKind] = frozenset(
    kind for kind, mode in CONFIRM_POLICY.items() if mode == "always"
)

# The card a waiting change is shown as, where it is not a plain confirmation.
CARD_KINDS: dict[ActionKind, CardKind] = {
    "mail.send": "send_preview",
    "rules.change": "rule_proposal",
}


def card_kind(kind: ActionKind) -> CardKind:
    """The item kind a waiting change of `kind` is shown as."""
    return CARD_KINDS.get(kind, "confirmation")


def must_confirm(
    kind: ActionKind, *, ask_before_changes: bool, target_count: int, bulk_threshold: int,
) -> bool:
    """
    Whether one call waits for a yes.

    Args:
        kind: The kind of change the call makes
        ask_before_changes: The person's switch (assistant.ask_before_changes)
        target_count: How many things the run's calls of this kind change
            together, this call included
        bulk_threshold: assistant.bulk_confirm_threshold; 0 switches the
            bulk rule off
    """
    mode = CONFIRM_POLICY[kind]
    if mode == "always":
        return True
    if mode == "never":
        return False
    if bulk_threshold > 0 and target_count > bulk_threshold:
        return True
    return ask_before_changes
